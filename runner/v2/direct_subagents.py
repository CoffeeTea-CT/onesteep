"""沿 Codex 本机索引读取归属于主会话的公开子 Agent 记录。"""
from collections import deque
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from stat import S_ISREG

from ..util import RunnerError, safe_text
from .schema import codex_directory, session_uuid


_MAX_METADATA = 2 * 1024 * 1024
_DETAIL_BYTES = 6 * 1024 * 1024
_MAX_EVENTS = 100
_TASK_NAME = re.compile(r'/[\w-]+(?:/[\w-]+)*', re.ASCII)
_TOOL_NAME = re.compile(r'[\w.-]{1,80}', re.ASCII)
_TOOL_LABELS = {
    'CommandExecution': '执行命令', 'FileChange': '修改文件', 'McpToolCall': '调用外部工具',
    'DynamicToolCall': '调用工具', 'WebSearch': '搜索网页', 'ImageView': '查看图片',
    'Extension': '使用扩展', 'CollabAgentToolCall': '协作调用',
    'commandExecution': '执行命令', 'fileChange': '修改文件', 'mcpToolCall': '调用外部工具',
    'dynamicToolCall': '调用工具', 'webSearch': '搜索网页', 'imageView': '查看图片',
    'collabAgentToolCall': '协作调用',
}
_TOOL_OUTCOMES = {'completed': 'completed', 'success': 'completed', 'failed': 'failed',
                  'declined': 'stopped', 'aborted': 'stopped', 'cancelled': 'stopped',
                  'inProgress': 'started', 'in_progress': 'started'}


def _dict(value):
    return value if isinstance(value, dict) else {}


def _record(line):
    try:
        return _dict(json.loads(line))
    except (ValueError, RecursionError):
        return {}


def _spawn(source):
    value = _record(source) if isinstance(source, str) else _dict(source)
    return _dict(_dict(value.get('subagent')).get('thread_spawn'))


def _text(value, limit):
    return safe_text(value).strip()[:limit]


def _public_message(item):
    phase, blocks = item.get('phase'), item.get('content')
    if phase not in ('commentary', 'final_answer') or not isinstance(blocks, list):
        return None, ''
    texts = [_text(block.get('text'), 24_000) for block in blocks[:24]
             if isinstance(block, dict) and block.get('type') in ('output_text', 'text', 'Text')]
    return ('progress' if phase == 'commentary' else 'reply'), '\n\n'.join(filter(None, texts))[:24_000]


def _cwd(path):
    try:
        path = Path(path)
        return path.resolve(strict=True) if path.is_absolute() else None
    except (OSError, RuntimeError, ValueError, TypeError):
        return None


def _identity(chat, workspace):
    return next((item['binding'] for item in chat.registry.list(include_binding=True) if item['id'] == workspace), None)


def _children(root, parent):
    database = root / 'state_5.sqlite'
    if not database.is_file():
        return []
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=2)) as connection:
        connection.row_factory = sqlite3.Row
        fields = {column['name'] for column in connection.execute('PRAGMA table_info(threads)')}
        if not {'id', 'source', 'cwd', 'rollout_path', 'archived'} <= fields:
            return []
        optional = ('agent_nickname', 'agent_role', 'agent_path', 'created_at_ms', 'created_at')
        select = ', '.join(f't.{field}' if field in fields else f'NULL AS {field}'
                           for field in ('id', 'source', 'cwd', 'rollout_path', *optional))
        edge = {column['name'] for column in connection.execute('PRAGMA table_info(thread_spawn_edges)')}
        if {'parent_thread_id', 'child_thread_id'} <= edge:
            source = 'thread_spawn_edges AS e JOIN threads AS t ON t.id=e.child_thread_id'
            relation = 'e.parent_thread_id=?'
            parameter = parent
        else:
            # 旧版本没有父子边索引，从索引表中的原生来源字段核对。
            source = 'threads AS t'
            relation = 't.source LIKE ?'
            parameter = f'%"thread_spawn"%"{parent}"%'
        query = (f'SELECT {select} FROM {source} WHERE t.archived=0 AND {relation} '
                 'ORDER BY created_at_ms, created_at, t.id')
        return connection.execute(query, (parameter,)).fetchall()


