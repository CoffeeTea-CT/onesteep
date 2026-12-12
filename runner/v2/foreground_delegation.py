"""已绑定工作区内的只读 Antigravity 单轮委派队列。"""
from datetime import datetime, timedelta, timezone
import hmac
from pathlib import Path
import re
from secrets import token_urlsafe
from threading import Event, RLock, Thread
from time import monotonic
from uuid import uuid4

from ..collaboration_matrix import validate_partner_role_id
from ..util import RunnerError, canonical, digest

PATH = '/api/v2/foreground-delegation'
ACTIVE = {'pending', 'running'}
PENDING_SECONDS = 300
ONLINE_SECONDS = 20
RUN_SECONDS = 300
RETENTION_SECONDS = 900
CAPACITY = 96
ID = re.compile(r'[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', re.I)
PREVIEW = ('title', 'cwd', 'role', 'role_id', 'role_name', 'prompt', 'model', 'effort', 'sandbox')


def _label(body, key, size, *, optional=False):
    value = body.get(key)
    if optional and value in (None, ''):
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > size or '\0' in value:
        raise RunnerError(f'委派的 {key} 无效')
    return value


class ForegroundDelegations:
    def __init__(self, store, registry, run, *, clock=monotonic):
        self.store, self.registry, self.run, self.clock = store, registry, run, clock
        self.lock = RLock()
        self.rows, self.requests = {}, {}
        self.operator = None
        self.shutdown = Event()
        self.reaper = None

    def _notify(self):
        with self.store.changes:
            self.store.revision += 1
            self.store.changes.notify_all()

    def _target(self, fields, expected=None):
        try:
            cwd = Path(fields['cwd'])
            if not cwd.is_absolute() or cwd.resolve(strict=True) != cwd or not cwd.is_dir():
                raise ValueError
            info = cwd.stat()
        except (OSError, RuntimeError, ValueError):
            raise RunnerError('请选择已绑定工作区内真实存在的工作目录') from None
        match = self.registry.for_path(cwd)
        if not match or (fields.get('workspace') is not None and match['id'] != fields['workspace']):
            raise RunnerError('协作目录不属于所选工作区')
        cwd_identity = (info.st_dev, info.st_ino)
        if expected is not None and expected != cwd_identity:
            raise RunnerError('协作目录已变更，请重新发起')
        if fields.get('task_id') or fields.get('node_id'):
            with self.store.lock:
                role = 'independent_plan' if fields['role'] == 'peer' else 'mechanical_execution'
                valid = self.store._row(
                    "SELECT 1 FROM v2_nodes n JOIN v2_tasks t ON t.id=n.task_id "
                    "WHERE n.id=? AND t.id=? AND n.actor='antigravity' AND n.status='running' "
                    "AND t.workspace=? AND n.role=?",
                    (fields.get('node_id'), fields.get('task_id'), match['id'], role))
            if not valid:
                raise RunnerError('此委派与所选工作区内正在等待的协作节点不匹配')
        return match['id'], cwd_identity

    @staticmethod
    def _result(error=None, **fields):
        return dict(text='', session_id=None, model_confirmed=None, effort_confirmed=None,
                    read_files=[], exit_code=2 if error else 0, error=error) | fields

    @staticmethod
    def _public(row, *, caller=False):
        fields = ('id', 'status', 'workspace', *PREVIEW, 'task_id', 'node_id', 'requested_at', 'expires_at', 'error')
        result = {key: row[key] for key in fields}
        if caller and row['status'] not in ACTIVE:
            result['result'] = row['result']
        return result

    def _finish(self, row, status, result):
        row.update(status=status, result=result, error=result.get('error'), ended=self.clock())
        row['cancel'].set()
        self._notify()

    def _trim(self):
        now = self.clock()
        for row in list(self.rows.values()):
            if row['status'] in ACTIVE:
                if row['last_seen'] + ONLINE_SECONDS <= now:
                    self._finish(row, 'expired', self._result('原调用者已离线，协作未继续'))
                elif row['deadline'] <= now:
                    self._finish(row, 'expired', self._result('前台协作已超时'))
            elif row['ended'] + RETENTION_SECONDS <= now and self.operator != row['id']:
                self.rows.pop(row['id'])
                self.requests.pop(row['request_id'])

    def _reap(self):
        while not self.shutdown.wait(1):
            with self.lock:
                self._trim()
                self._schedule()

    def _schedule(self):
        if self.operator or self.shutdown.is_set():
            return
        row = next((row for row in self.rows.values() if row['status'] == 'pending'), None)
        if row is None:
            return
        self.operator = row['id']
        row['worker'] = Thread(target=self._perform, args=(row,), name='antigravity-collaboration', daemon=True)
        try:
            row['worker'].start()
        except RuntimeError:
            self.operator = None
            self._finish(row, 'failed', self._result('本机无法启动协作工作线程'))

    def create(self, body):
        allowed = {'request_id', 'workspace', *PREVIEW, 'task_id', 'node_id'}
        if set(body) - allowed:
            raise RunnerError('委派包含未支持的参数')
        request_id = _label(body, 'request_id', 36)
        if not ID.fullmatch(request_id):
            raise RunnerError('委派请求标识无效')
        if body.get('role') not in ('peer', 'execution') or body.get('sandbox') != 'read_only':
            raise RunnerError('Antigravity 前台协作只接受仅给定 Brief 的独立 Peer 或只读 Execution')
        fields = {key: _label(body, key, size, optional=optional) for key, size, optional in (
            ('cwd', 8192, False), ('title', 160, False), ('prompt', 25000, False), ('model', 160, True),
            ('effort', 80, True), ('workspace', 80, True), ('task_id', 64, True), ('node_id', 64, True),
            ('role_id', 32, True), ('role_name', 80, True))}
        kind = body['role']
        role_id = validate_partner_role_id(fields['role_id'] or kind)
        name = (fields['role_name'] or ('方案搭档' if kind == 'peer' else '执行搭档')).strip()
        if any(char in name for char in '\r\n\t'):
            raise RunnerError('搭档显示名须为单行文字')
        fields.update(role=kind, role_id=role_id, role_name=name, sandbox='read_only')
        if bool(fields['task_id']) != bool(fields['node_id']):
            raise RunnerError('委派任务关联需要任务与节点标识')
        fingerprint = digest(canonical(fields).encode('utf-8'))
        with self.lock:
            self._trim()
            if self.shutdown.is_set():
                raise RunnerError('本机服务正在关闭')
            prior = self.requests.get(request_id)
            if not prior and fields['node_id']:
                prior = next((row['id'] for row in self.rows.values() if row['node_id'] == fields['node_id']), None)
            if prior:
                row = self.rows[prior]
                if row['fingerprint'] != fingerprint:
                    raise RunnerError('同一委派请求标识不可替换输入')
                if row['status'] in ACTIVE:
                    row['last_seen'] = self.clock()
                return dict(self._public(row, caller=True), receipt_token=row['token'])
            if len(self.rows) >= CAPACITY or sum(row['status'] in ACTIVE for row in self.rows.values()) >= 16:
                raise RunnerError('前台协作待办已满，请稍后重新发起')
            fields['workspace'], identity = self._target(fields)
            stamp = datetime.now(timezone.utc)
            now = self.clock()
            row = dict(fields, id=uuid4().hex, request_id=request_id, fingerprint=fingerprint, token=token_urlsafe(32),
                       requested_at=stamp.isoformat(), expires_at=(stamp + timedelta(seconds=PENDING_SECONDS)).isoformat(),
                       deadline=now + PENDING_SECONDS, last_seen=now, status='pending', identity=identity,
                       cancel=Event(), error=None)
            self.rows[row['id']] = row
            self.requests[request_id] = row['id']
            if self.reaper is None:
                self.reaper = Thread(target=self._reap, name='foreground-expiry', daemon=True)
                self.reaper.start()
            self._notify()
            self._schedule()
            return dict(self._public(row, caller=True), receipt_token=row['token'])

    def list(self):
        with self.lock:
            self._trim()
            active = [self._public(row) for row in self.rows.values() if row['status'] in ACTIVE]
            ended = sorted((row for row in self.rows.values() if row['status'] not in ACTIVE),
                           key=lambda row: row['ended'], reverse=True)
            recent = [{key: row[key] for key in ('id', 'title', 'status', 'error')} for row in ended[:5]]
            return {'requests': active, 'recent': recent}

    def count(self):
        with self.lock:
            return sum(row['status'] in ACTIVE for row in self.rows.values())

    def _lookup(self, identifier, token=None, *, caller=False):
        row = self.rows.get(identifier)
        if not row or (caller and (not isinstance(token, str) or not token.isascii() or
                                  not hmac.compare_digest(token, row['token']))):
            raise RunnerError('找不到此协作请求或调用凭据已失效')
        return row

    def get(self, identifier, token):
        with self.lock:
            self._trim()
            row = self._lookup(identifier, token, caller=True)
            if row['status'] in ACTIVE:
                row['last_seen'] = self.clock()
            return self._public(row, caller=True)

    def cancel(self, identifier, token=None, *, caller=False):
        with self.lock:
            self._trim()
            row = self._lookup(identifier, token, caller=caller)
            if row['status'] in ACTIVE:
                self._finish(row, 'cancelled', self._result('前台协作已取消'))
            return self._public(row, caller=caller)

    def legacy_confirmation_status(self, identifier):
        with self.lock:
            self._trim()
            return self._public(self._lookup(identifier))

    def _perform(self, row):
        try:
            with self.lock:
                self._trim()
                if self.shutdown.is_set() or row['status'] != 'pending' or row['cancel'].is_set():
                    return
                self._target(row, row['identity'])
                row['status'] = 'running'
                row['deadline'] = self.clock() + RUN_SECONDS
                row['expires_at'] = (datetime.now(timezone.utc) + timedelta(seconds=RUN_SECONDS)).isoformat()
                self._notify()
            result = self.run({key: row[key] for key in (*PREVIEW, 'workspace')}, row['cancel'])
            with self.lock:
                self._trim()
                if row['status'] == 'running':
                    if not isinstance(result, dict):
                        result = self._result('Antigravity 未返回有效协作回执')
                    elif not result.get('exit_code') and not result.get('error'):
                        text, session = result.get('text'), result.get('session_id')
                        if (not isinstance(text, str) or not text.strip() or not isinstance(session, str)
                                or not session.strip()):
                            result = self._result('Antigravity 未返回完整协作答复与会话 ID')
                        elif row['role'] == 'peer' and result.get('isolation') != 'brief_only':
                            result = self._result('Antigravity Peer 未返回独立隔离回执')
                    self._finish(row, 'failed' if result.get('exit_code') or result.get('error') else 'succeeded', result)
        except Exception as error:
            with self.lock:
                if row['status'] in ACTIVE:
                    message = str(error) if isinstance(error, RunnerError) else '本机前台协作连接中断'
                    self._finish(row, 'failed', self._result(message))
        finally:
            with self.lock:
                self.operator = None
                self._trim()
                self._schedule()

    def close(self):
        self.shutdown.set()
        with self.lock:
            for row in self.rows.values():
                if row['status'] in ACTIVE:
                    self._finish(row, 'cancelled', self._result('本机服务已关闭'))
            worker = next((row.get('worker') for row in self.rows.values() if row['id'] == self.operator), None)
        if worker:
            worker.join(timeout=5)
        if self.reaper:
            self.reaper.join(timeout=2)
