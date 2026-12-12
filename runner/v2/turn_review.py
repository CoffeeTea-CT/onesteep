"""只用当前原生轮次明确报出的补丁构建可审阅的变更。"""
import ast
from difflib import unified_diff
import json
import os
from pathlib import Path
import re
import stat

from .workspace_files import protected


_PATCH_LIMIT = 128_000
_TEXT_LIMIT = 64_000
_LINE_LIMIT = 1800
_FILE_LIMIT = 25
_HUNK = re.compile(r'^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@')


def _scope_path(direct, job, raw):
    if not isinstance(raw, str) or not raw or len(raw) > 4096 or '\0' in raw:
        return None
    path = Path(raw)
    if '..' in path.parts:
        return None
    if not path.is_absolute():
        path = Path(job['cwd']) / path
    try:
        actual = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if actual != path or protected(actual):
        return None
    bound = direct.registry.for_path(actual)
    if not bound or bound['id'] != job['workspace'] or not actual.is_relative_to(Path(job['workspace_root'])):
        return None
    return actual.relative_to(job['workspace_root']).as_posix()


def _header_path(header, side):
    raw = header[4:].split('\t', 1)[0].rstrip('\r')
    if raw == '/dev/null':
        return raw
    if raw.startswith('"'):
        try:
            raw = ast.literal_eval('b' + raw).decode('utf-8')
        except (SyntaxError, ValueError, UnicodeError, AttributeError):
            return None
    return raw[len(side):] if raw.startswith(side) else raw


def codex_changes(direct, job, diff):
    if not isinstance(diff, str) or not diff or len(diff) > _PATCH_LIMIT or '\0' in diff:
        return []
    groups = re.split(r'(?m)(?=^diff --git )', diff)
    changes = []
    for group in groups:
        if len(changes) == _FILE_LIMIT:
            break
        lines = group.rstrip('\n').split('\n')
        if not lines or not lines[0].startswith('diff --git '):
            continue
        start = next((i for i, line in enumerate(lines) if _HUNK.match(line)), None)
        if start is None or not 0 < len(lines) - start <= _LINE_LIMIT:
            continue
        old = next((_header_path(line, 'a/') for line in lines[:start] if line.startswith('--- ')), None)
        new = next((_header_path(line, 'b/') for line in lines[:start] if line.startswith('+++ ')), None)
        if not old or not new or old == new == '/dev/null':
            continue
        old_path = _scope_path(direct, job, old) if old != '/dev/null' else None
        new_path = _scope_path(direct, job, new) if new != '/dev/null' else None
        if (old != '/dev/null' and not old_path) or (new != '/dev/null' and not new_path):
            continue
        patch = '\n'.join(lines[start:])
        changes.append(dict(path=new_path or old_path, old_path=old_path, new_path=new_path,
                            patch=patch, evidence='codex-turn'))
    return changes


class CodexTurnDiff:
    """Retain the latest protocol snapshot only for the turn the process finished."""

    def __init__(self):
        self.updates = {}

    def observe(self, thread_id, params):
        turn = params.get('turnId')
        if not isinstance(thread_id, str) or params.get('threadId') != thread_id or not isinstance(turn, str):
            return
        if turn not in self.updates and len(self.updates) >= 8:
            self.updates.pop(next(iter(self.updates)))
        value = params.get('diff')
        self.updates[turn] = value if isinstance(value, str) and len(value) <= _PATCH_LIMIT else ''

    def changes(self, direct, job, result):
        if result.get('status') != 'completed' or result.get('thread_id') != job.get('thread_id'):
            return []
        return codex_changes(direct, job, self.updates.get(result.get('turn_id')))


def _text_patch(old, new):
    if (old == new or max(len(old), len(new)) > _TEXT_LIMIT or '\0' in old or '\0' in new
            or max(old.count('\n'), new.count('\n')) > _LINE_LIMIT):
        return None
    split = lambda text: re.findall(r'[^\n]*\n|[^\n]+\Z', text)
    lines = list(unified_diff(split(old), split(new), lineterm='\n'))
    # Preserve an actual missing terminal newline in the review, even if this was the only edit.
    patch = ''.join(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n' for line in lines[2:])
    return patch.rstrip('\n') if len(patch) <= _PATCH_LIMIT else None


def agy_changes(direct, job, steps):
    changes, budget = [], _PATCH_LIMIT
    for step in steps.values():
        if step.get('status') not in ('completed', 'succeeded') or not isinstance(step.get('toolCallId'), str):
            continue
        for diff in step.get('content') or []:
            if not isinstance(diff, dict) or diff.get('type') != 'diff' or 'oldText' not in diff:
                continue
            old, new = diff['oldText'], diff.get('newText')
            if (old is not None and not isinstance(old, str)) or not isinstance(new, str):
                continue
            file_path = diff.get('path')
            if not isinstance(file_path, str) or not Path(file_path).is_absolute():
                continue
            path = _scope_path(direct, job, file_path)
            patch = _text_patch(old or '', new) if path else None
            if not patch or len(patch) > budget:
                continue
            changes.append(dict(path=path, old_path=path if old is not None else None, new_path=path,
                                patch=patch, evidence='agy-tool', item_id=step.get('toolCallId')))
            budget -= len(patch)
            if len(changes) == _FILE_LIMIT:
                return changes
    return changes


_UNKNOWN_TEXT = object()


def _snapshot(path):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return _UNKNOWN_TEXT
            data = stream.read(_TEXT_LIMIT + 1)
            if len(data) <= _TEXT_LIMIT:
                return data.decode('utf-8')
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError):
        pass
    return _UNKNOWN_TEXT


