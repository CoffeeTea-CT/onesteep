"""读取 DeepSeek Harness 原生会话。列表优先使用 DSH 投影缓存。"""
from base64 import b64encode
from datetime import datetime, timezone
from functools import lru_cache
from hashlib import sha256
from itertools import islice
import io
import json
import os
from pathlib import Path
import re

from .context_usage import dsh_context_pressure, request_input_usage
from .native_history import file_stamp

_UUID = re.compile(r'(?:session-)?[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\Z')
_LOGS = ('session.v4.jsonl.zstd', 'session.v4.jsonl')
_MAX_LINE = 32 * 1024 * 1024
_MAX_PROJECTION = 2 * 1024 * 1024
_MAX_IMAGE = 20 * 1024 * 1024
_IMAGE_HASH = re.compile(r'sha256:([0-9a-f]{64})\Z')
_IMAGE_MIME = {'image/png', 'image/jpeg', 'image/webp', 'image/gif'}


def dsh_session_id(value):
    return isinstance(value, str) and _UUID.fullmatch(value) is not None


def dsh_home(home=None):
    if home is not None:
        home = Path(home).expanduser().resolve()
        # 显式针对其他 HOME 的测试和客户端查询不应读当前用户的覆盖目录。
        if home != Path.home().resolve():
            return home / '.dsh'
    return Path(os.environ.get('DSH_HOME') or Path.home() / '.dsh').expanduser().resolve()


def _records(path):
    with path.open('rb') as raw:
        decoder_error = ()
        if path.name.endswith('.zstd'):
            import zstandard
            stream = io.BufferedReader(zstandard.ZstdDecompressor().stream_reader(raw, read_across_frames=True))
            decoder_error = (zstandard.ZstdError,)
        else:
            stream = raw
        try:
            with stream:
                while line := stream.readline(_MAX_LINE + 1):
                    if len(line) > _MAX_LINE:
                        # 跳过超大的工具输出或请求负载，继续读取后续消息。
                        while not line.endswith(b'\n') and (line := stream.readline(_MAX_LINE + 1)):
                            pass
                        continue
                    try:
                        record = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if isinstance(record, dict):
                        yield record
        except decoder_error as exc:
            raise OSError('DeepSeek Harness 会话压缩数据无法读取') from exc


def _as_object(value):
    return value if isinstance(value, dict) else {}


def _signature(path):
    if path.is_symlink():
        return None
    try:
        sig = path.stat()
        if path.is_file():
            return sig.st_ino, sig.st_size, sig.st_mtime_ns
    except OSError:
        pass
    return None


def _session_files(root, session_id=None):
    sessions = root / 'sessions'
    if sessions.is_symlink():
        return
    try:
        for project in sessions.iterdir():
            if project.is_symlink() or not project.is_dir():
                continue
            if session_id:
                folders = (project / session_id,)
            else:
                folders = project.iterdir()
            for folder in folders:
                if not dsh_session_id(folder.name) or folder.is_symlink():
                    continue
                for log_name in _LOGS:
                    path = folder / log_name
                    if sig := _signature(path):
                        yield folder.name, path, sig
                        break
    except OSError:
        return


def dsh_session_path(session_id, home=None, *, root=None):
    if not dsh_session_id(session_id):
        return None
    found = max(_session_files(root or dsh_home(home), session_id), key=lambda row: row[2][2], default=None)
    return str(found[1]) if found else None


def _projection(root, session_id):
    path = root / 'storages/session_projcache/sessions' / (session_id + '.json')
    if not _signature(path) or path.resolve() != path:
        return None
    return path


def dsh_projection_path(session_id, home):
    if dsh_session_id(session_id):
        return dsh_home(home) / 'storages/session_projcache/sessions' / (session_id + '.json')