def _child(chat, root, parent, row):
    spawn = _spawn(row['source'])
    if not session_uuid(row['id']) or row['id'] == parent['id'] or spawn.get('parent_thread_id') != parent['id']:
        return None
    cwd = _cwd(row['cwd'])
    directory = chat.registry.for_path(str(cwd)) if cwd is not None else None
    if not directory or directory['id'] != parent['workspace']:
        return None
    try:
        path = Path(row['rollout_path']).resolve(strict=True)
        if not path.is_relative_to(root / 'sessions') or path.suffix != '.jsonl':
            return None
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not S_ISREG(info.st_mode):
                return None
            first = stream.readline(_MAX_METADATA + 1)
            if len(first) > _MAX_METADATA or not first.endswith(b'\n'):
                return None
            header = _record(first)
    except (OSError, RuntimeError, ValueError, TypeError):
        return None
    metadata = _dict(header.get('payload'))
    child_spawn = _spawn(metadata.get('source'))
    if (header.get('type') != 'session_meta' or metadata.get('id') != row['id']
            or child_spawn.get('parent_thread_id') != parent['id']
            or metadata.get('parent_thread_id', parent['id']) != parent['id'] or _cwd(metadata.get('cwd')) != cwd):
        return None
    task_name = spawn.get('agent_path') or row['agent_path']
    task_name = task_name if isinstance(task_name, str) and len(task_name) <= 240 and _TASK_NAME.fullmatch(task_name) else None
    if task_name and child_spawn.get('agent_path') not in (None, task_name):
        task_name = None
    # Codex 在主会话里展示派工名。原生索引的随机昵称仅用于没有派工名的旧会话。
    display = re.sub(r'[_-]+', ' ', task_name.rsplit('/', 1)[-1]).strip() if task_name else ''
    name = display[:1].upper() + display[1:] if display else _text(spawn.get('agent_nickname') or row['agent_nickname'], 60)
    return dict(id=row['id'], task_name=task_name, cwd=cwd, path=path,
                name=name or '子 Agent',
                role=_text(spawn.get('agent_role') or row['agent_role'], 40),
                identity=(info.st_dev, info.st_ino), metadata=metadata)


def _items(stream, boundary, history_inherited):
    if history_inherited and boundary is None:
        return 'unknown', [], True
    size = os.fstat(stream.fileno()).st_size
    start = max(0, size - _DETAIL_BYTES)
    shortened = start > 0
    stream.seek(start)
    if start:
        stream.readline(size - start)
    current = None
    status = 'unknown'
    events = deque(maxlen=_MAX_EVENTS)
    seen = {}

    def push(kind, payload, *, text='', tool_status=None):
        item_id = payload.get('id')
        identity = (kind, current, item_id if isinstance(item_id, str) and item_id else text)
        if prior := seen.get(identity):
            if tool_status:
                prior['status'] = tool_status
            return
        if len(seen) >= _MAX_EVENTS:
            del seen[next(iter(seen))]
        item = dict(kind=kind, text=text, status=tool_status)
        seen[identity] = item
        events.append(item)

    while stream.tell() < size:
        line = stream.readline(size - stream.tell())
        if not line.endswith(b'\n'):
            break
        if b'"event_msg"' not in line and b'"response_item"' not in line:
            continue
        record = _record(line)
        if boundary is not None and (type(record.get('ordinal')) is not int or record['ordinal'] < boundary):
            continue
        category, payload = record.get('type'), _dict(record.get('payload'))
        kind = payload.get('type')
        if category == 'event_msg' and kind in ('task_started', 'turn_started'):
            identifier = payload.get('turn_id')
            current = identifier if isinstance(identifier, str) else None
            status = 'started'
        elif category == 'event_msg' and kind in ('task_complete', 'turn_completed', 'turn_aborted', 'task_failed', 'turn_failed'):
            turn = payload.get('turn_id')
            if current and turn not in (None, current):
                continue
            current = turn if isinstance(turn, str) else current
            outcome = payload.get('status')
            status = ('stopped' if kind == 'turn_aborted' or outcome in ('interrupted', 'cancelled') else
                      'failed' if kind in ('task_failed', 'turn_failed') or outcome == 'failed' else 'completed')
        elif category == 'response_item' and kind == 'message' and payload.get('role') == 'assistant':
            metadata = _dict(payload.get('internal_chat_message_metadata_passthrough'))
            if current and metadata.get('turn_id') not in (None, current):
                continue
            message_kind, text = _public_message(payload)
            if text:
                push(message_kind, payload, text=text)
        elif category == 'event_msg' and kind in ('item_started', 'item_completed'):
            if current and payload.get('turn_id') not in (None, current):
                continue
            item = _dict(payload.get('item'))
            item_type = item.get('type')
            if kind == 'item_completed' and item_type in ('AgentMessage', 'agentMessage'):
                message_kind, text = _public_message(item)
                if text:
                    push(message_kind, item, text=text)
                continue
            label = _TOOL_LABELS.get(item_type) if isinstance(item_type, str) else None
            if not label:
                continue
            native_name = item.get('tool')
            if isinstance(native_name, str) and _TOOL_NAME.fullmatch(native_name):
                label += ' · ' + native_name
            item_status = item.get('status')
            tool_status = _TOOL_OUTCOMES.get(item_status) if isinstance(item_status, str) else None
            if kind == 'item_started':
                tool_status = 'started'
            elif not tool_status and item.get('type') in ('CommandExecution', 'commandExecution'):
                code = item.get('exit_code', item.get('exitCode'))
                if type(code) is int:
                    tool_status = 'completed' if code == 0 else 'failed'
            push('tool', dict(id=item.get('id')), text=label, tool_status=tool_status)
    return status, list(events), shortened or len(seen) >= _MAX_EVENTS