def _claude_after(name, args, native, old):
    if name == 'Write':
        return native.get('content', args.get('content'))
    if name == 'Edit' and isinstance(native.get('oldString'), str) and isinstance(native.get('newString'), str):
        edits = [dict(old_string=native['oldString'], new_string=native['newString'],
                      replace_all=native.get('replaceAll', args.get('replace_all')))]
    else:
        edits = [args] if name == 'Edit' else args.get('edits')
    if not isinstance(edits, list) or not isinstance(old, (str, type(None))):
        return None
    new = old or ''
    for edit in edits:
        if not isinstance(edit, dict):
            return None
        before, after = edit.get('old_string'), edit.get('new_string')
        if not isinstance(before, str) or not isinstance(after, str):
            return None
        if not before:
            if new:
                return None
            new = after
        else:
            count = new.count(before)
            replace_all = edit.get('replace_all') is True
            if not count or (count != 1 and not replace_all):
                return None
            if len(new) + (len(after) - len(before)) * count > _TEXT_LIMIT:
                return None
            new = new.replace(before, after, -1 if replace_all else 1)
    return new


class ClaudeTurnDiff:
    """Pair Claude tool results with the calls observed on this prompt's stream."""

    def __init__(self, direct, job):
        self.direct, self.job = direct, job
        self.pending = {}
        self.partial = {}
        self.finished = set()
        self.changes = []
        self.budget = _PATCH_LIMIT

    def stream(self, event):
        index, kind = event.get('index'), event.get('type')
        if kind == 'message_start':
            self.partial.clear()
        if type(index) is not int:
            return
        if kind == 'content_block_start':
            block = event.get('content_block') or {}
            if block.get('type') == 'tool_use' and block.get('name') in ('Edit', 'MultiEdit', 'Write'):
                self.partial[index] = dict(block), []
        elif index in self.partial and kind == 'content_block_delta':
            delta = event.get('delta') or {}
            _, chunks = self.partial[index]
            if delta.get('type') == 'input_json_delta' and isinstance(delta.get('partial_json'), str):
                chunks.append(delta['partial_json'])
        elif kind == 'content_block_stop' and (part := self.partial.pop(index, None)):
            block, chunks = part
            if chunks:
                try:
                    block['input'] = json.loads(''.join(chunks))
                except (ValueError, RecursionError):
                    return
            self.call(block)

    def call(self, block):
        if not isinstance(block, dict) or block.get('type') != 'tool_use':
            return
        key, name, args = block.get('id'), block.get('name'), block.get('input')
        if (not isinstance(key, str) or key in self.pending or key in self.finished
                or len(self.pending) >= _FILE_LIMIT or len(self.changes) >= _FILE_LIMIT
                or name not in ('Edit', 'MultiEdit', 'Write') or not isinstance(args, dict)):
            return
        path = _scope_path(self.direct, self.job, args.get('file_path'))
        if path:
            absolute = Path(self.job['workspace_root']) / path
            overlaps = any(pending[2] == path for pending in self.pending.values())
            self.pending[key] = name, args, path, _UNKNOWN_TEXT if overlaps else _snapshot(absolute)

    def results(self, blocks, native):
        if not isinstance(blocks, list):
            return
        results = [block for block in blocks if isinstance(block, dict) and block.get('type') == 'tool_result']
        for block in results:
            key = block.get('tool_use_id')
            call = self.pending.pop(key, None) if isinstance(key, str) else None
            if call is None:
                continue
            self.finished.add(key)
            if block.get('is_error') or len(self.changes) >= _FILE_LIMIT:
                continue
            output = native if len(results) == 1 and isinstance(native, dict) else {}
            self._complete(key, call, output)

    def _complete(self, key, call, output):
        name, args, path, snapshot = call
        absolute = Path(self.job['workspace_root']) / path
        if _scope_path(self.direct, self.job, str(absolute)) != path:
            return
        if 'filePath' in output and _scope_path(self.direct, self.job, output['filePath']) != path:
            return
        has_native_before = 'originalFile' in output
        old = output.get('originalFile', snapshot)
        if old is not None and (not isinstance(old, str) or len(old) > _TEXT_LIMIT):
            return
        if name == 'Write' and output.get('type') == 'update' and old is None:
            return
        if output.get('userModified'):
            actual = ('oldString', 'newString') if name == 'Edit' else ('content',) if name == 'Write' else ()
            if not actual or not all(isinstance(output.get(field), str) for field in actual):
                return
        new = _claude_after(name, args, output, old)
        if not isinstance(new, str) or (not has_native_before and _snapshot(absolute) != new):
            return
        patch = _text_patch(old or '', new)
        if patch and len(patch) <= self.budget:
            self.changes.append(dict(path=path, old_path=path if old is not None else None, new_path=path,
                                     patch=patch, evidence='claude-tool', item_id=key))
            self.budget -= len(patch)