@lru_cache(maxsize=1024)
def _summary(session_id, path, sig, projection, projection_sig):
    if projection_sig and projection_sig[1] <= _MAX_PROJECTION:
        try:
            cached = _as_object(json.loads(projection.read_bytes()))
            projected = _as_object(cached.get('record'))
            identity = _as_object(projected.get('identity'))
            rows = _as_object(projected.get('rows'))
            if cached.get('version') == 7 and isinstance(identity.get('cwd'), str):
                def value(key):
                    return _as_object(rows.get(key)).get('val')
                if _as_object(value('subagent')).get('identity') or identity.get('delegationDepth'):
                    return None
                projected_title = value('title')
                explicit_title = isinstance(projected_title, str) and bool(projected_title.strip())
                title = projected_title if explicit_title else _as_object(value('titleInput')).get('first')
                if isinstance(title, dict):
                    title = title.get('text')  # 新版 DSH 将首条输入保存为 {seq, text}。
                selection = _as_object(value('modelSelection'))
                model, effort = _selection(_as_object(selection.get('lastUsed')))
                return identity['cwd'], title if isinstance(title, str) else '', value('agentPreset'), model, effort, explicit_title
        except (ValueError, OSError):
            pass
    # 新的命令行会话可能尚无桌面投影，按文件版本缓存首帧。
    try:
        with_header = _records(path)
        try:
            header = next(with_header, {})
        finally:
            with_header.close()
    except (ImportError, OSError, ValueError):
        return None
    if (header.get('type') != 'session' or header.get('id') != session_id or
            header.get('origin') == 'subagent' or header.get('delegationDepth')):
        return None
    return header.get('cwd'), '', header.get('agentPreset'), None, None, False


def _session_metadata(row, root):
    session_id, path, sig = row
    project = _projection(root, session_id)
    record = _summary(session_id, path, sig, project, _signature(project) if project else None)
    if record is None:
        return None
    cwd, title, preset, model, effort, explicit_title = record
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        return None
    return dict(session_id=session_id, cwd=cwd, title=title.strip()[:240] or 'DeepSeek Harness 对话', explicit_title=explicit_title,
                updated_at=datetime.fromtimestamp(sig[2] / 1_000_000_000, timezone.utc).isoformat(),
                transcript_path=str(path), headless_compatible=not preset, model=model, effort=effort)


def dsh_session_summary(session_id, home=None):
    """读取指定会话已有的本机摘要，无需恢复 Agent 或解析会话全文。"""
    if not dsh_session_id(session_id):
        return None
    root = dsh_home(home)
    found = max(_session_files(root, session_id), key=lambda row: row[2][2], default=None)
    return _session_metadata(found, root) if found else None


def iter_dsh_sessions(home=None, *, cwd=None):
    root = dsh_home(home)
    workspace = Path(cwd).expanduser().resolve() if cwd else None
    seen = set()
    for row in sorted(_session_files(root), key=lambda item: item[2][2], reverse=True):
        if row[0] in seen:
            continue
        item = _session_metadata(row, root)
        if item is None or (workspace is not None and not Path(item['cwd']).resolve().is_relative_to(workspace)):
            continue
        seen.add(row[0])
        yield item


def dsh_sessions(home=None, *, limit=100, cwd=None):
    return list(islice(iter_dsh_sessions(home, cwd=cwd), max(0, limit)))


def _selection(data):
    provider, model = data.get('provider'), data.get('model')
    if isinstance(model, str) and model:
        return (f'{provider}/{model}' if isinstance(provider, str) and provider else model,
                data.get('reasoningEffort'))
    return None, None


def _request_selection(data):
    header = _as_object(data.get('header'))
    config = _as_object(header.get('config'))
    model, effort = _selection(config)
    defaults = _as_object(header.get('adapterDefaults'))
    return model, effort or defaults.get('reasoningEffort')


def dsh_native_observations(path):
    """只投影最新轮次的请求设置和用量，用于确认实际走过的模型。"""
    model = effort = None
    usage = {}
    try:
        for event in _records(Path(path)):
            kind, data = event.get('type'), _as_object(event.get('data'))
            if kind == 'turn/start':
                model = effort = None
                usage.clear()
            elif kind == 'request/header':
                requested_model, requested_effort = _request_selection(data)
                if requested_model:
                    model, effort = requested_model, requested_effort
            elif kind == 'request/context' and not model:
                model, effort = _selection(data)
            elif kind == 'assistant/message':
                for key, value in _as_object(data.get('usage')).items():
                    if type(value) is int:
                        usage[key] = usage.get(key, 0) + value
    except (ImportError, OSError, ValueError):
        pass
    return model, effort, usage


