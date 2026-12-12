"""本机原生对话的文件变更、版本和轮次指纹。"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import select
from stat import S_ISDIR, S_ISREG
from threading import BoundedSemaphore, Lock
from time import sleep

_MAX_THREADS = 96
_MAX_REVISIONS = 4
_FD_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK
_ENCODER = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(',', ':'))


@dataclass(frozen=True)
class HistorySource:
    path: Path
    cwd: Path
    workspace: str
    directory_identity: tuple
    projection: Path | None = None

    def stamp(self):
        return file_stamp(self.path), file_stamp(self.projection)

    def revision(self, stamp):
        return sha256(repr((self.path, self.projection, stamp)).encode()).hexdigest() if stamp[0] else None


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def file_stamp(path):
    try:
        if path is not None and path.resolve(strict=True) == path:
            info = path.lstat()
            if S_ISREG(info.st_mode):
                return _stamp(info)
    except (OSError, RuntimeError):
        pass
    return None


def directory_identity(path):
    try:
        if path.resolve(strict=True) == path:
            info = path.lstat()
            if S_ISDIR(info.st_mode):
                return info.st_dev, info.st_ino
    except (OSError, RuntimeError):
        pass
    return None


def complete_line(path, stamp):
    if stamp is None or not stamp[2]:
        return False
    if path.suffix != '.jsonl':
        return True
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | _FD_FLAGS), 'rb') as file:
            if _stamp(os.fstat(file.fileno())) == stamp:
                file.seek(-1, os.SEEK_END)
                return file.read(1) == b'\n'
    except OSError:
        pass
    return False


def turn_signatures(turns):
    if len(turns) > 4096:
        return None
    result = []
    for turn in turns:
        # 内联图单独做内容指纹。增量比较仍能发现图片替换，同时避免转义、复制整段 Base64。
        images = turn.get('images') or ()
        if any(isinstance(image, str) and image.startswith('data:image/') and len(image) > 32_768 for image in images):
            turn = {**turn, 'images': [
                ['inline', sha256(image.encode('ascii')).hexdigest()] if isinstance(image, str)
                and image.startswith('data:image/') and len(image) > 32_768 and image.isascii() else image
                for image in images]}
        if _text_size_lower_bound(turn, 2 * 1024 * 1024) <= 2 * 1024 * 1024:
            result.append(sha256(_ENCODER.encode(turn).encode('utf-8')).digest()[:16])
            continue
        signature = sha256()
        for piece in _ENCODER.iterencode(turn):
            signature.update(piece.encode('utf-8'))
        result.append(signature.digest()[:16])
    return tuple(result)


class HistoryRevisions:
    def __init__(self):
        self.lock = Lock()
        self.slots = BoundedSemaphore(8)
        self.threads = OrderedDict()

    def get(self, key):
        with self.lock:
            if state := self.threads.get(key):
                self.threads.move_to_end(key)
                return state[0]
        return None

    def retain(self, key, source, revision, signatures, since):
        with self.lock:
            previous_source, history = self.threads.get(key, (None, OrderedDict()))
            if previous_source and (previous_source.cwd, previous_source.directory_identity) != (
                    source.cwd, source.directory_identity):
                history = OrderedDict()
            previous = history.get(since)
            history[revision] = signatures
            history.move_to_end(revision)
            while len(history) > _MAX_REVISIONS:
                history.popitem(last=False)
            self.threads[key] = source, history
            self.threads.move_to_end(key)
            while len(self.threads) > _MAX_THREADS:
                self.threads.popitem(last=False)
        if previous is not None and signatures is not None:
            return next((index for index, (old, new) in enumerate(zip(previous, signatures)) if old != new),
                        min(len(previous), len(signatures)))
        return None


@dataclass(frozen=True)
class _CodexHistoryEntry:
    stamp: tuple
    payload: bytes
    signatures: tuple[bytes, ...]
    size_bytes: int


def _text_size_lower_bound(value, limit):
    """超限时拒绝缓存，避免先复制明显过大的正文或内联图片。"""
    pending = [value]
    size = 0
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            size += len(item)
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
        if size > limit:
            return size
    return size


class CodexHistoryCache:
    """容量受限的 Codex 正文快照，调用方每次取值都会得到独立对象。"""

    def __init__(self, max_entries=2, max_bytes=24 * 1024 * 1024):
        if max_entries < 1 or max_bytes < 1:
            raise ValueError('Codex 历史缓存容量必须为正数')
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.lock = Lock()
        self.entries = OrderedDict()
        self.size_bytes = 0

    def _remove(self, key):
        entry = self.entries.pop(key, None)
        if entry is not None:
            self.size_bytes -= entry.size_bytes

    def invalidate(self, key):
        with self.lock:
            self._remove(key)

    def get(self, key, stamp):
        with self.lock:
            entry = self.entries.get(key)
            if entry is None:
                return None
            if entry.stamp != stamp:
                self._remove(key)
                return None
            self.entries.move_to_end(key)
            payload = entry.payload
        try:
            value = json.loads(payload)
            if (not isinstance(value, dict) or not isinstance(value.get('turns'), list)
                    or not isinstance(value.get('context'), dict)):
                self.invalidate(key)
                return None
            return value['turns'], value['context'], entry.signatures
        except (KeyError, TypeError, ValueError, UnicodeDecodeError, RecursionError):
            self.invalidate(key)
            return None

    def put(self, key, stamp, turns, context, signatures):
        if signatures is None:
            self.invalidate(key)
            return False
        try:
            value = dict(turns=turns, context=context)
            if _text_size_lower_bound(value, self.max_bytes) > self.max_bytes:
                self.invalidate(key)
                return False
            encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(',', ':'))
            payload = bytearray()
            for piece in encoder.iterencode(value):
                encoded = piece.encode('utf-8')
                if len(payload) + len(encoded) > self.max_bytes:
                    self.invalidate(key)
                    return False
                payload.extend(encoded)
        except (TypeError, ValueError, OverflowError, RecursionError):
            self.invalidate(key)
            return False
        saved_signatures = tuple(signatures)
        entry_size = len(payload) + sum(len(signature) for signature in saved_signatures)
        if entry_size > self.max_bytes:
            self.invalidate(key)
            return False
        entry = _CodexHistoryEntry(stamp, bytes(payload), saved_signatures, entry_size)
        with self.lock:
            self._remove(key)
            self.entries[key] = entry
            self.size_bytes += entry.size_bytes
            self.entries.move_to_end(key)
            while len(self.entries) > self.max_entries or self.size_bytes > self.max_bytes:
                oldest = next(iter(self.entries))
                self._remove(oldest)
        return True

class HistoryPending(Exception):
    """本机客户端正在写入原生记录，本次快照尚不可交付。"""


@contextmanager
def native_history_notifications(source):
    """优先等待 macOS 的 vnode 通知，也观测目录中的替换与新投影。"""
    queue = None
    descriptors = []
    try:
        if hasattr(select, 'kqueue'):
            queue = select.kqueue()
            paths = (source.path, source.projection)
            pending = []
            for path in {item for p in paths if p is not None for item in (p, p.parent)}:
                try:
                    if path.resolve(strict=True) != path:
                        continue
                    descriptor = os.open(path, _FD_FLAGS | getattr(os, 'O_EVTONLY', os.O_RDONLY))
                except (OSError, RuntimeError):
                    continue
                descriptors.append(descriptor)
                pending.append(select.kevent(descriptor, filter=select.KQ_FILTER_VNODE,
                    flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                    fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_RENAME |
                           select.KQ_NOTE_DELETE | select.KQ_NOTE_REVOKE | select.KQ_NOTE_ATTRIB))
            if pending:
                queue.control(pending, 0, 0)
    except OSError:
        if queue is not None:
            queue.close()
        queue = None

    def wait(seconds):
        if queue is not None and descriptors:
            try:
                return bool(queue.control(None, 1, seconds))
            except OSError:
                pass
        sleep(min(seconds, .2))
        return False

    try:
        yield wait
    finally:
        if queue is not None:
            queue.close()
        for descriptor in descriptors:
            os.close(descriptor)
