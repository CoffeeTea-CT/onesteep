"""Read Antigravity sidebar metadata from its local SQLite summaries."""
from contextlib import ExitStack, closing, contextmanager
import ctypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
from tempfile import TemporaryDirectory
from threading import Lock
from urllib.parse import unquote, urlsplit

from .schema import session_uuid


_PROFILES = ('antigravity', 'antigravity-cli', 'antigravity-ide')
_DB = 'conversation_summaries.db'
_WAL = _DB + '-wal'
_JOURNAL = _DB + '-journal'
_TABLE = 'conversation_summaries'
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
_MAC_ALIASES = (('/tmp', '/private/tmp'), ('/var', '/private/var'))
_WAL_MAGIC = (b'\x37\x7f\x06\x82', b'\x37\x7f\x06\x83')
_PERCENT = re.compile(r'%(?![a-fA-F0-9]{2})')
_CONTROL = re.compile(r'[\x00-\x1f\x7f]')


def _clone_function():
    if sys.platform != 'darwin':
        return None
    clone = getattr(ctypes.CDLL(None), 'fclonefileat', None)
    if clone:
        clone.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
        clone.restype = ctypes.c_int
    return clone


_CLONE = _clone_function()


class _Changed(OSError):
    pass


@contextmanager
def _directory(path):
    fd = os.open(path.anchor, _DIRECTORY)
    try:
        for component in path.parts[1:]:
            child = os.open(component, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _identity(info):
    return info.st_dev, info.st_ino


def _signature(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError('Antigravity summary files must be ordinary files')
    return _identity(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _file_signature(directory, name):
    try:
        return _signature(os.stat(name, dir_fd=directory, follow_symlinks=False))
    except FileNotFoundError:
        return None


def _fingerprint(directory):
    db = _file_signature(directory, _DB)
    if db is None:
        return None
    journal = _file_signature(directory, _JOURNAL)
    if journal and journal[1]:
        raise _Changed('Antigravity summary database has a live rollback journal')
    return _identity(os.fstat(directory)), db, _file_signature(directory, _WAL), journal


def _open_source(stack, directory, name, expected):
    fd = os.open(name, _READ, dir_fd=directory)
    stack.callback(os.close, fd)
    if _signature(os.fstat(fd)) != expected:
        raise _Changed('Antigravity summary file changed before opening')
    return fd


def _snapshot_file(fd, dest, name):
    # clone from the checked descriptor so a rename or symlink can't change the source.
    if _CLONE and _CLONE(fd, dest, os.fsencode(name), 0x0002) == 0:  # CLONE_NOOWNERCOPY
        return
    target = os.open(name, _FILE, 0o600, dir_fd=dest)
    with os.fdopen(target, 'wb') as output, os.fdopen(os.dup(fd), 'rb') as source:
        shutil.copyfileobj(source, output, length=1024 * 1024)


def _updated(value):
    if not isinstance(value, str) or len(value) > 80:
        return 0
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0, int(parsed.timestamp() * 1000))
    except (OSError, OverflowError, ValueError):
        return 0


def _workspace_paths(value):
    if not isinstance(value, str):
        return ()
    try:
        uris = json.loads(value)
    except (ValueError, RecursionError):
        return ()
    if not isinstance(uris, list):
        return ()
    paths = []
    for uri in uris:
        if (not isinstance(uri, str) or not uri.startswith('file://')
                or _PERCENT.search(uri) or _CONTROL.search(uri)):
            continue
        try:
            parts = urlsplit(uri)
            text = unquote(parts.path, errors='strict')
            path = Path(text)
            if (parts.netloc in ('', 'localhost') and not (parts.query or parts.fragment)
                    and path.anchor == '/' and '..' not in path.parts and path != Path('/')
                    and not _CONTROL.search(text)):
                paths.append(path)
        except (UnicodeError, ValueError):
            continue
    return tuple(dict.fromkeys(paths))


def _verified_workspace(path):
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_dir():
            return None
        if resolved == path:
            return str(resolved)
        if sys.platform == 'darwin':
            for alias, target in ((Path(alias), Path(target)) for alias, target in _MAC_ALIASES):
                if (path.is_relative_to(alias) and alias.resolve(strict=True) == target
                        and resolved == target / path.relative_to(alias)):
                    return str(resolved)
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def _query(uri):
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA trusted_schema=OFF')
        table = db.execute(f"PRAGMA table_list('{_TABLE}')").fetchone()
        if not table or table[2] != 'table':
            return ()
        columns = {row[1] for row in db.execute(f"PRAGMA table_info('{_TABLE}')")}
        if not {'conversation_id', 'title', 'workspace_uris', 'last_modified_time'} <= columns:
            return ()
        visible = (" WHERE archived IS NULL OR lower(CAST(archived AS TEXT)) NOT IN ('1', 'true')"
                   if 'archived' in columns else '')
        rows = db.execute(f'''SELECT conversation_id,
                                      CASE WHEN length(title) <= 8192 THEN title END,
                                      CASE WHEN length(workspace_uris) <= 65536 THEN workspace_uris END,
                                      last_modified_time
                               FROM {_TABLE}{visible}''')
        return tuple((sid, path, title if isinstance(title, str) else '', _updated(updated))
                     for sid, title, uris, updated in rows if session_uuid(sid)
                     for path in _workspace_paths(uris))


class AgySessionIndex:
    def __init__(self, home, scratch):
        self.home = Path(home).expanduser().resolve()
        self.scratch = Path(scratch).absolute()
        self._profiles = self.home / '.gemini'
        self._cache = {}
        self._lock = Lock()

    @contextmanager
    def _snapshot(self, db, wal=None):
        if self.scratch.resolve() != self.scratch or self.scratch.is_relative_to(self._profiles):
            raise ValueError('Antigravity summary snapshots require a private application directory')
        self.scratch.mkdir(mode=0o700, exist_ok=True)
        info = self.scratch.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Antigravity summary snapshots require a private application directory')
        with TemporaryDirectory(prefix='snapshot-', dir=self.scratch) as folder, _directory(Path(folder)) as dest:
            _snapshot_file(db, dest, _DB)
            if wal is not None:
                _snapshot_file(wal, dest, _WAL)
            yield (Path(folder) / _DB).as_uri() + ('?mode=ro' if wal is not None else '?mode=ro&immutable=1')

    @staticmethod
    def _check(path, fingerprint):
        with _directory(path) as current:
            if _fingerprint(current) != fingerprint:
                raise _Changed('Antigravity summary database changed while reading')

    def _read(self, path, directory, fingerprint):
        _, db, wal, _ = fingerprint
        with ExitStack() as stack:
            source = _open_source(stack, directory, _DB, db)
            if wal and wal[1]:
                journal = _open_source(stack, directory, _WAL, wal)
                header = os.pread(journal, 32, 0)
                if len(header) != 32 or header[:4] not in _WAL_MAGIC:
                    raise _Changed('Antigravity summary WAL is incomplete')
                with self._snapshot(source, journal) as uri:
                    self._check(path, fingerprint)
                    return _query(uri)
            if sys.platform == 'darwin':
                try:
                    rows = _query(f'file:/dev/fd/{source}?mode=ro&immutable=1')
                except sqlite3.OperationalError as error:
                    if getattr(error, 'sqlite_errorcode', None) != sqlite3.SQLITE_CANTOPEN:
                        raise
                else:
                    self._check(path, fingerprint)
                    return rows
            with self._snapshot(source) as uri:
                self._check(path, fingerprint)
                return _query(uri)

    def _profile_rows(self, name):
        path = self._profiles / name
        for _ in range(2):
            try:
                with _directory(path) as directory:
                    fingerprint = _fingerprint(directory)
                    if fingerprint is None:
                        break
                    cached = self._cache.get(name)
                    if cached and cached[0] == fingerprint:
                        return cached[1]
                    rows = self._read(path, directory, fingerprint)
                    self._cache[name] = fingerprint, rows
                    return rows
            except _Changed:
                continue
            except (OSError, ValueError, sqlite3.Error):
                break
        self._cache.pop(name, None)
        return ()

    def rows(self):
        with self._lock:
            sources = tuple(self._profile_rows(name) for name in _PROFILES)
        rows, verified = {}, {}
        for profile, source in zip(_PROFILES, sources):
            for sid, path, title, updated in source:
                if path not in verified:
                    verified[path] = _verified_workspace(path)
                if cwd := verified[path]:
                    key = sid.lower(), cwd
                    if key not in rows or updated > rows[key]['updated_at_ms']:
                        rows[key] = dict(id=sid, cwd=cwd, title=title, updated_at_ms=updated, profile=profile)
        return sorted(rows.values(), key=lambda row: (-row['updated_at_ms'], row['id'], row['cwd']))