def _image(root, value, *, metadata_only=False):
    ref = _as_object(value)
    match = _IMAGE_HASH.fullmatch(str(ref.get('attachmentId')))
    mime, length = ref.get('mediaType'), ref.get('bytes')
    if not match or not isinstance(mime, str) or mime not in _IMAGE_MIME or type(length) is not int:
        return None
    if not 0 < length <= _MAX_IMAGE:
        return None
    digest = match[1]
    path = root / 'attachments/objects' / digest[:2] / digest
    sig = _signature(path)
    if not sig or sig[1] != length or path.resolve() != path:
        return None
    if metadata_only:
        return True
    try:
        with path.open('rb') as stream:
            data = stream.read(length + 1)
    except OSError:
        return None
    if len(data) == length and sha256(data).hexdigest() == digest:
        return f'data:{mime};base64,' + b64encode(data).decode('ascii')
    return None


def _message(event, data, role, root, *, defer_images=False):
    content = data.get('content')
    if not isinstance(content, list):
        return None
    source = _as_object(data.get('source'))
    if role == 'user' and source and source.get('kind') != 'user':
        return None
    text = [block['text'] for block in content if isinstance(block, dict) and
            block.get('type') == 'text' and isinstance(block.get('text'), str)]
    reasoning = [block['text'] for block in content if isinstance(block, dict) and
                 block.get('type') == 'reasoning' and isinstance(block.get('text'), str)]
    attachments = [block.get('attachment') for block in content if isinstance(block, dict) and
                   block.get('type') == 'image' and isinstance(block.get('attachment'), dict)]
    images = attachments if defer_images else [image for ref in attachments if (image := _image(root, ref))]
    if not text and not reasoning and not images:
        return None
    return dict(role=role, text=''.join(text), reasoning=''.join(reasoning), timestamp=event.get('time'),
                usage=_as_object(event.get('data')).get('usage'), images=images)


def dsh_attachment_image(ref, home, *, metadata_only=False):
    return _image(dsh_home(home), ref, metadata_only=metadata_only)


def dsh_write_paths(cwd, tool):
    def paths(items, *, diffs=False):
        if not isinstance(items, list):
            return []
        return [item.get('path') for item in items if isinstance(item, dict)
                and (not diffs or item.get('type') == 'diff')]

    args = tool.get('input')
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (ValueError, RecursionError):
            args = None
    args = _as_object(args)
    name = tool.get('tool')
    writes = paths(tool.get('content'), diffs=True) + paths(tool.get('diffs'))
    if tool.get('kind') == 'edit':
        writes.extend(paths(tool.get('locations')))
    if (name in ('write', 'write_file', 'edit', 'edit_file', 'replace', 'replace_file_content', 'multi_edit')
            or (name == 'str_replace_editor' and args.get('command') in ('create', 'str_replace', 'insert'))):
        writes.append(args.get('file_path') or args.get('path'))
    return list(dict.fromkeys(os.path.abspath(Path(cwd) / path) for path in writes
                              if isinstance(path, str) and path.strip() and len(path) <= 4096 and '\0' not in path))


