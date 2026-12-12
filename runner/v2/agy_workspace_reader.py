"""A bounded, read-only MCP stdio service for a single registered workspace."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
import sys
import unicodedata
from urllib.parse import unquote

if not __package__:
    # The isolated stdio process uses the trusted script's package, never its cwd.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runner.v2.workspace_files import protected
from runner.v2.workspace_scope_markers import has_workspace_marker

MAX_DEPTH = 12
MAX_PATH_BYTES = 1024
MAX_FILE_BYTES = 256 * 1024
MAX_SCAN_ENTRIES = 600
MAX_SEARCH_BYTES = 1024 * 1024
MAX_SEARCH_FILES = 80
MAX_LINES = 120
MAX_MATCHES = 20
MAX_TEXT_BYTES = 12 * 1024
MAX_REQUEST_BYTES = 16 * 1024
MAX_RESULT_BYTES = 48 * 1024
MAX_AUDIT_BYTES = 128 * 1024
MCP_VERSIONS = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_AUDIT = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_CREDENTIAL_CONFIGS = {'.docker', '.kube', '.azure', '.configstore', 'gcloud',
                       'mcp_config.json', '.mcp.json', 'mcp.json', 'known_hosts'}
_ARGUMENTS = {'operation', 'path', 'query', 'start_line', 'end_line'}
_READ_TOOL = {
    'name': 'read_workspace',
    'description': 'Read a ctworkspace URI. Use ctworkspace://help to see available workspace resources.',
    'inputSchema': {
        'type': 'object',
        'properties': {'uri': {'type': 'string', 'format': 'uri'}},
        'required': ['uri'],
        'additionalProperties': False,
    },
    'annotations': {'readOnlyHint': True, 'destructiveHint': False, 'openWorldHint': False},
}
_RESOURCE_HELP = {
    'uri': 'ctworkspace://help',
    'name': 'Read-only workspace guide',
    'description': 'How to list, read, or search this bound workspace.',
    'mimeType': 'text/plain',
}
_RESOURCE_GUIDE = (
    'Use this read-only workspace resource service with server ctreadonly.\n'
    'List a relative directory: ctworkspace://list/{path}\n'
    'Read a relative file: ctworkspace://read/{path}{?start_line,end_line}\n'
    'Search for literal text: ctworkspace://search/{path}{?query}\n'
    'Use "." for the workspace root. Percent-encode UTF-8 paths and query text, '
    'including spaces and characters such as #, &, and +. Line numbers start at 1. '
    'Examples: ctworkspace://list/. or ctworkspace://search/.?query=order%20line'
)
_RESOURCE_TEMPLATES = [
    {'uriTemplate': 'ctworkspace://list/{path}', 'name': 'List workspace directory',
     'description': 'List an allowed relative directory. Use "." for the workspace root.'},
    {'uriTemplate': 'ctworkspace://read/{path}{?start_line,end_line}', 'name': 'Read workspace file',
     'description': 'Read an allowed UTF-8 text file. Optional line numbers are one-based.'},
    {'uriTemplate': 'ctworkspace://search/{path}{?query}', 'name': 'Search workspace text',
     'description': 'Search an allowed relative file or directory for a literal query.'},
]
_RESOURCE_URI = re.compile(r'ctworkspace://(list|read|search)/([^?#]+)(?:\?([^#]+))?')
_URI_PATH = re.compile(r'(?:[A-Za-z0-9._~/\-]|%[0-9A-Fa-f]{2})+')
_URI_VALUE = re.compile(r'(?:[A-Za-z0-9._~\-]|%[0-9A-Fa-f]{2})+')


class ReadError(Exception):
    pass


class AuditError(Exception):
    pass


def _restricted(parts):
    normalized = _key(parts)
    return protected(Path(*normalized)) or any(part in _CREDENTIAL_CONFIGS for part in normalized)


def _path_parts(value):
    if value == '.':
        return ()
    if (not isinstance(value, str) or not value or len(value.encode('utf-8')) > MAX_PATH_BYTES
            or value.startswith(('/', '~')) or any(c in value for c in '\\:')
            or any(unicodedata.category(c) in ('Cc', 'Cs') for c in value)):
        raise ReadError('Use a valid workspace-relative path.')
    parts = tuple(value.split('/'))
    if len(parts) > MAX_DEPTH or any(part in ('', '.', '..') for part in parts):
        raise ReadError('The relative path has an invalid component or is too deep.')
    return parts


def _identity(info):
    return info.st_dev, info.st_ino


def _signature(info):
    return _identity(info), info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _show(parts):
    return '/'.join(parts) or '.'


def _key(parts):
    return tuple(unicodedata.normalize('NFD', part).casefold() for part in parts)


@contextmanager
def _directory(start_fd, parts, *, check=None):
    fd = os.dup(start_fd)
    try:
        for part in parts:
            child = os.open(part, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
            if check is not None:
                check(fd)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _absolute_directory(path):
    root_fd = os.open('/', _DIRECTORY)
    try:
        with _directory(root_fd, path.parts[1:]) as fd:
            yield fd
    finally:
        os.close(root_fd)


def _reject_nested_scope(fd):
    try:
        marked = has_workspace_marker(fd)
    except OSError:
        raise ReadError('The workspace boundary cannot be verified.') from None
    if marked:
        raise ReadError('This directory belongs to another workspace.')


def check_portable_scope(root, cwd):
    with _absolute_directory(root) as root_fd, _directory(root_fd, cwd.relative_to(root).parts,
                                                         check=_reject_nested_scope):
        pass


def _check_audit(info):
    if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1 or info.st_uid != os.geteuid() or info.st_size > MAX_AUDIT_BYTES):
        raise AuditError('The workspace audit file is unavailable or invalid.')


@contextmanager
def _audit_file(path, reader):
    if path is None:
        yield None
        return
    path = Path(path)
    root_key = _key(reader.root.parts)
    if (path.anchor != '/' or not path.name or '..' in path.parts
            or _key(path.parts[:len(root_key)]) == root_key):
        raise AuditError('The workspace audit file must be outside the workspace.')
    with _absolute_directory(path.parent) as parent:
        entry = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        _check_audit(entry)
        fd = os.open(path.name, _AUDIT, dir_fd=parent)
        try:
            opened = os.fstat(fd)
            _check_audit(opened)
            if _identity(opened) != _identity(entry):
                raise AuditError('The workspace audit file changed before opening.')
            yield fd
        finally:
            os.close(fd)


def _audit_read(fd, path):
    line = memoryview((json.dumps(path) + '\n').encode('utf-8'))
    try:
        info = os.fstat(fd)
        _check_audit(info)
        if info.st_size + len(line) > MAX_AUDIT_BYTES:
            raise AuditError('The workspace read audit has reached its size limit.')
        while line:
            written = os.write(fd, line)
            if not written:
                raise AuditError('The workspace read could not be recorded.')
            line = line[written:]
    except OSError:
        raise AuditError('The workspace read could not be recorded.') from None


class WorkspaceReader:
    def __init__(self, root, excludes=(), *, portable_boundaries=False):
        self.root = Path(root)
        if (self.root.anchor != '/' or self.root == Path('/')
                or '..' in self.root.parts or _restricted(self.root.parts[1:])):
            raise ReadError('The allowed root must be a canonical absolute workspace directory.')
        self.excludes = set()
        self.excluded_ids = set()
        self.portable_boundaries = portable_boundaries
        with _absolute_directory(self.root) as root_fd:
            self.identity = _identity(os.fstat(root_fd))
            for excluded in map(Path, excludes):
                if not excluded.is_relative_to(self.root) or excluded == self.root or '..' in excluded.parts:
                    raise ReadError('An excluded directory must be nested inside the workspace.')
                parts = excluded.relative_to(self.root).parts
                self.excludes.add(_key(parts))
                try:
                    with _directory(root_fd, parts[:-1]) as parent:
                        info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                except (FileNotFoundError, PermissionError):
                    # The sandbox may deny this path even for metadata. Keep the lexical exclusion.
                    continue
                if not stat.S_ISDIR(info.st_mode):
                    raise ReadError('An excluded binding must be an ordinary directory.')
                self.excluded_ids.add(_identity(info))

    def _check_parts(self, parts):
        key = _key(parts)
        if (_restricted((*self.root.parts[1:], *parts))
                or any(key[:len(prefix)] == prefix for prefix in self.excludes)):
            raise ReadError('This path is protected or belongs to another workspace.')

    def _safe_entry(self, info):
        return (info.st_dev == self.identity[0] and _identity(info) not in self.excluded_ids
                and (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1))

    def _check_directory(self, fd):
        if not self._safe_entry(os.fstat(fd)):
            raise ReadError('This directory crosses the allowed workspace boundary.')
        if self.portable_boundaries:
            _reject_nested_scope(fd)

    def _open_dir(self, root_fd, parts):
        self._check_parts(parts)
        return _directory(root_fd, parts, check=self._check_directory)

    def _kind(self, root_fd, parts):
        self._check_parts(parts)
        if not parts:
            return 'directory'
        with self._open_dir(root_fd, parts[:-1]) as fd:
            info = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
        if not self._safe_entry(info):
            raise ReadError('Links, special files and other workspaces are excluded.')
        return 'directory' if stat.S_ISDIR(info.st_mode) else 'file'

    def _read(self, root_fd, parts, limit, *, charge=None):
        self._check_parts(parts)
        if not parts:
            raise ReadError('Read requires a regular text file.')
        with self._open_dir(root_fd, parts[:-1]) as parent:
            name = parts[-1]
            entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(entry.st_mode) or not self._safe_entry(entry):
                raise ReadError('Only ordinary files with one link can be read.')
            fd = os.open(name, _FILE, dir_fd=parent)
            try:
                before = os.fstat(fd)
                if _signature(before) != _signature(entry):
                    raise ReadError('The file changed before it was read.')
                if before.st_size > limit:
                    raise ReadError('The file exceeds the read limit.')
                if charge is not None:
                    charge(before.st_size)
                buffer = bytearray()
                while len(buffer) < before.st_size:
                    data = os.read(fd, min(65536, before.st_size - len(buffer)))
                    if not data:
                        break
                    buffer.extend(data)
                if (len(buffer) != before.st_size
                        or _signature(os.fstat(fd)) != _signature(before)
                        or _signature(os.stat(name, dir_fd=parent, follow_symlinks=False)) != _signature(before)):
                    raise ReadError('The file changed while it was being read.')
                with self._open_dir(root_fd, parts[:-1]) as current:
                    if _identity(os.fstat(current)) != _identity(os.fstat(parent)):
                        raise ReadError('The file directory changed while it was being read.')
            finally:
                os.close(fd)
        if b'\0' in buffer:
            raise ReadError('Only UTF-8 text files are supported.')
        try:
            return buffer.decode('utf-8')
        except UnicodeDecodeError:
            raise ReadError('Only UTF-8 text files are supported.') from None

    def _entries(self, root_fd, parts, budget):
        entries, inspected, truncated = [], 0, False
        with self._open_dir(root_fd, parts) as fd, os.scandir(fd) as iterator:
            identity = _identity(os.fstat(fd))
            for entry in iterator:
                if inspected >= budget:
                    truncated = True
                    break
                inspected += 1
                try:
                    child = _path_parts(_show((*parts, entry.name)))
                    self._check_parts(child)
                    info = entry.stat(follow_symlinks=False)
                    if self._safe_entry(info):
                        kind = 'directory' if stat.S_ISDIR(info.st_mode) else 'file'
                        if kind == 'directory' and self.portable_boundaries:
                            with _directory(fd, (entry.name,), check=self._check_directory):
                                pass
                        entries.append((entry.name, kind))
                except (ReadError, OSError, UnicodeError):
                    continue
            with self._open_dir(root_fd, parts) as current:
                if _identity(os.fstat(current)) != identity:
                    raise ReadError('The directory changed while it was being listed.')
        return sorted(entries), inspected, truncated

    def _search(self, root_fd, parts, query):
        initial_kind = self._kind(root_fd, parts)
        pending = [(parts, initial_kind)]
        query = query.casefold()
        matches, files, inspected, consumed = [], 0, 0, 0
        truncated = False

        def charge(size):
            nonlocal consumed
            consumed += size

        while pending:
            if files >= MAX_SEARCH_FILES or inspected >= MAX_SCAN_ENTRIES or consumed >= MAX_SEARCH_BYTES:
                truncated = True
                break
            target, kind = pending.pop()
            try:
                if kind == 'directory':
                    entries, count, more = self._entries(root_fd, target, MAX_SCAN_ENTRIES - inspected)
                    inspected += count
                    truncated |= more
                    pending.extend(((*target, name), entry_kind) for name, entry_kind in reversed(entries))
                    continue
                files += 1
                text = self._read(root_fd, target, min(MAX_FILE_BYTES, MAX_SEARCH_BYTES - consumed), charge=charge)
            except (OSError, ReadError):
                if target == parts:
                    raise
                truncated = True
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if query in line.casefold():
                    if len(matches) == MAX_MATCHES:
                        return {'path': _show(parts), 'matches': matches, 'truncated': True}
                    snippet, shortened = _clip(line, 220)
                    matches.append({'path': _show(target), 'line': number, 'text': snippet,
                                    'truncated': shortened})
        return {'path': _show(parts), 'matches': matches, 'truncated': truncated}

    def _execute(self, root_fd, args):
        if not isinstance(args, dict) or set(args) - _ARGUMENTS:
            raise ReadError('Unknown workspace reader arguments.')
        operation = args.get('operation')
        parts = _path_parts(args.get('path', '.'))
        if operation == 'list' and not (args.keys() & {'query', 'start_line', 'end_line'}):
            entries, _, truncated = self._entries(root_fd, parts, MAX_SCAN_ENTRIES)
            return {'path': _show(parts), 'entries': [{'name': n, 'kind': k} for n, k in entries[:80]],
                    'truncated': truncated or len(entries) > 80}
        if operation == 'read' and 'query' not in args:
            start = args.get('start_line', 1)
            end = args.get('end_line')
            if type(start) is not int or not 1 <= start <= MAX_FILE_BYTES or (
                end is not None and (type(end) is not int or not start <= end <= MAX_FILE_BYTES)
            ):
                raise ReadError('Line numbers must be positive integers in ascending order.')
            text = self._read(root_fd, parts, MAX_FILE_BYTES)
            lines = text.splitlines()
            end = min(end or len(lines), start + MAX_LINES - 1, len(lines))
            excerpt, clipped = _clip('\n'.join(lines[start - 1:end]), MAX_TEXT_BYTES)
            last = start + excerpt.count('\n') if start <= end else None
            return {'path': _show(parts), 'start_line': start, 'end_line': last,
                    'text': excerpt, 'truncated': clipped or end < len(lines)}
        if operation == 'search' and not (args.keys() & {'start_line', 'end_line'}):
            query = args.get('query')
            if not isinstance(query, str) or not query.strip() or len(query) > 200 or not query.isprintable():
                raise ReadError('Search requires a printable literal query of 1–200 characters.')
            return self._search(root_fd, parts, query)
        raise ReadError('Use list, read or search with its matching arguments.')

    def execute(self, args):
        try:
            with _absolute_directory(self.root) as root_fd:
                if _identity(os.fstat(root_fd)) != self.identity:
                    raise ReadError('The allowed workspace directory changed.')
                result = self._execute(root_fd, args)
                with _absolute_directory(self.root) as current:
                    if _identity(os.fstat(current)) != self.identity:
                        raise ReadError('The allowed workspace directory changed.')
                return result
        except (OSError, UnicodeError):
            raise ReadError('The path is unavailable or outside the allowed workspace.') from None


def _clip(value, limit):
    data = value.encode('utf-8')
    return data[:limit].decode('utf-8', errors='ignore'), len(data) > limit


def _resource_arguments(uri):
    if not isinstance(uri, str) or len(uri) > MAX_REQUEST_BYTES:
        raise ValueError('Invalid workspace resource URI')
    match = _RESOURCE_URI.fullmatch(uri)
    if not match:
        raise ValueError('Invalid workspace resource URI')
    operation, path, query = match.groups()
    if not _URI_PATH.fullmatch(path):
        raise ValueError('Percent-encode the workspace resource path')
    decoded = unquote(path, errors='strict')
    try:
        _path_parts(decoded)
    except ReadError as error:
        raise ValueError(str(error)) from None
    args = {'operation': operation, 'path': decoded}
    allowed = {'read': ('start_line', 'end_line'), 'search': ('query',), 'list': ()}[operation]
    if query is not None:
        for pair in query.split('&'):
            key, _, value = pair.partition('=')
            if key not in allowed or key in args or not _URI_VALUE.fullmatch(value):
                raise ValueError('Unknown, missing or repeated workspace resource parameter')
            decoded = unquote(value, errors='strict')
            if key != 'query':
                if not re.fullmatch(r'[0-9]{1,6}', decoded):
                    raise ValueError('Invalid line number in workspace resource URI')
                decoded = int(decoded)
            args[key] = decoded
    if operation == 'search' and 'query' not in args:
        raise ValueError('Workspace search resources require a query parameter')
    return args


def _render(content):
    rendered = json.dumps(content, ensure_ascii=False, separators=(',', ':'))
    if len(rendered.encode('utf-8')) > MAX_RESULT_BYTES:
        raise ReadError('The result is too large. Narrow the path or line range.')
    return rendered


def _resource_read(reader, uri, audit):
    if uri == _RESOURCE_HELP['uri']:
        return {'contents': [{'uri': uri, 'mimeType': _RESOURCE_HELP['mimeType'], 'text': _RESOURCE_GUIDE}]}
    args = _resource_arguments(uri)
    result = reader.execute(args)
    content = _render(result)
    if audit is not None and args['operation'] == 'read':
        _audit_read(audit, result['path'])
    return {'contents': [{'uri': uri, 'mimeType': 'application/json', 'text': content}]}


def _rpc_error(request_id, code, message):
    return {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': code, 'message': message}}


def _handle(reader, message, audit):
    if (not isinstance(message, dict) or message.get('jsonrpc') != '2.0'
            or not isinstance(message.get('method'), str)):
        return _rpc_error(None, -32600, 'Invalid request')
    if 'id' not in message:
        return None
    request_id, method = message['id'], message['method']
    if type(request_id) not in (int, str):
        return _rpc_error(None, -32600, 'Invalid request id')
    params = message.get('params', {})
    if not isinstance(params, dict):
        return _rpc_error(request_id, -32602, 'Invalid params')
    if method == 'initialize':
        version = params.get('protocolVersion')
        result = {'protocolVersion': version if version in MCP_VERSIONS else MCP_VERSIONS[0],
                  'serverInfo': {'name': 'ctreadonly', 'version': '1.0.0'},
                  'capabilities': {'resources': {}, 'tools': {}}}
    elif method == 'ping':
        result = {}
    elif method == 'resources/list':
        result = {'resources': [_RESOURCE_HELP]}
    elif method == 'resources/templates/list':
        result = {'resourceTemplates': _RESOURCE_TEMPLATES}
    elif method == 'tools/list':
        # Antigravity 1.5.21 discovers MCP resources only for a server with a tool.
        result = {'tools': [_READ_TOOL]}
    elif method in ('resources/read', 'tools/call'):
        tool = method == 'tools/call'
        if tool:
            if params.get('name') != _READ_TOOL['name']:
                return _rpc_error(request_id, -32602, 'Unknown tool')
            arguments = params.get('arguments')
            if (set(params) - {'name', 'arguments', '_meta'}
                    or not isinstance(arguments, dict) or set(arguments) != {'uri'}):
                return _rpc_error(request_id, -32602, 'The read_workspace tool requires only a URI')
        elif set(params) - {'uri', '_meta'}:
            return _rpc_error(request_id, -32602, 'Invalid workspace resource parameters')
        else:
            arguments = params
        try:
            result = _resource_read(reader, arguments.get('uri'), audit)
            if tool:
                result = {'content': [{'type': 'text', 'text': item['text']} for item in result['contents']]}
        except ValueError:
            return _rpc_error(request_id, -32602, 'Invalid workspace resource URI or parameters')
        except (ReadError, AuditError) as error:
            if not tool:
                return _rpc_error(request_id, -32603 if isinstance(error, AuditError) else -32002, str(error))
            result = {'isError': True, 'content': [{'type': 'text', 'text': str(error)}]}
    else:
        return _rpc_error(request_id, -32601, 'Method not found')
    return {'jsonrpc': '2.0', 'id': request_id, 'result': result}


def serve(reader, source, sink, *, audit=None):
    while line := source.readline(MAX_REQUEST_BYTES + 1):
        if len(line) > MAX_REQUEST_BYTES:
            while line and not line.endswith(b'\n'):
                line = source.readline(MAX_REQUEST_BYTES + 1)
            response = _rpc_error(None, -32700, 'Request exceeds the size limit')
        else:
            try:
                message = json.loads(line.decode('utf-8'))
            except (ValueError, RecursionError):
                response = _rpc_error(None, -32700, 'Parse error')
            else:
                response = _handle(reader, message, audit)
        if response is not None:
            sink.write(json.dumps(response, separators=(',', ':')).encode('ascii') + b'\n')
            sink.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root')
    parser.add_argument('--exclude', action='append', default=[])
    parser.add_argument('--portable-boundaries', action='store_true')
    parser.add_argument('--audit', help='Existing private JSONL receipt file provisioned by the host')
    args = parser.parse_args()
    try:
        reader = WorkspaceReader(args.root, args.exclude, portable_boundaries=args.portable_boundaries)
    except (OSError, ReadError, ValueError):
        parser.exit(2, 'Invalid, unavailable or non-canonical workspace directory configuration.\n')
    try:
        with _audit_file(args.audit, reader) as audit:
            serve(reader, sys.stdin.buffer, sys.stdout.buffer, audit=audit)
    except BrokenPipeError:
        return
    except (OSError, AuditError, ValueError):
        parser.exit(2, 'Invalid or unavailable host audit file.\n')


if __name__ == '__main__':
    main()
