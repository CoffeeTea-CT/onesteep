"""Claude Code 会话摘要的本机可重建索引。"""
import json
import os
import re
from stat import S_ISREG
from threading import BoundedSemaphore, Lock

from ..util import atomic

INDEX_NAME = 'claude-session-index-v1.json'
_ESCAPED_ASCII_LETTER = re.compile(rb'\\u00(?:[46][1-9a-fA-F]|[57][0-9aA])')
_BARE_CR = re.compile(rb'\r(?!\n)')
_MAX_PROJECTION_BYTES = 80 * 1024 * 1024
_PROJECTION_SLOT = BoundedSemaphore(1)


def source_stamp(info):
    if S_ISREG(info.st_mode):
        return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _record(raw):
    try:
        row = json.loads(raw.decode('utf-8', errors='replace'))
    except ValueError:
        return None
    if isinstance(row, dict) and not (row.get('isSidechain') or row.get('isMeta') or row.get('isCompactSummary')):
        return row


def _assistant_model(row):
    message = row.get('message')
    if row.get('type') == 'assistant' and isinstance(message, dict) and isinstance(message.get('model'), str):
        return message['model']


def projected_summary(path, fallback_cwd, user_title, *, include_title_source=False):
    """只解码摘要用到的 JSONL 行，原始正文仍走完整解析器。"""
    if not _PROJECTION_SLOT.acquire(blocking=False):
        return None
    try:
        if path.stat().st_size > _MAX_PROJECTION_BYTES:
            return None
        with path.open('rb') as stream:
            raw = stream.read(_MAX_PROJECTION_BYTES + 1)
        if (len(raw) > _MAX_PROJECTION_BYTES or (b'\\u00' in raw and _ESCAPED_ASCII_LETTER.search(raw))
                or (b'\r' in raw and _BARE_CR.search(raw))):
            return None
        result = _project(raw, fallback_cwd, user_title)
        return result if include_title_source else result[:4]
    except OSError:
        return None
    finally:
        _PROJECTION_SLOT.release()


def _project(raw, fallback_cwd, user_title):
    def find(key, value, *, reverse=False):
        cursor = len(raw) if reverse else 0
        while 0 <= cursor <= len(raw):
            match = raw.rfind(key, 0, cursor) if reverse else raw.find(key, cursor)
            if match < 0:
                break
            start = raw.rfind(b'\n', 0, match) + 1
            end = raw.find(b'\n', match)
            if end < 0:
                end = len(raw)
            if (row := _record(raw[start:end])) is not None and (found := value(row)):
                return found
            cursor = start - 1 if reverse else end + 1

    def user(row):
        if row.get('type') == 'user' and isinstance(row.get('message'), dict):
            return user_title(row['message'])

    first = find(b'"user"', user) or ''
    titled = find(b'"customTitle"', lambda row: row if isinstance(row.get('customTitle'), str) and row['customTitle'] else None,
                  reverse=True) or {}
    cwd = find(b'"cwd"', lambda row: row.get('cwd'), reverse=True) or fallback_cwd
    model = find(b'"model"', _assistant_model, reverse=True)
    return first, titled.get('customTitle', ''), cwd, model, titled.get('type') == 'custom-title'


class ClaudeSessionIndex:
    def __init__(self, directory):
        self.directory = directory
        self.lock = Lock()
        self.entries = None

    def load(self):
        if self.entries is not None:
            return self.entries
        self.entries = {}
        try:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(self.directory / INDEX_NAME, flags), encoding='utf-8') as stream:
                info = os.fstat(stream.fileno())
                if S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077:
                    data = json.load(stream)
                    if isinstance(data, dict):
                        self.entries = {key: value for key, value in data.items()
                                        if isinstance(value, list) and len(value) == 2
                                        and (value[1] is None or isinstance(value[1], dict))}
        except (OSError, ValueError):
            pass
        return self.entries

    def save(self, entries):
        if entries == self.entries:
            return
        self.entries = entries
        try:
            data = json.dumps(entries, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            atomic(self.directory / INDEX_NAME, data)
        except (OSError, ValueError):
            pass
