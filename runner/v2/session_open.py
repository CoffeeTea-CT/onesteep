"""从本机已登记的会话和材料解析只读入口。"""
import json
from pathlib import Path
import os
import shlex
import shutil
import subprocess
from urllib.parse import quote

from ..util import RunnerError, atomic, uid
from .local_models import SYNTHETIC_MODELS, claude_model_ids, resolve_catalog_model
from .schema import codex_directory, resolve_session_jump, session_uuid

PREVIEW_BYTES = 128 * 1024
INLINE_IMAGE_TYPES = {'image/png', 'image/jpeg', 'image/gif', 'image/webp', 'image/avif'}


def _registered_file(value, roots, suffixes=None):
    try:
        path = Path(value).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise RunnerError('本机记录文件不存在') from exc
    if (not path.is_file() or not any(path.is_relative_to(root.resolve()) for root in roots)
            or (suffixes is not None and path.suffix.lower() not in suffixes)):
        raise RunnerError('记录文件不在允许的本机目录或格式范围内')
    return path


def _transcript_file(store, record, jump):
    home = Path.home()
    if record['tool'] == 'dsh':
        from .dsh_sessions import dsh_session_path
        if path := dsh_session_path(record['session_id'], home):
            return _registered_file(path, (Path(path).parent,), {'.jsonl', '.zstd'})
    if record['tool'] == 'codex':
        return _registered_file(jump.get('transcript_path') or record.get('transcript_path'),
                                (codex_directory(home), store.data_dir), {'.jsonl', '.log', '.txt', '.md'})
    return _registered_file(
        jump.get('transcript_path') or (jump.get('jump_target') if jump['jump_kind'] == 'transcript' else None)
        or record.get('transcript_path'),
        (home / '.codex', home / '.claude', home / '.gemini', store.data_dir),
        {'.jsonl', '.log', '.txt', '.md'},
    )


def _resolve(store, record_id):
    with store.lock:
        record = store.session_record(record_id)
        if not record:
            raise RunnerError('会话或节点不存在')
        live = store._row(
            "SELECT 1 FROM v2_nodes WHERE tool=? AND session_id=? AND "
            "(status IN ('running','starting') OR (tool='dsh' AND status='queued')) LIMIT 1",
            (record['tool'], record['session_id'])) if record['tool'] in {'claude_code', 'dsh'} else None
    state = 'running' if live else record['state']
    jump = resolve_session_jump(record['tool'], record['session_id'], state,
                                record.get('cwd'), record.get('transcript_path'))
    return record, jump


def _claude_context(record):
    try:
        cwd = Path(record['cwd']).expanduser().resolve() if record.get('cwd') else None
    except (OSError, RuntimeError, ValueError):
        return None, None
    fallback = Path.home() / '.local/bin/claude'
    claude = shutil.which('claude') or (str(fallback) if fallback.is_file() and os.access(fallback, os.X_OK) else None)
    return (cwd, claude) if cwd and cwd.is_dir() and claude else (None, None)


def _claude_resume_model(store, record, jump):
    model = None
    try:
        path = _transcript_file(store, record, jump)
        with path.open(encoding='utf-8', errors='replace') as transcript:
            for line in transcript:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if (not isinstance(row, dict) or row.get('type') != 'assistant' or row.get('isSidechain')
                        or row.get('isMeta') or row.get('isCompactSummary')):
                    continue
                message = row.get('message')
                candidate = message.get('model') if isinstance(message, dict) else None
                if isinstance(candidate, str) and candidate and candidate not in SYNTHETIC_MODELS:
                    model = candidate
    except (OSError, RunnerError):
        return None
    return resolve_catalog_model(claude_model_ids(Path.home()), model) if model else None


def _antigravity_context(record, store):
    from .local_models import agy_executable
    try:
        raw_cwd = record.get('cwd') or (str(store.workspace) if store.workspace else None)
        cwd = Path(raw_cwd).expanduser().resolve() if raw_cwd else None
    except (OSError, RuntimeError, ValueError):
        return None, None
    agy = agy_executable(Path.home())
    return (cwd, agy) if cwd and cwd.is_dir() and agy else (None, None)


def node_session_jump(store, node_id, *, events=False):
    try:
        record, jump = _resolve(store, node_id)
    except RunnerError:
        return dict(can_open_origin=False, has_record=events)
    try:
        _transcript_file(store, record, jump)
        has_file = True
    except RunnerError:
        has_file = False
    can_open = jump['can_open_origin']
    if jump['jump_kind'] == 'claude_terminal_resume':
        can_open = bool(has_file and _claude_context(record)[1])
    elif jump['jump_kind'] == 'antigravity_terminal_resume':
        can_open = bool(has_file and _antigravity_context(record, store)[1])
    elif jump['jump_kind'] == 'dsh_app_session':
        can_open = has_file
    return dict(can_open_origin=can_open, has_record=has_file or events or can_open,
                jump_kind=jump['jump_kind'] if can_open else 'transcript' if has_file else 'none')