def dsh_history(session_id, home=None, *, include_messages=True, defer_images=False):
    if not dsh_session_id(session_id):
        return None
    root = dsh_home(home)
    found = max(_session_files(root, session_id), key=lambda row: row[2][2], default=None)
    if found is None or (item := _session_metadata(found, root)) is None:
        return None
    item.update(messages=[], model=None, effort=None, sandbox_mode=None, approval_policy=None)
    initial = file_stamp(found[1]) if include_messages else None
    last_seq = None
    turn_start = None
    last_input = None
    complete = True
    tool_parent = None
    tool_calls = {}
    try:
        for event in _records(found[1]):
            last_seq = event.get('seq')
            kind, data = event.get('type'), _as_object(event.get('data'))
            if kind == 'turn/start':
                turn_start = last_seq if type(last_seq) is int else None
                tool_parent = None
                tool_calls.clear()
            elif kind == 'turn/end':
                turn_start = None
                tool_parent = None
                tool_calls.clear()
            if include_messages and (kind in {'turn/start', 'request/header', 'model/selection'}
                                     or (isinstance(kind, str) and kind.startswith('compaction/'))):
                last_input = None
            if include_messages and kind == 'assistant/message' and event.get('surfaceOp') in (None, 'append'):
                last_input = request_input_usage(data.get('usage'), 'inputTokens', 'cacheReadTokens', 'cacheWriteTokens')
            if kind == 'session':
                if (event.get('id') != session_id or event.get('origin') == 'subagent' or
                        event.get('delegationDepth') or event.get('cwd') != item['cwd']):
                    return None
                item['headless_compatible'] = not event.get('agentPreset')
            if kind == 'session/title' and isinstance(data.get('title'), str):
                item['title'] = data['title'][:240]
                item['explicit_title'] = bool(item['title'].strip())
            elif kind in {'request/header', 'request/context', 'model/selection'}:
                model, effort = _request_selection(data) if kind == 'request/header' else _selection(data)
                if model:
                    if kind != 'request/context' or model != item['model'] or effort:
                        item['effort'] = effort
                    item['model'] = model
            elif kind == 'sandbox/mode':
                item['sandbox_mode'] = data.get('mode')
            elif kind == 'approval/policy':
                item['approval_policy'] = data.get('policy')
            elif kind == 'agent-preset/selected':
                item['headless_compatible'] = not data.get('agentPreset')
            elif include_messages and kind == 'tool/call':
                if tool_parent:
                    turn, step, message = tool_parent
                    if (turn, step) == (data.get('turn'), data.get('step')):
                        message['progress'] = True
                call_id = data.get('callId')
                if isinstance(call_id, str) and call_id:
                    tool_calls[call_id] = dict(tool=data.get('name'), input=data.get('arguments'))
            elif include_messages and kind == 'tool/result':
                message = _as_object(data.get('message'))
                call_id = _as_object(message.get('source')).get('callId')
                call = tool_calls.pop(call_id, None) if isinstance(call_id, str) else None
                content = message.get('content')
                block = _as_object(content[0]) if isinstance(content, list) and content else {}
                if (call and block.get('type') == 'tool-result' and block.get('toolCallId') == call_id
                        and not data.get('error') and not block.get('isError')):
                    meta = _as_object(data.get('meta')) or _as_object(block.get('meta'))
                    writes = dsh_write_paths(item['cwd'], dict(call, diffs=meta.get('diffs')))
                    if writes:
                        item['messages'].append(dict(role='tool', step=dict(id=call_id, label=call['tool']
                                                         or '调用工具', detail='', reads=[], writes=writes)))
            elif (include_messages and kind in {'user/message', 'assistant/message'} and
                  event.get('surfaceOp') in (None, 'append')):
                role = kind.split('/')[0]
                content = _as_object(data.get('message')) or data
                message = _message(event, content, role, root, defer_images=defer_images)
                tool_parent = None
                if message:
                    message.update(model=item['model'], effort=item['effort'])
                    if turn_start is not None:
                        message['turn_start'] = turn_start
                    if role == 'assistant':
                        message['progress'] = any(isinstance(block, dict) and block.get('type') == 'tool-call'
                                                  for block in content['content'])
                        tool_parent = data.get('turn'), data.get('step'), message
                    item['messages'].append(message)
    except (ImportError, OSError, ValueError):
        if not item['messages']:
            return None
        last_seq = None
        complete = False
    if include_messages:
        projection = dsh_projection_path(session_id, home)
        projected = file_stamp(projection)
        exact = _history_context(root, session_id, found, last_seq) if type(last_seq) is int else None
        if complete and _signature(found[1]) == found[2]:
            item['context_usage'] = exact or last_input
        if initial:
            item['_history_stamp'] = initial, projected
            item['_history_consistent'] = (complete and file_stamp(found[1]) == initial and
                                           file_stamp(projection) == projected)
    return item


def _history_context(root, session_id, found, last_seq):
    project = _projection(root, session_id)
    try:
        if project is None or project.stat().st_size > _MAX_PROJECTION:
            return None
        snapshot = _as_object(json.loads(project.read_bytes()))
    except (OSError, ValueError):
        return None
    rows = _as_object(_as_object(snapshot.get('record')).get('rows'))
    context = _as_object(rows.get('contextPressure'))
    if (snapshot.get('version') != 7 or context.get('ver') != 5 or
            context.get('seq') != last_seq or _signature(found[1]) != found[2]):
        return None
    return dsh_context_pressure(_as_object(context.get('val')))
