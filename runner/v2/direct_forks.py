"""按已完成的 Codex 原生轮次派生会话，保留本地来源和边界。"""
from collections import OrderedDict
from functools import lru_cache
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Lock

from ..codex_appserver import CodexAppServerError
from ..util import RunnerError
from .native_goals import CodexGoals
from .schema import codex_directory, session_uuid


def _binding(chat, row):
    cwd = Path(row['cwd'])
    matched = chat.registry.for_path(cwd)
    if not matched or matched['id'] != row['workspace']:
        raise RunnerError('来源会话的工作区绑定已变化')
    binding = next((item['binding'] for item in chat.registry.list(include_binding=True)
                    if item['id'] == row['workspace']), None)
    if binding is None:
        raise RunnerError('来源工作区已解绑或被替换')
    return binding


def _header(path):
    with Path(path).open('rb') as handle:
        return json.loads(handle.readline(4 * 1024 * 1024))


def _base(row, record=None):
    try:
        if record is None:
            with Path(row['path']).open('rb') as handle:
                first = handle.readline(4 * 1024 * 1024)
            if b'"history_base"' not in first:
                return None
            record = json.loads(first)
        payload = record.get('payload') or {}
        link = payload.get('history_base')
        if link is None:
            return None
        if not isinstance(link, dict):
            raise RunnerError('原生分支的继承边界无效')
        nominal, parent, end, offset = (payload.get('forked_from_id'), link.get('thread_id'),
                                        link.get('end_ordinal_exclusive'), link.get('end_byte_offset'))
        fork_end = payload.get('forked_from_ordinal_exclusive')
        continuation = nominal is None and fork_end is None and parent == row['id']
        fork = session_uuid(nominal) and row['id'] not in (parent, nominal) and end == fork_end
        if (record.get('type') != 'session_meta' or payload.get('id') != row['id']
                or not session_uuid(parent) or not (continuation or fork)
                or type(end) is not int or end <= 0 or type(offset) is not int or offset <= 0
                or end != record.get('ordinal')):
            raise RunnerError('原生分支的继承边界无效')
        return nominal, parent, end, offset
    except OSError:
        return None
    except (UnicodeError, ValueError, TypeError, AttributeError) as exc:
        raise RunnerError('无法读取原生分支的继承边界') from exc


