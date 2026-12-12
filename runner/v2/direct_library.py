"""直接会话的本机摘要、运行态和可对照的已完成回复标记。"""

from collections import OrderedDict
from hashlib import sha256
from itertools import groupby, islice
import json
from operator import itemgetter
from pathlib import Path
from threading import Lock
from time import time

from ..util import RunnerError, atomic, canonical, safe_text
from .claude_session_index import source_stamp
from .dsh_sessions import dsh_session_id, dsh_session_summary
from .local_models import DIRECT_AGENTS
from .schema import session_uuid


_LIMIT = 200
SESSION_SOURCE_ORDER = ('codex', 'claude_code', 'antigravity', 'dsh')
_PROJECT_PAGE_SIZE = 20


def _session_key(agent, thread_id):
    if isinstance(agent, str) and agent in DIRECT_AGENTS and (dsh_session_id(thread_id) if agent == 'dsh' else session_uuid(thread_id)):
        return agent, thread_id
    return None


def _reply_hint(text):
    return sha256(' '.join(text.split())[-120:].encode(errors='replace')).hexdigest()


class DirectLibrary:
    def __init__(self, chat):
        self.chat = chat
        self.path = Path(chat.store.data_dir) / 'direct-reply-markers.json'
        self.lock = Lock()
        self.completed = OrderedDict()
        self.claude_cache = OrderedDict()
        try:
            if self.path.stat().st_size <= 512_000:
                for row in json.loads(self.path.read_text(encoding='utf-8'))[-_LIMIT:]:
                    if isinstance(row, dict) and (key := _session_key(row.get('agent'), row.get('id'))):
                        self.completed[key] = row
        except (OSError, TypeError, ValueError):
            pass

    def _workspaces(self):
        return {row['id']: row for row in self.chat.registry.list(include_binding=True)}

    def project_page(self, workspace, binding, agent='all', cursor=''):
        if not binding or self._workspaces().get(workspace, {}).get('binding') != binding:
            raise RunnerError('项目已解绑或目录已更换，请重新打开项目')
        if agent != 'all' and agent not in DIRECT_AGENTS:
            raise RunnerError('会话筛选的 Agent 无效')
        scope = sha256(canonical([workspace, binding, agent]).encode()).hexdigest()[:24]
        keys = dict.fromkeys(SESSION_SOURCE_ORDER, ())
        if cursor:
            parts = cursor.split(':', 3)
            if (len(parts) != 4 or parts[0] != scope or len(parts[1]) > 20 or not parts[1].isascii()
                    or not parts[1].removeprefix('-').isdecimal()
                    or not _session_key(parts[2], parts[3]) or agent not in ('all', parts[2])):
                raise RunnerError('项目会话分页位置无效，请重新展开项目')
            stamp = int(parts[1])
            if not -(2**63) <= stamp < 2**63:
                raise RunnerError('项目会话分页时间无效')
            last_source = SESSION_SOURCE_ORDER.index(parts[2])
            for rank, owner in enumerate(SESSION_SOURCE_ORDER):
                # 同一毫秒先按来源再按 ID；后续来源保留该毫秒的全部记录。
                last_id = parts[3] if rank == last_source else ('\uffff' if rank < last_source else '')
                keys[owner] = (-stamp, last_id)

        size = _PROJECT_PAGE_SIZE + 1
        blocked = self.chat._internal()
        sources = self.chat._thread_sources(workspace, blocked, size, page_keys=keys)
        groups = {}
        for owner in SESSION_SOURCE_ORDER:
            if agent not in ('all', owner):
                continue
            rows = sources[owner]
            if owner in ('dsh', 'antigravity'):
                # 这两个原生清单已按时间倒序；仅需排好同毫秒的记录即可提前停读。
                rows = (row for _, peers in groupby(rows, itemgetter('updated_at_ms'))
                        for row in sorted(peers, key=itemgetter('id'))
                        if (-row['updated_at_ms'], row['id']) > keys[owner])
            groups[owner] = list(islice(rows, size))
        page = self.chat._recent_rows(groups, size)
        if self._workspaces().get(workspace, {}).get('binding') != binding:
            raise RunnerError('项目绑定已变化，请重新打开项目')
        now_blocked = self.chat._internal()
        directories = {}
        for row in page:
            if row['cwd'] not in directories:
                directories[row['cwd']] = self.chat.registry.for_path(row['cwd'])
            if ((row['agent'], row['id']) in now_blocked or
                    (directories[row['cwd']] or {}).get('id') != workspace):
                raise RunnerError('项目会话归属已变化，请重新展开项目')
        next_cursor = None
        if len(page) > _PROJECT_PAGE_SIZE:
            page.pop()
            last = page[-1]
            next_cursor = f"{scope}:{last['updated_at_ms']}:{last['agent']}:{last['id']}"
        return dict(workspace=workspace, binding=binding, agent=agent, next=next_cursor,
                    threads=[self.chat._public(row) for row in page])

    def remember_binding(self, job):
        row = self._workspaces().get(job['workspace'])
        if row and row['path'] == str(job['workspace_root']):
            job['library_binding'] = row['binding']

    def record(self, job, kind, payload):
        if kind in ('delta', 'reply'):
            value = safe_text(payload.get('text'))
            if value or kind == 'reply':
                with self.lock:
                    history = job.get('library_reply_tail', '') if kind == 'delta' else ''
                    # 保留少量尾部文本供本机匹配，只把摘要写入完成状态。
                    job['library_reply_tail'] = (history + value)[-8192:]
            return
        if kind != 'done' or payload.get('error') or payload.get('cancelled'):
            return
        key = _session_key(job.get('agent'), job.get('thread_id'))
        binding = job.get('library_binding')
        if not key or not binding:
            return
        with self.lock:
            text = job.pop('library_reply_tail', '').strip()
            if not text:
                return
            self.completed[key] = dict(agent=key[0], id=key[1], workspace=job['workspace'], binding=binding,
                                       completion_id=job['id'], completed_at_ms=round(time() * 1000),
                                       reply_hint=_reply_hint(text))
            self.completed.move_to_end(key)
            while len(self.completed) > _LIMIT:
                self.completed.popitem(last=False)
            try:
                atomic(self.path, canonical(list(self.completed.values())).encode())
            except OSError:
                pass  # 磁盘不可写时也保留本次服务进程的完成标记。

    def _claude(self, thread_id):
        for path, cwd, fingerprint in self.chat._claude_candidates(thread_id):
            with self.lock:
                cached = self.claude_cache.get(path)
            if cached and cached[0] == fingerprint:
                yield cached[1]
                continue
            row = self.chat._claude_summary(path, cwd, fingerprint[3] // 1_000_000)
            try:
                if source_stamp(path.stat(follow_symlinks=False)) != fingerprint:
                    continue
            except OSError:
                continue
            with self.lock:
                self.claude_cache[path] = (fingerprint, row)
                self.claude_cache.move_to_end(path)
                if len(self.claude_cache) > _LIMIT:
                    self.claude_cache.popitem(last=False)
            yield row

    def _retained(self, keys, workspace):
        blocked = self.chat._internal()
        agy_ids = [thread_id for agent, thread_id in keys if agent == 'antigravity']
        agy = {row['id']: row for row in self.chat._agy_rows(workspace=workspace, blocked=blocked)
               if row['id'] in agy_ids} if agy_ids else {}
        for agent, thread_id in keys:
            if (agent, thread_id) in blocked:
                continue
            if agent == 'codex':
                row = next(self.chat._codex_rows(thread_id, workspace=workspace, blocked=blocked), None)
            elif agent == 'claude_code':
                row = next((item for item in self._claude(thread_id) if item and not item.get('_hidden')
                            and (workspace == 'all' or item['workspace'] == workspace)), None)
            elif agent == 'dsh':
                entry = dsh_session_summary(thread_id, self.chat.home)
                row = self.chat._dsh_row(entry) if entry else None
            else:
                row = agy.get(thread_id)
            if not row or (workspace != 'all' and row['workspace'] != workspace):
                continue
            # Claude 摘要缓存可能先于目录替换，读取时重新校验目前真实归属。
            current = self.chat.registry.for_path(row['cwd'])
            if current and current['id'] == row['workspace']:
                yield self.chat._public(row)

    def snapshot(self, workspace='all', agent='all', retained=()):
        workspaces = self._workspaces()
        if workspace != 'all' and workspace not in workspaces:
            raise RunnerError('工作区无效')
        if agent != 'all' and agent not in DIRECT_AGENTS:
            raise RunnerError('会话筛选的 Agent 无效')
        if len(retained) > _LIMIT:
            raise RunnerError('本机会话查询超出单次上限')
        keys = set()
        for item in retained:
            family, _, thread_id = item.partition('/')
            key = _session_key(family, thread_id)
            if key and agent in ('all', family):
                keys.add(key)
        with self.lock:
            activity = {key: row.copy() for key, row in self.completed.items()}

        with self.chat.lock:
            jobs = list(self.chat.jobs.values())
            for job in jobs:
                key = _session_key(job['agent'], job['thread_id'])
                if not key or job.get('done') or job['cancel'].is_set():
                    continue
                current = workspaces.get(job['workspace'])
                if not current or current['binding'] != job.get('library_binding'):
                    continue
                status = activity.setdefault(key, {})
                status.update(agent=key[0], id=key[1], workspace=job['workspace'], binding=current['binding'],
                              running=True)
                pending = job.get('pending_question')
                status['waiting'] = isinstance(pending, dict) and bool(pending.get('request_id'))

        visible = [row for row in activity.values()
                   if agent in ('all', row['agent']) and workspace in ('all', row['workspace'])
                   and workspaces.get(row['workspace'], {}).get('binding') == row['binding']]
        active_keys = {(row['agent'], row['id']) for row in visible if row.get('running')}
        keys.update(active_keys)
        rows = [dict(row, binding=workspaces[row['workspace']]['binding'])
                for row in self._retained(sorted(keys), workspace) if row['workspace'] in workspaces]
        return {'retained': rows, 'activity': visible}
