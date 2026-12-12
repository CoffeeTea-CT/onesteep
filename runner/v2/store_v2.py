"""v2 事务、只读导入与任务上报。"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from threading import Condition

from ..collaboration_matrix import TARGETS
from ..store import Store
from ..util import RunnerError, canonical, digest, now, uid
from .legacy_workspaces import RETIRED_WORKFLOWS
from .schema import DDL, FEISHU_COLUMNS, FEISHU_DDL, STATUS_LABELS, TERMINAL_TASK_STATES, TRUTH_KINDS, resolve_session_jump

READONLY_ERROR = '任务已归档，仅供只读查看'
UNKNOWN_ACTION = '中断前有外部动作结果未知，请核查后再继续'
NODE_END_STATES = {'succeeded', 'failed', 'interrupted', 'cancelled'}
AGENT_NAMES = {'codex': 'Codex', 'claude_code': 'Claude Code', 'dsh': 'DSH', 'antigravity': 'Antigravity'}
# NULL means the owner has not stopped. An empty string means all its children have stopped too.
IDLE_OWNER_WORK = """CASE WHEN t.entry_type='antigravity_manual' AND t.owner='antigravity'
    AND t.status='running' AND t.needs_user=0 AND EXISTS(
        SELECT 1 FROM v2_nodes n WHERE n.task_id=t.id AND n.parent_node_id IS NULL
        AND n.role='owner' AND n.tool='antigravity' AND n.status='idle')
    THEN COALESCE((SELECT COALESCE(NULLIF(n.title,''),'协作节点') FROM v2_nodes n WHERE n.task_id=t.id
                   AND n.status IN ('running','starting','queued') ORDER BY n.seq DESC LIMIT 1),'') END"""


def _truth(value):
    if value not in TRUTH_KINDS:
        raise RunnerError('节点真实性必须是 fact、agent_reported 或 inferred')
    return value


def _pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class V2Store:
    def __init__(self, store_or_directory, device=None, workspace=None):
        self.s = (store_or_directory if isinstance(store_or_directory, Store)
                  else Store(Path(store_or_directory).resolve(), device, workspace))
        self.data_dir = self.s.directory.resolve()
        self.workspace = self.s.workspace
        self.lock = self.s.lock
        self.db = self.s.db
        self.changes = Condition()
        self.revision = 0
        self._changed = False
        with self.lock:
            self.db.execute('PRAGMA busy_timeout=5000')

    @contextmanager
    def _tx(self):
        # HTTP 重放记录与业务写入共用最外层事务。
        with self.lock:
            if self.db.in_transaction:
                yield
            else:
                self._changed = False
                with self.s.tx():
                    yield
                if self._changed:
                    with self.changes:
                        self.revision += 1
                        self.changes.notify_all()

    def _rows(self, sql, args=()):
        cursor = self.db.execute(sql, args)
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, values)) for values in cursor]

    def _row(self, sql, args=()):
        return next(iter(self._rows(sql, args)), None)

    def _insert(self, table, fields, ignore=False):
        keys = ','.join(fields)
        placeholders = ','.join('?' for _ in fields)
        command = 'INSERT OR IGNORE' if ignore else 'INSERT'
        if table.startswith('v2_'):
            self._changed = True
        self.db.execute(f'{command} INTO {table} ({keys}) VALUES ({placeholders})', tuple(fields.values()))

    def _update(self, table, key, value, fields):
        if table.startswith('v2_'):
            self._changed = True
        assignments = ','.join(f'{field}=?' for field in fields)
        self.db.execute(f'UPDATE {table} SET {assignments} WHERE {key}=?', (*fields.values(), value))

    def _backup(self):
        directory = self.data_dir / 'backups'
        directory.mkdir(mode=0o700, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        destination = directory / f'runner-pre-v2-{stamp}.db'
        fd, temp = tempfile.mkstemp(prefix='.runner-pre-v2-', suffix='.db', dir=directory)
        try:
            # 写入事务固定当前快照，独立读连接通过 SQLite backup 读取 WAL 中的已提交数据。
            uri = (self.data_dir / 'runner.db').as_uri() + '?mode=ro'
            with closing(sqlite3.connect(uri, uri=True)) as source, closing(sqlite3.connect(temp)) as backup:
                source.backup(backup)
                backup.execute('PRAGMA journal_mode=DELETE')
            os.fsync(fd)
            os.replace(temp, destination)
            dirfd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
        finally:
            os.close(fd)
            Path(temp).unlink(missing_ok=True)
        return destination

    def _migrate_s2(self):
        if self.s.meta('v2_s2_status_migrated_at') is not None:
            return
        for table, columns in (
            ('v2_tasks', ('status_truth TEXT', 'last_activity_source TEXT', 'last_progress_source TEXT')),
            ('v2_nodes', ('step_index INTEGER', 'usage_json TEXT')),
        ):
            existing = {column[1] for column in self.db.execute(f'PRAGMA table_info({table})')}
            for column in columns:
                if column.split()[0] not in existing:
                    self.db.execute(f'ALTER TABLE {table} ADD COLUMN {column}')
        self.s.setmeta('v2_s2_status_migrated_at', now())

    def _migrate_s3(self):
        if self.s.meta('v2_s3_feishu_migrated_at') is not None:
            return
        for table, columns in FEISHU_COLUMNS.items():
            existing = {column[1] for column in self.db.execute(f'PRAGMA table_info({table})')}
            for column in columns:
                if column.split()[0] not in existing:
                    self.db.execute(f'ALTER TABLE {table} ADD COLUMN {column}')
        for statement in FEISHU_DDL.split(';'):
            if statement.strip():
                self.db.execute(statement)
        self.s.setmeta('v2_s3_feishu_migrated_at', now())

    def _migrate_s4(self):
        if self.s.meta('v2_s4_runtime_migrated_at') is not None:
            return
        for table, columns in (
            ('v2_material_bundles', ('desensitize_required INTEGER NOT NULL DEFAULT 0',)),
            ('v2_sessions', ('service_tier_confirmed TEXT', 'read_files_json TEXT', 'usage_json TEXT')),
        ):
            existing = {column[1] for column in self.db.execute(f'PRAGMA table_info({table})')}
            for column in columns:
                if column.split()[0] not in existing:
                    self.db.execute(f'ALTER TABLE {table} ADD COLUMN {column}')
        self.s.setmeta('v2_s4_runtime_migrated_at', now())

    def _migrate_chat(self):
        self.db.execute("""CREATE TABLE IF NOT EXISTS v2_owner_cursors(
            task_id TEXT NOT NULL, actor TEXT NOT NULL, session_id TEXT NOT NULL,
            node_seq INTEGER NOT NULL, bundle_version INTEGER NOT NULL,
            message_rowid INTEGER NOT NULL, reply_id INTEGER NOT NULL,
            PRIMARY KEY(task_id,actor,session_id)
        )""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS v2_chat_replies(
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, node_id TEXT,
            round_no INTEGER NOT NULL, text TEXT NOT NULL, at TEXT NOT NULL, outbox_key TEXT
        )""")
        self.db.execute('CREATE INDEX IF NOT EXISTS v2_chat_task ON v2_chat_replies(task_id,id)')
        # 旧安装也需获得任务列表中“最近发送结果”的查询索引。
        self.db.execute("CREATE INDEX IF NOT EXISTS v2_outbox_task_result "
                        "ON v2_outbox(task_id, created_at DESC) WHERE kind='result'")
        if not self.s.meta('v2_chat_migrated_at'):
            for row in self._rows("SELECT DISTINCT t.id FROM v2_tasks t JOIN v2_nodes n ON n.task_id=t.id "
                                  "WHERE t.legacy_readonly=0 AND n.status='running' "
                                  "AND t.status IN ('delivered','completed','failed','cancelled')"):
                self._close_nodes(row['id'])
            self.s.setmeta('v2_chat_migrated_at', now())

    def _migrate_execution_attempt(self):
        if self.s.meta('v2_execution_attempt_migrated_at') is not None:
            return
        columns = self.db.execute('PRAGMA table_info(v2_nodes)')
        if not any(column[1] == 'execution_attempt' for column in columns):
            self.db.execute('ALTER TABLE v2_nodes ADD COLUMN execution_attempt INTEGER NOT NULL DEFAULT 0')
        self.s.setmeta('v2_execution_attempt_migrated_at', now())

    def _close_nodes(self, task_id):
        for node in self._rows("SELECT * FROM v2_nodes WHERE task_id=? AND status IN ('running','starting','queued','waiting_user')",
                               (task_id,)):
            at = now()
            self._update('v2_nodes', 'id', node['id'], dict(
                status='cancelled', status_truth='fact', ended_at=at, updated_at=at))
            self._refresh_node_session(self._node(node['id']))
            self._event(task_id, 'node_cancelled', '任务已收口', node['id'])

    def migrate_legacy_tasks(self):
        with self._tx():
            first_import = self.s.meta('v2_migrated_at') is None
            if first_import:
                for statement in DDL.split(';'):
                    if statement.strip():
                        self.db.execute(statement)
            old_rows = self.db.execute(
                'SELECT t.id,t.body FROM tasks t WHERE NOT EXISTS (SELECT 1 FROM v2_tasks v WHERE v.id=t.id)'
            ).fetchall()
            marks = ','.join('?' for _ in RETIRED_WORKFLOWS)
            retired = self._rows(
                f'SELECT id,status FROM v2_tasks WHERE legacy_readonly=0 AND workflow_id IN ({marks})',
                RETIRED_WORKFLOWS,
            )
            backup = self._backup() if (first_import and old_rows) or retired else None
            at = now()
            for task_id, body in old_rows:
                old = json.loads(body)
                status = old.get('status', 'unknown')
                runtime = old.get('agent_runtime') or {}
                created = old.get('created_at') or old.get('updated_at') or at
                updated = old.get('updated_at') or created
                self._insert('v2_tasks', dict(
                    id=task_id, title=old.get('title') or task_id, title_source='legacy',
                    workspace=old.get('scope') or 'core', workflow_id='legacy.' + (old.get('workflow') or 'workspace'),
                    entry_type='legacy', owner=(runtime.get('agent') or 'codex').lower(), owner_source='legacy',
                    status='legacy_readonly', status_detail=f'已归档 · 只读（原状态：{status}）',
                    routing_json='{}', config_snapshot_json='{}', legacy_readonly=1, legacy_body_json=body,
                    created_at=created, updated_at=updated, last_activity_at=updated,
                ))
            if first_import:
                self.s.setmeta('v2_migrated_at', at)
            self._migrate_s2()
            self._migrate_s3()
            self._migrate_s4()
            self._migrate_chat()
            self._migrate_execution_attempt()
            for task in retired:
                task_id = task['id']
                detail = f"已归档 · 只读（原状态：{task['status']}）"
                self._update('v2_tasks', 'id', task_id, dict(
                    legacy_readonly=1, status='legacy_readonly', status_detail=detail,
                    needs_user=0, needs_user_summary=None,
                ))
                self.db.execute(
                    "UPDATE v2_outbox SET status=CASE status WHEN 'sending' THEN 'unknown_needs_check' "
                    "ELSE 'cancelled' END,next_retry_at=NULL WHERE task_id=? AND status IN ('pending','retry','sending')",
                    (task_id,),
                )
                self._event(task_id, 'workflow_archived', detail, detail={'previous_status': task['status']})
            return {'imported': len(old_rows), 'backup': str(backup) if backup else None}

    def _task(self, task_id, mutable=False):
        task = self._row('SELECT * FROM v2_tasks WHERE id=?', (task_id,))
        if not task:
            raise RunnerError('任务不存在')
        if mutable and task['legacy_readonly']:
            raise RunnerError(READONLY_ERROR)
        return task

    def is_legacy_readonly(self, task_id):
        with self.lock:
            row = self.db.execute('SELECT legacy_readonly FROM v2_tasks WHERE id=?', (task_id,)).fetchone()
            return bool(row and row[0])

    def _node(self, node_id):
        node = self._row('SELECT * FROM v2_nodes WHERE id=?', (node_id,))
        if not node:
            raise RunnerError('节点不存在')
        return node

    def _bump(self, task_id, **fields):
        task = self._task(task_id, mutable=True)
        at = now()
        if (task['entry_type'] == 'feishu' and fields.get('status') in {'dispatched', 'running'}
                and not task['dispatched_at']):
            fields.setdefault('dispatched_at', at)
        if 'status_detail' in fields and fields.get('last_activity_source'):
            fields['last_progress_source'] = fields['last_activity_source']
        self._update('v2_tasks', 'id', task_id, dict(
            updated_at=at, last_activity_at=at, version=task['version'] + 1, **fields,
        ))
        if fields.get('status') in TERMINAL_TASK_STATES:
            self._close_nodes(task_id)
        return self._task(task_id)

    def _event(self, task_id, event_type, summary, node_id=None, truth='fact', detail=None):
        self._insert('v2_events', dict(task_id=task_id, node_id=node_id, event_type=event_type,
                                     summary=summary, truth_kind=_truth(truth), at=now(),
                                     detail_json=canonical(detail) if detail is not None else None))

    def _replay(self, kind, request_id, payload, operation):
        if not request_id:
            return operation()
        encoded = canonical(payload)
        row = self._row('SELECT payload,result FROM v2_requests WHERE kind=? AND id=?', (kind, request_id))
        if row:
            if row['payload'] != encoded:
                raise RunnerError('相同请求 ID 的内容不一致')
            return json.loads(row['result'])
        result = operation()
        self._insert('v2_requests', dict(kind=kind, id=request_id, payload=encoded, result=canonical(result)))
        return result

    def open_or_get_task(self, *, request_id=None, task_id=None, workflow_id='workspace',
                         workspace='', title=None, goal=None, owner=None,
                         origin_conversation_id=None, entry_type='manual', origin_chat_id=None,
                         origin_message_id=None, origin_account=None, title_source=None, owner_source=None):
        payload = {key: value for key, value in locals().items() if key not in {'self', 'request_id'}}

        def open_task():
            if task_id:
                return self._task(task_id, mutable=True)
            if origin_conversation_id:
                closed = tuple(sorted(TERMINAL_TASK_STATES))
                placeholders = ','.join('?' for _ in closed)
                task = self._row(
                    'SELECT * FROM v2_tasks WHERE origin_conversation_id=? AND legacy_readonly=0 '
                    f'AND status NOT IN ({placeholders}) ORDER BY last_activity_at DESC LIMIT 1',
                    (origin_conversation_id, *closed))
                if task:
                    return task
            at = now()
            new_id = uid()
            self._insert('v2_tasks', dict(
                id=new_id, title=title or goal or '新任务', title_source=title_source or ('manual' if title else 'goal' if goal else 'default'),
                workspace=workspace, workflow_id=workflow_id, entry_type=entry_type,
                owner=(owner or 'codex').lower(), owner_source=owner_source or ('manual' if owner else 'default'),
                status='received', status_detail=STATUS_LABELS['received'], routing_json=canonical({'goal': goal}),
                config_snapshot_json='{}', origin_conversation_id=origin_conversation_id,
                origin_chat_id=origin_chat_id, origin_message_id=origin_message_id, origin_account=origin_account,
                created_at=at, updated_at=at, last_activity_at=at,
            ))
            self._event(new_id, 'task_opened', '已登记任务')
            return self._task(new_id)

        with self._tx():
            task = self._replay('open', request_id, payload, open_task)
            return self._task(task['id'], mutable=True)

    def touch_task(self, task_id, text=None, truth='agent_reported', source='ct task touch', *,
                   node_id=None, execution_attempt=None):
        with self._tx():
            task = self._task(task_id, mutable=True)
            if node_id is not None:
                node = self._node(node_id)
                self._check_execution_attempt(node, execution_attempt)
                if node['task_id'] != task_id or node['status'] != 'running':
                    raise RunnerError('节点当前状态不可更新任务进度')
            summary = text or task['status_detail']
            self._event(task_id, 'task_progress', summary, truth=truth)
            return self._bump(task_id, status_detail=summary, status_truth=truth, last_activity_source=source)

    @staticmethod
    def _check_execution_attempt(node, attempt):
        # 旧节点及首轮上报沿用原有调用方式。重领后必须携带执行代次。
        if attempt is None:
            attempt = 0
        if type(attempt) is not int or attempt != node.get('execution_attempt', 0):
            raise RunnerError('节点执行已被替换，请核对当前记录')

    def start_node(self, task_id, *, key, title, role, actor, tool, parent_node_id=None,
                   tier=None, sandbox=None, status_truth='fact', progress_text=None,
                   model_configured=None, effort_configured=None, model_confirmed=None,
                   effort_confirmed=None, service_tier_confirmed=None, session_id=None, cwd=None,
                   transcript_path=None, pid=None, external_call_id=None, brief_hash=None,
                   bundle_version=None, read_files=None, step_index=None, source=None,
                   parent_execution_attempt=None):
        with self._tx():
            task = self._task(task_id, mutable=True)
            if task['status'] in TERMINAL_TASK_STATES:
                raise RunnerError('任务当前状态不可启动节点')
            if parent_node_id:
                parent = self._node(parent_node_id)
                if parent['task_id'] != task_id:
                    raise RunnerError('父节点不属于该任务')
                self._check_execution_attempt(parent, parent_execution_attempt)
                if parent_execution_attempt is not None and parent['status'] != 'running':
                    raise RunnerError('父节点当前状态不可委派')
            at = now()
            node_id = uid()
            seq = self.db.execute('SELECT COALESCE(MAX(seq),0)+1 FROM v2_nodes WHERE task_id=?',
                                  (task_id,)).fetchone()[0]
            self._insert('v2_nodes', dict(
                id=node_id, task_id=task_id, parent_node_id=parent_node_id, node_key=key, seq=seq,
                title=title, role=role, actor=actor, tool=tool, tier=tier, sandbox=sandbox,
                status='running', status_truth=_truth(status_truth), progress_text=progress_text,
                model_configured=model_configured, effort_configured=effort_configured,
                model_confirmed=model_confirmed, effort_confirmed=effort_confirmed,
                service_tier_confirmed=service_tier_confirmed, session_id=session_id, pid=pid,
                external_call_id=external_call_id, brief_hash=brief_hash, bundle_version=bundle_version,
                step_index=step_index,
                read_files_json=canonical(read_files) if read_files is not None else None, started_at=at, updated_at=at,
            ))
            node = self._node(node_id)
            self._refresh_node_session(node, cwd, transcript_path)
            self._bump(task_id, status='waiting_user' if task['needs_user'] else 'running',
                       status_detail=progress_text or title, status_truth=status_truth, last_activity_source=source)
            self._event(task_id, 'node_started', title, node_id, truth=status_truth)
            return node

    def update_node(self, node_id, *, text=None, status_truth='agent_reported',
                    session_id=None, cwd=None, transcript_path=None, pid=None,
                    model_confirmed=None, effort_confirmed=None, service_tier_confirmed=None, usage=None,
                    read_files=None, partial_output=None, source=None, execution_attempt=None):
        with self._tx():
            node = self._node(node_id)
            self._check_execution_attempt(node, execution_attempt)
            task_id = node['task_id']
            self._task(task_id, mutable=True)
            if node['status'] != 'running':
                raise RunnerError('节点当前状态不可更新进度')
            fields = dict(progress_text=text, session_id=session_id, pid=pid, output_text=partial_output,
                          read_files_json=canonical(read_files) if read_files is not None else None,
                          usage_json=canonical(usage) if usage is not None else None,
                          model_confirmed=model_confirmed, effort_confirmed=effort_confirmed,
                          service_tier_confirmed=service_tier_confirmed)
            self._update('v2_nodes', 'id', node_id, dict(
                updated_at=now(), status_truth=_truth(status_truth),
                **{key: value for key, value in fields.items() if value is not None},
            ))
            node = self._node(node_id)
            if any(value is not None for value in (session_id, cwd, transcript_path, pid, model_confirmed,
                                                    effort_confirmed, service_tier_confirmed)):
                self._refresh_node_session(node, cwd, transcript_path)
            if self._task(task_id)['status'] not in TERMINAL_TASK_STATES:
                self._bump(task_id, status_detail=text or node['title'], status_truth=status_truth,
                           last_activity_source=source)
            self._event(task_id, 'node_progress', text or node['title'], node_id, truth=status_truth)
            return node

    def finish_node(self, node_id, *, status, summary=None, output_text=None, exit_code=None,
                    transcript_path=None, status_truth='fact', error_text=None, artifacts=None,
                    session_id=None, model_confirmed=None, effort_confirmed=None, service_tier_confirmed=None,
                    read_files=None, usage=None, delegate=False, source=None, execution_attempt=None):
        if status not in NODE_END_STATES:
            raise RunnerError('无效的节点结束状态')
        with self._tx():
            node = self._node(node_id)
            self._check_execution_attempt(node, execution_attempt)
            task_id = node['task_id']
            task = self._task(task_id, mutable=True)
            if node['status'] != 'running':
                raise RunnerError('节点已结束，请核对现有记录')
            at = now()
            detail = summary or node['progress_text'] or node['title']
            observations = dict(session_id=session_id, model_confirmed=model_confirmed,
                                effort_confirmed=effort_confirmed, service_tier_confirmed=service_tier_confirmed,
                                read_files_json=canonical(read_files) if read_files is not None else None,
                                usage_json=canonical(usage) if usage is not None else None)
            self._update('v2_nodes', 'id', node_id, dict(
                status=status, status_truth=_truth(status_truth), output_summary=summary, output_text=output_text,
                exit_code=exit_code, error_text=error_text, artifacts_json=canonical(artifacts) if artifacts is not None else None,
                ended_at=at, updated_at=at,
                **{key: value for key, value in observations.items() if value is not None},
            ))
            node = self._node(node_id)
            self._refresh_node_session(node, transcript_path=transcript_path)
            if (node['external_call_id'] or '').startswith('s4:') and node['session_id']:
                session = self._row('SELECT id FROM v2_sessions WHERE tool=? AND session_id=?',
                                    (node['tool'], node['session_id']))
                self._update('v2_sessions', 'id', session['id'], {
                    'effort_confirmed': effort_confirmed, 'service_tier_confirmed': service_tier_confirmed,
                    'read_files_json': observations['read_files_json'], 'usage_json': observations['usage_json'],
                })
            self._event(task_id, 'node_finished', detail, node_id, truth=status_truth, detail={'status': status})
            if task['status'] not in TERMINAL_TASK_STATES:
                fields = dict(status_detail=detail, status_truth=status_truth, last_activity_source=source)
                if delegate and task['owner'] == 'antigravity':
                    if not task['needs_user']:
                        executor = AGENT_NAMES.get(node['tool'], node['tool'])
                        owner = AGENT_NAMES.get(task['owner'], task['owner'])
                        fields.update(status_detail=f'{executor} 子节点已完成，等待 {owner} 复核',
                                      status_truth='inferred')
                        self._event(task_id, 'awaiting_owner_review', fields['status_detail'], node_id, truth='inferred')
                elif status in {'failed', 'interrupted'} and not task['needs_user'] and not node['parent_node_id']:
                    fields['status'] = status
                self._bump(task_id, **fields)
            return node

    def _refresh_node_session(self, node, cwd=None, transcript_path=None):
        session_id = node['session_id']
        synthetic_id = 'node:' + node['id']
        if not session_id and (transcript_path or self._row(
                'SELECT id FROM v2_sessions WHERE tool=? AND session_id=?', (node['tool'], synthetic_id))):
            session_id = synthetic_id
        if session_id:
            self.upsert_session(
                node['task_id'], node_id=node['id'], tool=node['tool'], session_id=session_id,
                execution_attempt=node.get('execution_attempt', 0),
                state=node['status'], cwd=cwd, transcript_path=transcript_path, pid=node['pid'],
                model_confirmed=node['model_confirmed'], effort_confirmed=node['effort_confirmed'],
            )

    def upsert_session(self, task_id, *, tool, session_id, state, node_id=None, cwd=None,
                       transcript_path=None, pid=None, model_confirmed=None, effort_confirmed=None,
                       execution_attempt=None):
        with self._tx():
            self._task(task_id, mutable=True)
            if node_id:
                node = self._node(node_id)
                self._check_execution_attempt(node, execution_attempt)
                if node['task_id'] != task_id or node['tool'] != tool:
                    raise RunnerError('会话与任务节点不匹配')
                if node['status'] == 'running':
                    state = 'running'
            existing = self._row('SELECT * FROM v2_sessions WHERE tool=? AND session_id=?', (tool, session_id))
            if existing and existing['task_id'] != task_id:
                raise RunnerError('会话已登记在其他任务')
            if (existing and node_id and existing['node_id'] not in {None, node_id}
                    and self._node(existing['node_id'])['status'] == 'running'):
                raise RunnerError('同一会话已关联运行中的节点')
            existing = existing or {}
            if not node_id and existing.get('node_id') and self._node(existing['node_id'])['status'] == 'running':
                state = 'running'
            cwd = cwd if cwd is not None else existing.get('cwd')
            transcript = transcript_path if transcript_path is not None else existing.get('transcript_path')
            jump = resolve_session_jump(tool, session_id, state, cwd, transcript)
            at = now()
            fields = dict(task_id=task_id, node_id=node_id or existing.get('node_id'), tool=tool,
                          session_id=session_id, cwd=cwd,
                          transcript_path=jump.get('transcript_path') or
                          (jump.get('jump_target') if jump['jump_kind'] == 'transcript' else None) or transcript,
                          jump_kind=jump['jump_kind'], jump_target=jump.get('jump_target'), jump_label=jump['jump_label'],
                          state=state, pid=pid if pid is not None else existing.get('pid'),
                          model_confirmed=model_confirmed if model_confirmed is not None else existing.get('model_confirmed'),
                          effort_confirmed=effort_confirmed if effort_confirmed is not None else existing.get('effort_confirmed'),
                          updated_at=at)
            if existing:
                session_row_id = existing['id']
                self._update('v2_sessions', 'id', session_row_id, fields)
            else:
                session_row_id = uid()
                self._insert('v2_sessions', dict(id=session_row_id, created_at=at, **fields))
            return self._row('SELECT * FROM v2_sessions WHERE id=?', (session_row_id,))

    def enqueue_feishu(self, *, kind, account, chat_id, text, source,
                       task_id=None, question_id=None, reply_to=None):
        key = 'ct-' + digest(canonical([account, chat_id, kind, source]).encode())[:32]
        with self._tx():
            self._insert('v2_outbox', dict(
                idempotency_key=key, task_id=task_id, question_id=question_id, kind=kind,
                account=account, chat_id=chat_id, reply_to_message_id=reply_to,
                text_body=text, status='pending', created_at=now(),
            ), ignore=True)
        return key

    def _task_feishu_reply(self, task, kind, text, source, **fields):
        return self.enqueue_feishu(
            kind=kind, account=task['origin_account'], chat_id=task['origin_chat_id'],
            reply_to=task['origin_message_id'], task_id=task['id'], text=text, source=source, **fields,
        )

    def ask_question(self, task_id, *, prompt_text, node_id=None, session_id=None,
                     options=None, kind='decision', feishu_message_id=None, chat_id=None, execution_attempt=None):
        with self._tx():
            task = self._task(task_id, mutable=True)
            if task['status'] in TERMINAL_TASK_STATES:
                raise RunnerError('任务当前状态不可提问')
            if node_id:
                node = self._node(node_id)
                self._check_execution_attempt(node, execution_attempt)
                if node['task_id'] != task_id:
                    raise RunnerError('问题节点不属于该任务')
                if (node['external_call_id'] or '').startswith('s4:'):
                    if node['status'] != 'running' or node['actor'] != task['owner'] or node['role'] in {
                        'independent_plan', 'mechanical_execution',
                    }:
                        raise RunnerError('仅当前 owner 执行节点可提问')
                    session_id = node['session_id']
                    previous = self._row(
                        "SELECT * FROM v2_questions WHERE node_id=? AND prompt_text=? AND status='pending'",
                        (node_id, prompt_text))
                    if previous:
                        return previous
            self.db.execute("UPDATE v2_questions SET status='superseded',version=version+1 "
                            "WHERE task_id=? AND status='pending'", (task_id,))
            question_id = uid()
            self._insert('v2_questions', dict(
                id=question_id, task_id=task_id, node_id=node_id, session_id=session_id, prompt_text=prompt_text,
                options_json=canonical(options) if options is not None else None, kind=kind,
                feishu_message_id=feishu_message_id, chat_id=chat_id, status='pending', created_at=now(),
            ))
            self._bump(task_id, status='waiting_user', status_detail=STATUS_LABELS['waiting_user'],
                       needs_user=1, needs_user_summary=prompt_text)
            self._event(task_id, 'question_asked', prompt_text, node_id)
            if task['entry_type'] == 'feishu' and not feishu_message_id:
                from .chat import option_labels

                labels = option_labels(options)
                text = prompt_text
                if labels:
                    choices = '\n'.join(f'{index}. {label}' for index, label in enumerate(labels, 1))
                    text = f'{prompt_text}\n\n{choices}\n\n在本话题回复「选 1」等编号，也可以继续提问。'
                self._task_feishu_reply(task, 'question', text, question_id, question_id=question_id)
            return self._row('SELECT * FROM v2_questions WHERE id=?', (question_id,))

    def answer_question(self, task_id, question_id, *, version, answer_text, answer_message_id=None):
        with self._tx():
            self._task(task_id, mutable=True)
            question = self._row('SELECT * FROM v2_questions WHERE id=? AND task_id=?', (question_id, task_id))
            if not question:
                raise RunnerError('问题不存在')
            if question['status'] == 'superseded':
                raise RunnerError('该问题已被新问题替代，请回答最新问题')
            if question['status'] != 'pending' or type(version) is not int or version != question['version']:
                raise RunnerError('问题版本已变更或已回答，请刷新后查看')
            self._update('v2_questions', 'id', question_id, dict(
                status='answered', answer_text=answer_text, answer_message_id=answer_message_id,
                answered_at=now(), version=version + 1,
            ))
            if self._uncertain(task_id):
                self._bump(task_id, status='waiting_user', needs_user=1, needs_user_summary=UNKNOWN_ACTION)
            else:
                running = self._row("SELECT id FROM v2_nodes WHERE task_id=? AND status='running'", (task_id,))
                status = 'running' if running else 'dispatched'
                self._bump(task_id, status=status, status_detail='已记录你的回答', needs_user=0, needs_user_summary=None)
            self._event(task_id, 'question_answered', '已记录你的回答', question['node_id'])
            return self._row('SELECT * FROM v2_questions WHERE id=?', (question_id,))

    def _uncertain(self, task_id):
        return self._row("SELECT idempotency_key FROM v2_actions WHERE task_id=? AND status='unknown_needs_check' LIMIT 1",
                         (task_id,)) is not None

    def _has_unsettled_action(self, task_id):
        return self._row("SELECT 1 FROM v2_actions WHERE task_id=? "
                         "AND status IN ('leased','unknown_needs_check') LIMIT 1", (task_id,)) is not None

    def lease_action(self, task_id, node_id, *, actor, action_type, payload, assigned_actor=None, lease_owner=None,
                     execution_attempt=None):
        assigned_actor = actor if assigned_actor is None else assigned_actor
        lease_owner = actor if lease_owner is None else lease_owner
        with self._tx():
            task = self._task(task_id, mutable=True)
            node = self._node(node_id)
            self._check_execution_attempt(node, execution_attempt)
            if node['task_id'] != task_id:
                raise RunnerError('动作节点不属于该任务')
            if not actor or lease_owner != assigned_actor or actor != lease_owner:
                raise RunnerError('外部动作只允许指定执行者领取')
            encoded = canonical(payload)
            payload_hash = digest(encoded.encode())
            managed = 'workflow_yaml' in json.loads(task['config_snapshot_json'])
            if managed and (node['role'] not in {'orchestrate', 'specialty', 'work', 'analysis', 'decide', 'specs'} or node['actor'] != task['owner']
                            or node['actor'] != actor or not (node['external_call_id'] or '').startswith('s4:')):
                raise RunnerError('仅当前 owner 的工作节点可领取外部动作')
            identity = [task_id, action_type, payload_hash] if managed else [task_id, node_id, action_type, payload_hash]
            key = digest(canonical(identity).encode())
            previous = self._row('SELECT * FROM v2_actions WHERE idempotency_key=?', (key,))
            if previous:
                if actor != previous['assigned_actor'] or actor != previous['lease_owner']:
                    raise RunnerError('外部动作只允许指定执行者领取')
                if previous['status'] == 'unknown_needs_check':
                    raise RunnerError('外部动作结果未知，请人工核查，禁止自动重新领取')
                return dict(previous, acquired=False)
            if (node['status'] != 'running' or task['status'] in TERMINAL_TASK_STATES or self._uncertain(task_id)
                    or (managed and task['needs_user'])):
                raise RunnerError('节点或任务当前状态不可领取外部动作')
            at = now()
            fields = dict(idempotency_key=key, task_id=task_id, node_id=node_id, assigned_actor=assigned_actor,
                          action_type=action_type, payload_hash=payload_hash, payload_json=encoded,
                          lease_owner=lease_owner, status='leased', created_at=at, updated_at=at)
            self._insert('v2_actions', fields)
            self._bump(task_id)
            self._event(task_id, 'action_leased', action_type, node_id, detail={'key': key})
            return dict(self._row('SELECT * FROM v2_actions WHERE idempotency_key=?', (key,)), acquired=True)

    def complete_action(self, key, *, actor, status, result=None, error=None, node_id=None, execution_attempt=None):
        if status not in {'succeeded', 'failed', 'unknown_needs_check'}:
            raise RunnerError('无效的外部动作结束状态')
        with self._tx():
            action = self._row('SELECT * FROM v2_actions WHERE idempotency_key=?', (key,))
            if not action:
                raise RunnerError('外部动作不存在')
            task_id = action['task_id']
            self._task(task_id, mutable=True)
            if node_id is not None:
                if node_id != action['node_id']:
                    raise RunnerError('外部动作与上报节点不匹配')
                self._check_execution_attempt(self._node(node_id), execution_attempt)
            if not actor or actor != action['assigned_actor'] or actor != action['lease_owner']:
                raise RunnerError('外部动作只允许租约持有人上报')
            encoded = canonical(result) if result is not None else None
            if action['status'] == status and action['result_json'] == encoded and action['error_text'] == error:
                return action
            if action['status'] not in {'leased', 'unknown_needs_check'}:
                raise RunnerError('外部动作已结束，请核对现有记录')
            self._update('v2_actions', 'idempotency_key', key, dict(
                status=status, result_json=encoded, error_text=error, updated_at=now(),
            ))
            if status == 'unknown_needs_check':
                self._bump(task_id, status='waiting_user', status_detail=STATUS_LABELS['waiting_user'],
                           needs_user=1, needs_user_summary=UNKNOWN_ACTION)
            elif action['status'] == 'unknown_needs_check' and not self._uncertain(task_id):
                pending = self._row("SELECT prompt_text FROM v2_questions WHERE task_id=? AND status='pending'", (task_id,))
                self._bump(task_id, status='waiting_user' if pending else 'interrupted',
                           status_detail=STATUS_LABELS['waiting_user' if pending else 'interrupted'],
                           needs_user=int(bool(pending)), needs_user_summary=pending['prompt_text'] if pending else None)
            else:
                self._bump(task_id)
            self._event(task_id, 'action_' + status, action['action_type'], action['node_id'], detail={'key': key})
            return self._row('SELECT * FROM v2_actions WHERE idempotency_key=?', (key,))

    def mark_action_unknown(self, key, *, actor, error=None, result=None):
        return self.complete_action(key, actor=actor, status='unknown_needs_check', error=error, result=result)

    def deliver_task(self, task_id, *, summary, result_text=None, delivery_receipt=None):
        with self._tx():
            task = self._task(task_id, mutable=True)
            if task['needs_user'] or self._has_unsettled_action(task_id):
                raise RunnerError('任务有待确认事项或未完成的外部动作，请核查后再交付')
            if task['status'] in TERMINAL_TASK_STATES:
                raise RunnerError('任务当前状态不可交付')
            if task['entry_type'] == 'feishu':
                text = result_text or summary
                routing = json.loads(task['routing_json'])
                round_no = routing.get('round_no', 1)
                key = self._task_feishu_reply(task, 'result', text, [task_id, round_no] if routing.get('chat_mode') else task_id)
                queued = self._row('SELECT text_body FROM v2_outbox WHERE idempotency_key=?', (key,))
                if queued['text_body'] != text or (task['result_summary'] is not None and
                                                  task['result_summary'] != summary):
                    raise RunnerError('已有交付结果在发件箱，请先核查其状态')
                if routing.get('chat_mode'):
                    self.db.execute('UPDATE v2_chat_replies SET outbox_key=? WHERE id=('
                                    'SELECT MAX(id) FROM v2_chat_replies WHERE task_id=? AND round_no=? AND outbox_key IS NULL)',
                                    (key, task_id, round_no))
                return self._bump(task_id, result_summary=summary, result_text=result_text,
                                  status_detail='结果已入发件箱，等待飞书回执')
            if task['entry_type'] == 'antigravity_manual':
                receipt = delivery_receipt or {'channel': 'origin_conversation', 'at': now(),
                                               'conversation_id': task['origin_conversation_id']}
                owner = self._antigravity_owner(task_id)
                if owner:
                    at = now()
                    self._update('v2_nodes', 'id', owner['id'], dict(
                        status='succeeded', status_truth='agent_reported', progress_text='已回交结果',
                        output_summary=summary, ended_at=at, updated_at=at,
                    ))
                    self._refresh_node_session(self._node(owner['id']))
                self._event(task_id, 'task_delivered', summary, truth='agent_reported')
                return self._bump(task_id, status='completed', status_detail=STATUS_LABELS['completed'],
                                  status_truth='agent_reported', last_activity_source='ct task deliver',
                                  result_summary=summary, result_text=result_text,
                                  delivery_receipt_json=canonical(receipt))
            receipt = delivery_receipt or {'channel': 'local', 'at': now()}
            self._event(task_id, 'task_delivered', summary)
            return self._bump(task_id, status='completed', status_detail=STATUS_LABELS['completed'],
                              result_summary=summary, result_text=result_text, delivery_receipt_json=canonical(receipt))

    def require_workflow_boundary(self, task_id):
        task = self._task(task_id, mutable=True)
        if task['status'] in TERMINAL_TASK_STATES or task['result_summary'] is not None:
            raise RunnerError('请在下一轮消息中选择主 Agent')
        if self._row("SELECT id FROM v2_nodes WHERE task_id=? AND status='running'", (task_id,)):
            raise RunnerError('当前节点执行中，请在节点结束后重试')
        return task

    def reroute_feishu_task(self, task_id, routing, snapshot=None):
        task = self._task(task_id, mutable=True)
        if task['status'] in TERMINAL_TASK_STATES or task['result_summary'] is not None:
            raise RunnerError('任务已进入交付或结束，无法切换工作区')
        if self._row("SELECT 1 FROM v2_nodes WHERE task_id=? AND status='running'", (task_id,)):
            current = json.loads(task['routing_json'])
            current['pending_route'] = {'routing': routing, 'snapshot': snapshot}
            self._bump(task_id, routing_json=canonical(current))
            return False
        if self._uncertain(task_id):
            raise RunnerError('请先核查未决的外部动作，再切换工作区')
        routing['after_node_seq'] = self._row(
            'SELECT COALESCE(MAX(seq),0) AS seq FROM v2_nodes WHERE task_id=?', (task_id,))['seq']
        if snapshot:
            fields = dict(config_snapshot_json=snapshot)
        else:
            fields = {}
        status = task['status']
        if status in {'running', 'interrupted', 'dispatched'} or (
                status == 'waiting_user' and not task['collect_window_seconds']):
            self.db.execute("UPDATE v2_questions SET status='superseded',version=version+1 "
                            "WHERE task_id=? AND status='pending'", (task_id,))
            fields.update(status='dispatched', status_detail='已切换工作区，等待续接',
                          needs_user=0, needs_user_summary=None)
        self.db.execute(
            'UPDATE v2_material_bundles SET source_account=?,desensitize_required=? WHERE task_id=? AND version=?',
            (routing['source_account'], int(routing['desensitize_required']), task_id, task['latest_bundle_version']))
        self._bump(task_id, workspace=routing['workspace'], workflow_id=routing['workflow_id'],
                   owner=routing['owner'], owner_source=routing['owner_source'], dual_plan=int(routing['dual_plan']),
                   dual_plan_source=routing['dual_plan_source'], routing_json=canonical(routing),
                   decision_record_json=None, **fields)
        return True

    def _pre_dispatch_snapshot(self, task, routing):
        frozen = task['config_snapshot_json']
        if self._row("SELECT 1 FROM v2_nodes WHERE task_id=? AND actor<>'system' LIMIT 1", (task['id'],)):
            return frozen
        snapshot = json.loads(frozen)
        if snapshot.get('workflow_path') == 'builtin.local':
            # The original bindings stay frozen; owner handoffs are recorded in routing.
            return frozen
        if 'workflow_yaml' in snapshot:
            snapshot.update(owner=routing['owner'], owner_source=routing['owner_source'],
                            dual_plan=bool(routing['dual_plan']), dual_plan_source=routing['dual_plan_source'],
                            routing=routing)
            return canonical(snapshot)
        return frozen

    def switch_task_owner(self, task_id, *, owner, owner_source='app_explicit'):
        with self._tx():
            task = self._task(task_id, mutable=True)
            if not owner:
                raise RunnerError('请选择任务主 Agent')
            owner = owner.lower()
            if task['entry_type'] in {'feishu', 'app'}:
                self.require_workflow_boundary(task_id)
                routing = json.loads(task['routing_json'])
                snapshot = json.loads(task['config_snapshot_json'])
                if 'workflow_yaml' in snapshot:
                    from .workflows import load_yaml
                    if owner not in TARGETS or owner not in load_yaml(snapshot['workflow_yaml'])['owner']['allowed']:
                        raise RunnerError('该工作流不允许选择此主 Agent')
                if owner != task['owner']:
                    routing['handoff_after_seq'] = self._row(
                        'SELECT COALESCE(MAX(seq),0) AS seq FROM v2_nodes WHERE task_id=?', (task_id,))['seq']
                routing.update(owner=owner, owner_source=owner_source)
                if owner != task['owner']:
                    from .workflows import handoff_config
                    routing['owner_handoff_config'] = handoff_config(snapshot, owner, self.workspace)
                self._bump(task_id, routing_json=canonical(routing),
                           config_snapshot_json=self._pre_dispatch_snapshot(task, routing))
            self._event(task_id, 'owner_switched', f'主 Agent 已切换为 {owner}')
            return self._bump(task_id, owner=owner, owner_source=owner_source)

    def recover_on_boot(self, *, managed_only=False):
        count = 0
        with self._tx():
            for task in self._rows(
                    "SELECT DISTINCT t.id,t.status FROM v2_tasks t JOIN v2_nodes n ON n.task_id=t.id "
                    "WHERE n.status='running' AND t.legacy_readonly=0"):
                if task['status'] in TERMINAL_TASK_STATES:
                    self._close_nodes(task['id'])
            rows = self._rows("SELECT n.* FROM v2_nodes n JOIN v2_tasks t ON t.id=n.task_id "
                              "WHERE n.status='running' AND t.legacy_readonly=0 "
                              "AND NOT (t.entry_type='antigravity_manual' AND n.pid IS NULL)"
                              + (" AND n.external_call_id LIKE 's4:%'" if managed_only else ""))
            for node in rows:
                if _pid_alive(node['pid']):
                    continue
                at = now()
                reason = '后台重启时运行中断，待核查或续接'
                self._update('v2_nodes', 'id', node['id'], dict(
                    status='interrupted', progress_text=reason, status_truth='fact', ended_at=at, updated_at=at,
                ))
                self._refresh_node_session(self._node(node['id']))
                task = self._task(node['task_id'], mutable=True)
                if task['status'] not in TERMINAL_TASK_STATES:
                    self._recover_task(task)
                self._event(task['id'], 'node_interrupted_on_boot', reason, node['id'])
                count += 1
        return {'interrupted': count}

    def _recover_task(self, task):
        task_id = task['id']
        leased = self.db.execute(
            "UPDATE v2_actions SET status='unknown_needs_check',updated_at=? WHERE task_id=? AND status='leased'",
            (now(), task_id)).rowcount
        if leased or self._uncertain(task_id):
            actions = self._rows(
                "SELECT action_type,idempotency_key FROM v2_actions WHERE task_id=? AND status='unknown_needs_check'",
                (task_id,))
            detail = UNKNOWN_ACTION + '：' + '、'.join(action['action_type'] for action in actions)
            self._bump(task_id, status='waiting_user', status_detail=STATUS_LABELS['waiting_user'],
                       needs_user=1, needs_user_summary=detail)
            if task['entry_type'] == 'feishu':
                self._task_feishu_reply(task, 'action_check', detail,
                                        [task_id, sorted(action['idempotency_key'] for action in actions)])
        elif task['owner'] == 'antigravity' and task['entry_type'] in {'manual', 'antigravity_manual'}:
            self._bump(task_id, status_detail='后台已重启，等待会话下次上报')
        elif not task['needs_user']:
            self._bump(task_id, status='interrupted', status_detail=STATUS_LABELS['interrupted'])

    def _summary(self, task):
        child = task.pop('_idle_owner_work')
        ended = child == ''
        return dict(task, turn_ended=ended, doing_what=f'协作节点尚未结束 · {child}' if child else task['status_detail'],
                    status_label='本轮已结束' if ended else ('已归档 · 只读' if task['legacy_readonly'] else STATUS_LABELS[task['status']]))

    def list_tasks(self, limit=None, *, include_legacy=True):
        # 任务列表不展示正文、配置快照和旧版原始记录，避免每次轮询都从
        # SQLite 解码这些可能很大的字段。
        sql = f'''SELECT {{projection}}, {IDLE_OWNER_WORK} AS _idle_owner_work,
            (SELECT summary FROM v2_material_bundles b WHERE b.task_id=t.id AND b.version=t.latest_bundle_version)
                AS material_summary,
            (SELECT title FROM v2_nodes n WHERE n.task_id=t.id AND t.legacy_readonly=0 AND n.status='running' ORDER BY seq DESC LIMIT 1)
                AS current_node,
            EXISTS(SELECT 1 FROM v2_questions q WHERE q.task_id=t.id AND t.legacy_readonly=0 AND q.status='pending'
                AND q.feishu_message_id IS NOT NULL) AS question_sent,
            (SELECT status FROM v2_outbox o WHERE o.task_id=t.id AND o.kind='result'
                ORDER BY created_at DESC LIMIT 1) AS result_outbox_status
            FROM v2_tasks t'''
        if not include_legacy:
            sql += ' WHERE t.legacy_readonly=0'
        sql += ' ORDER BY last_activity_at DESC,id'
        args = ()
        if limit is not None:
            if type(limit) is not int or limit < 1:
                raise RunnerError('limit 必须是正整数')
            sql += ' LIMIT ?'
            args = (limit,)
        with self.lock:
            omitted = {'legacy_body_json', 'result_text', 'config_snapshot_json'}
            columns = [row[1] for row in self.db.execute('PRAGMA table_info(v2_tasks)')
                       if row[1] not in omitted]
            projection = ','.join('t."' + column.replace('"', '""') + '"' for column in columns)
            sql = sql.format(projection=projection)
            return [self._summary(task) for task in self._rows(sql, args)]

    def get_task_detail(self, task_id):
        with self.lock:
            row = self._row(f'SELECT t.*, {IDLE_OWNER_WORK} AS _idle_owner_work FROM v2_tasks t WHERE t.id=?', (task_id,))
            if row is None:
                raise RunnerError('任务不存在')
            detail = self._summary(row)
            detail['messages'] = self._rows(
                'SELECT * FROM v2_messages WHERE linked_task_id=? ORDER BY received_at,message_id', (task_id,))
            for name, ordering in (('nodes', 'seq,id'), ('sessions', 'created_at,id'), ('questions', 'created_at,id'),
                                   ('actions', 'created_at,idempotency_key'), ('events', 'id'), ('materials', 'item_index,id'),
                                   ('material_bundles', 'version'), ('outbox', 'created_at,idempotency_key')):
                detail[name] = self._rows(f'SELECT * FROM v2_{name} WHERE task_id=? ORDER BY {ordering}', (task_id,))
            detail['chat_replies'] = self._rows('SELECT * FROM v2_chat_replies WHERE task_id=? ORDER BY id', (task_id,))
            sessions = {(row['tool'], row['session_id']): row for row in detail['sessions']}
            for node in detail['nodes']:
                node['last_activity_at'] = node['updated_at']
                session = sessions.get((node['tool'], node['session_id'] or 'node:' + node['id']))
                node['transcript_path'] = session['transcript_path'] if session else None
            return detail

    def session_record(self, record_id):
        with self.lock:
            return (self._row('SELECT * FROM v2_sessions WHERE id=?', (record_id,)) or
                    self._row('SELECT * FROM v2_sessions WHERE node_id=? ORDER BY updated_at DESC,id LIMIT 1', (record_id,)) or
                    self._row('SELECT s.* FROM v2_nodes n JOIN v2_sessions s '
                              'ON s.tool=n.tool AND s.session_id=n.session_id WHERE n.id=?', (record_id,)) or
                    self._row('SELECT *,status AS state FROM v2_nodes WHERE id=? AND session_id IS NOT NULL', (record_id,)))

    def material_record(self, material_id):
        with self.lock:
            return self._row('SELECT * FROM v2_materials WHERE id=?', (material_id,))

    def antigravity_lookup(self, conversation_id, *, explicit_only=False):
        if not conversation_id:
            return None
        with self.lock:
            tasks = self._rows(
                "SELECT * FROM v2_tasks WHERE origin_conversation_id=? AND owner='antigravity' "
                "AND legacy_readonly=0 ORDER BY created_at DESC,id DESC" + ('' if explicit_only else ' LIMIT 1'),
                (conversation_id,),
            )
            return next((task for task in tasks if not explicit_only or self._antigravity_explicit(task)), None)

    def _antigravity_explicit(self, task):
        if task['entry_type'] != 'antigravity_manual' or task['owner_source'] != 'fixed_workflow':
            return True
        # 旧版显式登记的主节点以 agent_reported 启动，隐式建单以 fact 或 inferred 启动。
        return self._row(
            """SELECT 1 FROM v2_events e LEFT JOIN v2_nodes n ON n.id=e.node_id
               WHERE e.task_id=? AND (e.event_type='antigravity_task_registered'
                 OR (e.event_type='node_started' AND e.truth_kind='agent_reported'
                     AND n.node_key='owner' AND n.role='owner' AND n.tool='antigravity')) LIMIT 1""",
            (task['id'],),
        ) is not None

    def _antigravity_owner(self, task_id):
        return self._row(
            "SELECT * FROM v2_nodes WHERE task_id=? AND role='owner' AND tool='antigravity' ORDER BY seq LIMIT 1",
            (task_id,),
        )

    def antigravity_owner_event(self, conversation_id, *, source, task_id=None, workspace=None,
                                workflow_id=None, title=None, goal=None, title_source=None,
                                cwd=None, transcript_path=None, model_confirmed=None):
        with self._tx():
            explicit_open = source == 'ct task open'
            task = (self._task(task_id, mutable=True) if task_id else
                    self.antigravity_lookup(conversation_id, explicit_only=not explicit_open))
            if task and (task['owner'] != 'antigravity' or task['status'] in TERMINAL_TASK_STATES
                         or task['origin_conversation_id'] not in {None, conversation_id}):
                return None
            if not task:
                if not explicit_open or not (conversation_id and workflow_id and workspace):
                    return None
                task = self.open_or_get_task(
                    workspace=workspace, workflow_id=workflow_id, title=title, goal=goal, owner='antigravity',
                    owner_source='fixed_workflow', title_source=title_source, entry_type='antigravity_manual',
                    origin_conversation_id=conversation_id,
                )
            if task['owner'] != 'antigravity':
                return None
            if task['entry_type'] == 'manual':
                self._update('v2_tasks', 'id', task['id'], dict(
                    entry_type='antigravity_manual', origin_conversation_id=conversation_id,
                ))
            status, truth, text = {
                'PostToolUse': ('running', 'fact', '已装载工作流 ' + (workflow_id or '')),
                'PreInvocation': ('running', 'inferred', 'Antigravity 正在分析（推断自 PreInvocation）'),
                'Stop': ('idle', 'inferred', '本轮已结束，等你在 Antigravity 会话继续或确认'),
                'ct codex exec': ('running', 'inferred', 'Antigravity 已委派 Codex'),
                'ct exec': ('running', 'inferred', 'Antigravity 已委派执行 Bot'),
                'ct task open': ('running', 'agent_reported', 'Antigravity 已登记任务'),
            }[source]
            owner = self._antigravity_owner(task['id'])
            if owner and source in {'ct codex exec', 'ct task open', 'ct exec'}:
                if explicit_open and not self._antigravity_explicit(task):
                    self._event(task['id'], 'antigravity_task_registered', 'Antigravity 已登记任务',
                                owner['id'], truth='agent_reported')
                return owner
            activity_source = f'Antigravity {source}' if not source.startswith('ct ') else source
            if not owner:
                owner = self.start_node(
                    task['id'], key='owner', title='Antigravity', role='owner', actor='antigravity',
                    tool='antigravity', status_truth=truth, progress_text=text, session_id=conversation_id,
                    cwd=cwd, transcript_path=transcript_path, model_confirmed=model_confirmed,
                    source=activity_source,
                )
                if status == 'running':
                    return owner
            fields = dict(status=status, status_truth=truth, progress_text=text, updated_at=now())
            if model_confirmed:
                fields['model_confirmed'] = model_confirmed
            self._update('v2_nodes', 'id', owner['id'], fields)
            owner = self._node(owner['id'])
            self._refresh_node_session(owner, cwd=cwd, transcript_path=transcript_path)
            self._bump(task['id'], status_detail=text, status_truth=truth, last_activity_source=activity_source)
            self._event(task['id'], 'antigravity_owner_progress', text, owner['id'], truth=truth,
                        detail={'source': activity_source})
            return owner

    def antigravity_activity(self, task_id, source):
        with self._tx():
            task = self._task(task_id, mutable=True)
            if task['status'] not in TERMINAL_TASK_STATES:
                self._event(task_id, 'antigravity_tool_observed', source)
                self._bump(task_id, last_activity_source=source)

    def antigravity_delegate(self, task_id, *, external_call_id=None, bare=False, tool='codex',
                             title=None, role='evidence_or_execution', key=None, **fields):
        if tool not in TARGETS or (bare and tool != 'codex'):
            raise RunnerError('委派 Bot 须为 Codex、Claude Code 或 DSH')
        with self._tx():
            task = self._task(task_id, mutable=True)
            if task['status'] in TERMINAL_TASK_STATES:
                return None
            if external_call_id:
                existing = self._row(
                    "SELECT id FROM v2_nodes WHERE task_id=? AND tool=? AND external_call_id=?",
                    (task_id, tool, external_call_id),
                )
                if existing:
                    return None
            owner = self._antigravity_owner(task_id) if task['owner'] == 'antigravity' else None
            prefix = ('codex.bare.' if bare else 'codex.exec.') if tool == 'codex' else 'delegate.'
            return self.start_node(
                task_id, key=key or prefix + (external_call_id or uid()),
                title=title or {'codex': 'Codex 取证', 'claude_code': 'Claude Code 取证', 'dsh': 'DSH 取证'}[tool],
                role=role, actor=tool, tool=tool,
                parent_node_id=owner['id'] if owner else None, external_call_id=external_call_id,
                status_truth='fact', **fields,
            )

    def antigravity_bare_finish(self, task_id, external_call_id, *, session_id=None, transcript_path=None,
                                exit_code=None, error_text=None):
        with self._tx():
            node = self._row(
                "SELECT * FROM v2_nodes WHERE task_id=? AND node_key=? AND status='running'",
                (task_id, 'codex.bare.' + external_call_id),
            )
            if node:
                if session_id and self._row("SELECT id FROM v2_sessions WHERE tool='codex' AND session_id=?",
                                            (session_id,)):
                    session_id = transcript_path = None
                return self.finish_node(
                    node['id'], status='failed' if error_text or exit_code not in (None, 0) else 'succeeded',
                    summary='Antigravity 已收到命令结果（推断自 PostToolUse）',
                    session_id=session_id, transcript_path=transcript_path, exit_code=exit_code,
                    error_text=error_text, status_truth='inferred', delegate=True,
                    source='Antigravity PostToolUse run_command',
                )

    def report(self, operation, arguments, request_id):
        handlers = {
            'task.open': self.open_or_get_task, 'task.touch': self.touch_task, 'task.deliver': self.deliver_task,
            'task.switch_owner': self.switch_task_owner, 'node.start': self.start_node, 'node.progress': self.update_node,
            'node.finish': self.finish_node, 'session.upsert': self.upsert_session,
            'question.ask': self.ask_question, 'question.answer': self.answer_question,
            'action.lease': self.lease_action, 'action.finish': self.complete_action,
            'ag.owner': self.antigravity_owner_event, 'ag.delegate': self.antigravity_delegate,
            'ag.activity': self.antigravity_activity, 'ag.bare_finish': self.antigravity_bare_finish,
        }
        if not isinstance(arguments, dict) or not isinstance(request_id, str) or not request_id:
            raise RunnerError('上报需要请求 ID 与参数对象')
        if operation == 'ag.lookup':
            # A negative lookup must not persist private conversation IDs in the replay journal.
            return self.antigravity_lookup(**arguments)
        if operation == 'task.deliver':
            with self.lock:
                task = self._task(arguments['task_id'])
                if 'workflow_yaml' in json.loads(task['config_snapshot_json']):
                    raise RunnerError('受管任务由工作流复核并交付')
        if not isinstance(operation, str) or operation not in handlers:
            raise RunnerError('未知上报操作')
        with self._tx():
            repeated_lease = operation == 'action.lease' and self._row(
                "SELECT 1 FROM v2_requests WHERE kind='report' AND id=?", (request_id,))
            result = self._replay('report', request_id, [operation, arguments], lambda: handlers[operation](**arguments))
            if operation == 'action.lease' and result['acquired']:
                current = self._row('SELECT * FROM v2_actions WHERE idempotency_key=?', (result['idempotency_key'],))
                if current['status'] == 'unknown_needs_check':
                    raise RunnerError('外部动作结果未知，请人工核查，禁止自动重新领取')
                if repeated_lease or current['status'] != 'leased':
                    return dict(current, acquired=False)
            return result