class DirectForks:
    def __init__(self, chat):
        self.chat = chat
        self.lock = Lock()
        self.receipts = {}
        self.prefix_lock = Lock()
        self.prefix_cache = OrderedDict()

    def inherited(self, row, *, relation=None):
        link = _base(row)
        if not link:
            return None
        binding = _binding(self.chat, row)
        ancestry = set()
        branch_source = None

        def parent_row(thread_id):
            source = self.chat._get('codex', thread_id, True)
            if (source['workspace'] != row['workspace'] or Path(source['cwd']) != Path(row['cwd'])
                    or _binding(self.chat, source) != binding):
                raise RunnerError('原生分支的继承来源已不在当前工作区')
            return source

        def read_link(current, entry):
            nonlocal branch_source
            identity = (current['id'], Path(current['path']))
            if identity in ancestry or len(ancestry) >= 32:
                raise RunnerError('原生分支的继承链无效')
            ancestry.add(identity)
            nominal, base, end, offset = entry
            if nominal is None:
                parent, ancestor, prefix = self._previous_segment(current, end, offset)
                previous = read_link(parent, ancestor) if ancestor else []
                return [*previous, *prefix]
            if branch_source is None:
                branch_source = nominal
            while nominal != base:
                source = parent_row(nominal)
                identity = (nominal, Path(source['path']))
                if identity in ancestry or len(ancestry) >= 32:
                    raise RunnerError('原生分支的继承链无效')
                ancestry.add(identity)
                intermediate = _base(source)
                while intermediate and intermediate[0] is None:
                    source, intermediate, _ = self._previous_segment(source, intermediate[2], intermediate[3])
                if not intermediate or intermediate[2] < end:
                    raise RunnerError('继承边界与原生来源不一致')
                nominal = intermediate[1]
            parent = parent_row(base)
            ancestor = _base(parent)
            while ancestor and ancestor[0] is None and ancestor[2] >= end:
                parent, ancestor, _ = self._previous_segment(parent, ancestor[2], ancestor[3])
            first = ancestor[2] if ancestor else 0
            if first >= end:
                raise RunnerError('原生分支的继承位置无效')
            previous = read_link(parent, ancestor) if ancestor else []
            return [*previous, *self._prefix(parent['path'], first, end, offset)]

        records = read_link(row, link)
        if _binding(self.chat, row) != binding:
            raise RunnerError('工作区绑定变更，无法读取原生分支')
        if relation is not None and branch_source is not None:
            relation['forked_from'] = branch_source
        return records

    def _previous_segment(self, row, end, offset):
        root = codex_directory(self.chat.home)
        pattern = re.compile(r'.+-' + re.escape(row['id']) + r'(?:_[0-9a-fA-F-]{36})?\.jsonl')
        current = Path(row['path'])
        matches = []
        for folder, glob in ((root / 'sessions', '*/*/*/rollout-*.jsonl'),
                             (root / 'archived_sessions', 'rollout-*.jsonl')):
            for path in folder.glob(glob):
                if path == current or not pattern.fullmatch(path.name):
                    continue
                try:
                    if path.resolve(strict=True) != path or path.stat().st_size < offset:
                        continue
                    header = _header(path)
                    payload = header.get('payload') or {}
                    first = header.get('ordinal')
                    if (header.get('type') != 'session_meta' or payload.get('id') != row['id']
                            or payload.get('cwd') != row['cwd'] or type(first) is not int or not 0 <= first < end):
                        continue
                    source = dict(row, path=path)
                    ancestor = _base(source, header)
                    if first and not ancestor:
                        continue
                    prefix = self._prefix(path, first, end, offset)
                except (AttributeError, OSError, RuntimeError, TypeError, ValueError, RunnerError):
                    continue
                matches.append((source, ancestor, prefix))
                if len(matches) > 1:
                    raise RunnerError('原生会话上一段日志存在多个匹配')
        if not matches:
            raise RunnerError('找不到与边界匹配的上一段原生会话日志')
        return matches[0]

    def _prefix(self, path, first, end, offset):
        try:
            with Path(path).open('rb') as handle:
                info = os.fstat(handle.fileno())
                key = (str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, first, end, offset)
                with self.prefix_lock:
                    if key in self.prefix_cache:
                        self.prefix_cache.move_to_end(key)
                        return self.prefix_cache[key]
                records = []
                for ordinal in range(first, end):
                    remaining = offset - handle.tell()
                    if remaining <= 0:
                        raise RunnerError('原生分支的继承范围未完整落盘')
                    line = handle.readline(remaining)
                    if not line.endswith(b'\n'):
                        raise RunnerError('原生分支的继承范围未完整落盘')
                    item = json.loads(line)
                    if not isinstance(item, dict) or item.get('ordinal') != ordinal:
                        raise RunnerError('原生分支的继承序号不一致')
                    records.append(item)
                after = os.fstat(handle.fileno())
                if handle.tell() != offset or (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
                    raise RunnerError('原生来源正在变化，请重新读取分支')
        except (OSError, ValueError, UnicodeError) as exc:
            raise RunnerError('无法读取原生分支的继承内容') from exc
        if offset <= 4 * 1024 * 1024:
            with self.prefix_lock:
                self.prefix_cache[key] = records
                while len(self.prefix_cache) > 4:
                    self.prefix_cache.popitem(last=False)
        return records

    def create(self, body, scope):
        if not isinstance(body, dict) or set(body) != {'agent','thread_id','turn_id','origin','request_id'}:
            raise RunnerError('会话分支参数不完整')
        if not session_uuid(scope) or not session_uuid(body['request_id']) or type(body['origin']) is not bool:
            raise RunnerError('会话分支的窗口或请求标识无效')
        key = scope, body['request_id']
        selection = (body['agent'], body['thread_id'], body['turn_id'], body['origin'])
        with self.lock:
            previous = self.receipts.get(key)
            if previous:
                if previous[0] != selection:
                    raise RunnerError('同一分支请求不能替换来源轮次')
                source = self.chat._get(selection[0], selection[1], selection[3])
                if _binding(self.chat, source) != previous[2]:
                    raise RunnerError('来源工作区已解绑或被替换')
                return previous[1]
            source = self.chat._get(selection[0], selection[1], selection[3])
            binding = _binding(self.chat, source)
            result = fork_through(self.chat, *selection)
            if _binding(self.chat, source) != binding:
                raise RunnerError('来源工作区已解绑或被替换')
            if len(self.receipts) >= 128:
                self.receipts.pop(next(iter(self.receipts)))
            self.receipts[key] = (selection, result, binding)
            return result


@lru_cache(maxsize=12)
def _has_boundary(executable, binary_stamp):
    # 旧客户端可能忽略未知 JSON 参数。先查它自己生成的协议，避免在旧版生成完整历史副本。
    try:
        with TemporaryDirectory(prefix='steep-fork-schema-') as temporary:
            root = Path(temporary)
            env = dict(os.environ, HOME=temporary, CODEX_HOME=temporary, TMPDIR=temporary)
            subprocess.run([executable, 'app-server', 'generate-json-schema', '--out', str(root / 'schema')],
                           cwd=root, timeout=8, check=True, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            schema = json.loads((root / 'schema/v2/ThreadForkParams.json').read_bytes())
            return 'lastTurnId' in schema.get('properties', {})
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def supported(executable):
    binary = shutil.which(executable)
    if not binary:
        return False
    try:
        stat = Path(binary).stat()
    except OSError:
        return False
    return _has_boundary(binary, (stat.st_mtime_ns, stat.st_size))


def fork_through(chat, agent, thread_id, turn_id, origin=False):
    if agent != 'codex' or not session_uuid(thread_id) or not session_uuid(turn_id) or not supported(chat.codex):
        raise RunnerError('此客户端不能按所选轮次建立分支')
    source = chat._get(agent, thread_id, origin)
    cwd = Path(source['cwd'])
    binding = _binding(chat, source)
    try:
        with CodexGoals(chat.codex, cwd, chat.home)._server() as server:
            def read(sid):
                return server.request('thread/read', {'threadId':sid, 'includeTurns':True}, timeout=20)['thread']

            parent = read(thread_id)
            turns = parent.get('turns', [])
            boundary = next((n for n, turn in enumerate(turns) if turn.get('id') == turn_id), None)
            if (parent.get('id') != thread_id or Path(parent.get('cwd', '')) != cwd or boundary is None
                    or turns[boundary].get('status') != 'completed'):
                raise RunnerError('找不到已完成的原生轮次')
            if _binding(chat, source) != binding:
                raise RunnerError('来源工作区已解绑或被替换')
            child = server.request('thread/fork', {'threadId':thread_id, 'lastTurnId':turn_id,
                                   'cwd':str(cwd), 'sandbox':'read-only', 'approvalPolicy':'never'}, timeout=30)['thread']
            if (not session_uuid(child.get('id')) or child['id'] == thread_id or Path(child.get('cwd', '')) != cwd
                    or child.get('forkedFromId') != thread_id):
                raise RunnerError('无法核对原生分支来源')
            actual = read(child['id'])
            if [t.get('id') for t in actual.get('turns', [])] != [t['id'] for t in turns[:boundary + 1]]:
                raise RunnerError('原生分支边界不一致')
            if _binding(chat, source) != binding:
                raise RunnerError('来源工作区已解绑或被替换')
            return {'agent':agent, 'id':child['id'], 'source':thread_id, 'through':turn_id}
    except (CodexAppServerError, KeyError, OSError, TypeError) as exc:
        raise RunnerError('原生客户端未完成按轮分支，请核对来源会话') from exc