def _detail(child, known_version):
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(child['path'], flags), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != child['identity']:
                raise RunnerError('子 Agent 原生记录已变化，请重新打开')
            version = sha256(f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}".encode()).hexdigest()
            if known_version == version:
                return {'version': version, 'unchanged': True}
            metadata = child['metadata']
            boundary = metadata.get('subagent_history_start_ordinal')
            if type(boundary) is not int or boundary < 0:
                boundary = None
            status, events, shortened = _items(stream, boundary, bool(metadata.get('forked_from_id')))
            current = child['path'].stat(follow_symlinks=False)
            if (current.st_dev, current.st_ino) != child['identity']:
                raise RunnerError('子 Agent 原生记录已变化，请重新打开')
            return dict(version=version, status=status, events=events, shortened=shortened)
    except OSError as error:
        raise RunnerError('暂时无法读取子 Agent 的原生记录') from error


def snapshot(chat, query):
    def get(field):
        options = query.get(field, [])
        return options[0] if len(options) == 1 else None

    parent_id, child_id = get('parent'), get('child')
    workspace, binding = get('workspace'), get('binding')
    if not session_uuid(parent_id) or ('child' in query and not session_uuid(child_id)) or not binding:
        raise RunnerError('子 Agent 会话标识无效')
    parent = chat._get('codex', parent_id, get('origin') == '1')
    if parent['workspace'] != workspace or _identity(chat, workspace) != binding:
        raise RunnerError('主会话的工作区绑定已变化')
    root = codex_directory(chat.home)
    verified = []
    try:
        for row in _children(root, parent_id):
            if child := _child(chat, root, parent, row):
                verified.append(child)
    except (sqlite3.Error, OSError) as error:
        raise RunnerError('暂时无法读取 Codex 的父子会话索引') from error
    result = dict(parent=parent_id, children=[
        {field: row[field] for field in ('id', 'name', 'role', 'task_name')} for row in verified])
    if child_id:
        child = next((row for row in verified if row['id'] == child_id), None)
        if child is None:
            raise RunnerError('找不到此主会话下已验证的子 Agent')
        result['child'] = dict(id=child_id, **_detail(child, get('version')))
        directory = chat.registry.for_path(str(child['cwd']))
        if not directory or directory['id'] != workspace:
            raise RunnerError('子 Agent 所属的工作区已变化')
    if _identity(chat, workspace) != binding:
        raise RunnerError('主会话的工作区绑定已变化')
    return result