def transcript_preview(store, record_id, *, include_events=False):
    events, node = [], None
    if include_events:
        with store.lock:
            node = store._row('SELECT id,title,output_summary FROM v2_nodes WHERE id=?', (record_id,))
            if node:
                events = store._rows(
                    'SELECT at,summary,truth_kind FROM v2_events WHERE node_id=? ORDER BY id DESC LIMIT 40',
                    (node['id'],))
    path = None
    try:
        record, jump = _resolve(store, record_id)
        path = _transcript_file(store, record, jump)
    except RunnerError:
        if not node:
            raise
    truncated = False
    body = b''
    if path:
        try:
            with path.open('rb') as source:
                if path.name.endswith('.jsonl.zstd'):
                    from zstandard import ZstdDecompressor, ZstdError
                    try:
                        with ZstdDecompressor().stream_reader(source, read_across_frames=True) as decoded:
                            body = decoded.read(PREVIEW_BYTES + 1)
                        truncated = len(body) > PREVIEW_BYTES
                        if truncated:
                            body = body[:PREVIEW_BYTES].rpartition(b'\n')[0] or body[:PREVIEW_BYTES]
                    except ZstdError as exc:
                        raise RunnerError('无法解压本机 DSH 执行记录') from exc
                else:
                    source.seek(0, 2)
                    size = source.tell()
                    truncated = size > PREVIEW_BYTES
                    source.seek(max(0, size - PREVIEW_BYTES))
                    body = source.read(PREVIEW_BYTES)
            if truncated and path.suffix == '.jsonl':
                body = body.partition(b'\n')[2] or body
        except (OSError, ImportError) as exc:
            raise RunnerError('无法读取本机执行记录') from exc
    return {'name': path.name if path else node['title'], 'text': body.decode('utf-8', errors='replace'),
            'truncated': truncated, 'can_reveal': bool(path), 'events': events[::-1],
            'summary': node['output_summary'] if node else None}


def material_raw(store, material_id):
    record = store.material_record(material_id)
    if not record:
        raise RunnerError('附件尚未下载或不存在')
    # 专用材料目录与设备凭据、数据库、执行脚本隔离。
    path = _registered_file(record['local_path'], (store.data_dir / 'materials',))
    mime = record['mime_type']
    try:
        return path.read_bytes(), mime if mime in INLINE_IMAGE_TYPES else 'application/octet-stream'
    except OSError as exc:
        raise RunnerError('无法读取本机附件') from exc


def _open(*arguments):
    try:
        subprocess.run(['/usr/bin/open', *arguments], check=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RunnerError('本机无法打开该会话或执行记录') from exc


def dsh_resume_argv(cli, session_id):
    return [cli, 'headless', '--session-id', session_id, '--', '-']


def open_terminal_session(data_dir, cwd, session_id, argv):
    directory = data_dir / 'session-launchers'
    script = directory / f'{session_id}-{uid()}.command'
    command = f'#!/bin/bash\n/bin/rm -f -- "$0"\ncd -- {shlex.quote(str(cwd))} && exec {shlex.join(argv)}\n'
    atomic(script, command.encode(), exclusive=True)
    script.chmod(0o700)
    try:
        _open('-a', 'Terminal', str(script))
    except RunnerError:
        script.unlink(missing_ok=True)
        raise


def open_antigravity_ide(session_id):
    # The bundled Google extension takes the saved cascade ID. Its optional "path"
    # parameter is a webview route, not a filesystem working directory.
    _open('-b', 'com.google.antigravity-ide',
          f'antigravity-ide://google.google-antigravity/open-conversation?cascadeId={session_id}')


def open_codex_thread(session_id):
    _open(f'codex://threads/{session_id}')


def open_session_or_record(v2_store, session_row_id_or_node_id, mode='preview'):
    if mode not in {'preview', 'open', 'origin', 'finder'}:
        raise RunnerError('不支持此会话打开方式')
    record, jump = _resolve(v2_store, session_row_id_or_node_id)
    session_id = record['session_id']
    kind = jump['jump_kind']
    if mode == 'finder':
        path = _transcript_file(v2_store, record, jump)
        _open('-R', str(path))
        return dict(opened=True)
    if mode == 'origin' and not jump['can_open_origin']:
        raise RunnerError('此节点的原会话无法打开，可查看执行记录')
    if kind == 'codex_deeplink' and session_uuid(session_id):
        open_codex_thread(session_id)
        return dict(jump, opened=True)
    if kind == 'antigravity_ide' and session_uuid(session_id):
        open_antigravity_ide(session_id)
        return dict(jump, opened=True)
    if kind in {'claude_terminal_resume', 'antigravity_terminal_resume', 'dsh_app_session'}:
        if kind == 'dsh_app_session':
            from .dsh_runtime import dsh_executable
            from .dsh_sessions import dsh_history
            history = dsh_history(session_id) or {}
            cli_bin = dsh_executable()
            cwd = Path(history['cwd']) if history.get('cwd') else None
            argument_list = dsh_resume_argv(cli_bin, session_id) if cli_bin and history.get('headless_compatible') else None
        else:
            cwd, cli_bin = (_claude_context(record) if kind == 'claude_terminal_resume'
                            else _antigravity_context(record, v2_store))
            argument_list = [cli_bin, '--resume', session_id] if cli_bin and session_uuid(session_id) else None
        if cwd and cwd.is_dir() and argument_list and (kind != 'dsh_app_session' or mode == 'origin'):
            if kind == 'claude_terminal_resume' and (choice := _claude_resume_model(v2_store, record, jump)):
                argument_list += ['--model', choice]
            open_terminal_session(v2_store.data_dir, cwd, session_id, argument_list)
            return dict(jump, opened=True)
        if mode == 'origin':
            if kind == 'dsh_app_session':
                raise RunnerError('请在直接对话中打开 DSH 原会话')
            raise RunnerError('客户端 CLI 或原工作目录不可用，可查看执行记录')
        kind = 'transcript'
        jump = dict(can_open_origin=False, jump_kind=kind, jump_label='查看执行记录',
                    jump_target=jump['transcript_path'], transcript_path=jump['transcript_path'])
    if kind == 'transcript':
        path = _transcript_file(v2_store, record, jump)
        if mode == 'open':
            _open(str(path))
        return dict(jump, opened=mode == 'open',
                    preview_url=f'/api/v2/sessions/{quote(session_row_id_or_node_id, safe="")}/transcript')
    return dict(jump, opened=False)
