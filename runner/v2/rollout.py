"""Read Codex runtime observations from the matching local rollout."""
from datetime import datetime
import json
from pathlib import Path
import shlex
from urllib.parse import unquote, urlparse

from .schema import _codex_thread, codex_directory, session_uuid


def rollout_path(session_id):
    if not session_uuid(session_id):
        return None
    found, path = _codex_thread(Path.home(), session_id)
    return path if found else None


def _records(path):
    with Path(path).open(encoding='utf-8') as stream:
        for line in stream:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and isinstance(record.get('payload'), dict):
                yield record


def _timestamp(value):
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        except (ValueError, OverflowError):
            pass
    return 0


def _command_reads(command, cwd):
    base = Path(unquote(urlparse(cwd).path)) if cwd and cwd.startswith('file://') else Path(cwd or '.')
    for part in command.get('parsed_cmd') or ():
        if isinstance(part, dict) and part.get('type') == 'read' and part.get('path'):
            yield str((base / part['path']).resolve())
    shell = command.get('command')
    shell = shell[-1] if isinstance(shell, list) and shell else shell
    if not isinstance(shell, str):
        return
    # 新版 Codex 将复合 shell 语句标为 unknown。这里只识别明确的文件读取命令及现存目标。
    readers = {'cat', 'head', 'tail', 'less', 'more', 'sed', 'rg', 'grep', 'nl', 'wc'}
    reading = False
    try:
        tokens = shlex.shlex(shell, posix=True, punctuation_chars=True)
        tokens.whitespace_split = True
        for token in tokens:
            if token in {'do', 'then', 'else'} or (token and all(char in '();|&<>' for char in token)):
                reading = False
            elif Path(token).name in readers:
                reading = True
            elif reading and not token.startswith(('-', '$')):
                path = (base / token).resolve()
                if path.is_file():
                    yield str(path)
    except (OSError, RuntimeError, ValueError):
        return


def runtime_observations(path, started, ended):
    confirmed = {}
    read_files = {}
    cwd = None
    usage = {}
    for record in _records(path):
        if not started <= _timestamp(record.get('timestamp')) <= ended:
            continue
        payload = record['payload']
        kind = payload.get('type')
        if record['type'] == 'turn_context':
            settings = payload
            cwd = payload.get('cwd') or cwd
        elif kind == 'thread_settings_applied':
            settings = payload.get('thread_settings') or payload.get('settings') or payload
            cwd = settings.get('cwd') or cwd
        else:
            settings = {}
        for field, value in (
            ('model_confirmed', settings.get('model')),
            ('effort_confirmed', settings.get('reasoning_effort') or settings.get('effort')),
            ('service_tier_confirmed', settings.get('service_tier')),
        ):
            if isinstance(value, str) and value:
                confirmed[field] = value
        command = (payload if kind == 'exec_command_end' else
                   payload.get('item') if kind == 'item_completed' else None)
        if (command and command.get('exit_code') == 0
                and (command is payload or command.get('type') == 'CommandExecution')):
            read_files.update(dict.fromkeys(_command_reads(command, command.get('cwd') or cwd)))
        if record['type'] == 'token_usage_record':
            for metric, amount in (payload.get('usage') or {}).items():
                if type(amount) is int:
                    usage[metric] = usage.get(metric, 0) + amount
    return dict(confirmed, read_files=list(read_files), **({'usage': usage} if usage else {}))


def infer_rollout(cwd, started_at, ended, exclude=()):
    started = _timestamp(started_at)
    target = Path(cwd).resolve()
    candidates = []
    days = {datetime.fromtimestamp(at).strftime('%Y/%m/%d') for at in (started, ended)}
    # New sessions are written into the local-date directory. Read metadata only.
    for day in days:
        for path in (codex_directory() / 'sessions' / day).glob('rollout-*.jsonl'):
            with path.open(encoding='utf-8') as stream:
                line = stream.readline()
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if record.get('type') != 'session_meta' or not started <= _timestamp(record.get('timestamp')) <= ended:
                continue
            metadata = record.get('payload') or {}
            session_id = metadata.get('id')
            if (session_uuid(session_id) and session_id not in exclude and metadata.get('cwd')
                    and Path(metadata['cwd']).resolve() == target):
                candidates.append((session_id, str(path)))
    return candidates[0] if len(candidates) == 1 else (None, None)
