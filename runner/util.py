import contextlib
import fcntl
import hashlib
import json
import os
import re
import stat
from pathlib import Path
import tempfile
import uuid
from datetime import datetime, timezone


from . import RunnerError


_SECRET_FIELD = r'(?:api[_-]?key|auth[_-]?token|access[_-]?token|authorization|secret)'
_TOKEN_PREFIX = 'sk-'
_SECRET_MARKER = re.compile(_SECRET_FIELD + '|' + _TOKEN_PREFIX, re.I)
_SECRET = re.compile(
    r'(\b[\w.-]*' + _SECRET_FIELD + r'\b[\s"\x27:=]+(?:bearer\s+)?)[^\s"\x27,;]+'
    r'|\b' + _TOKEN_PREFIX + r'[\w-]{12,}\b', re.I)


def safe_text(value):
    if not isinstance(value, str):
        return ''
    # 长日志中没有任何凭据标记时，跳过对整段字段名前缀的回溯。
    if len(value) > 256 and not _SECRET_MARKER.search(value):
        return value
    return _SECRET.sub(lambda match: (match[1] or '') + '[已隐藏]', value)


class DataPending(RunnerError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def uid():
    return uuid.uuid4().hex


def atomic(path, data, exclusive=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix='.pending-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if exclusive:
            os.link(tmp, path)
        else:
            os.replace(tmp, path)
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def contained(root, relative, must_exist=True):
    root = Path(root).resolve()
    rel = Path(relative)
    if rel.is_absolute() or '..' in rel.parts:
        raise RunnerError('需要工作区内的相对路径')
    result = (root / rel).resolve()
    if not result.is_relative_to(root):
        raise RunnerError('路径越出允许目录')
    if must_exist and not result.is_file():
        raise RunnerError('文件不存在或尚未下载：' + str(relative))
    return result


def tree_size(path):
    size = 0
    pending = [path]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        try:
                            size += entry.stat(follow_symlinks=False).st_size
                        except FileNotFoundError:
                            continue
        except (FileNotFoundError, NotADirectoryError):
            continue
    return size


def read_ready(path, limit=32 * 1024 * 1024):
    path = Path(path)
    if path.is_symlink():
        raise RunnerError('同步/输入文件不能是软链接：' + path.name)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise RunnerError('文件类型或大小不符合要求：' + path.name)
    if getattr(info, 'st_flags', 0) & getattr(stat, 'SF_DATALESS', 0):
        from .cloud import request_download
        state=request_download(path)
        message=state.get('error') or state.get('download_error') or state.get('upload_error')
        if not message:message='已请求下载，等待文件就绪' if state.get('requested') else '尚不能确认下载请求'
        raise DataPending('iCloud占位文件：'+path.name+'；'+message)
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise RunnerError('文件读取超过限制：' + path.name)
    return raw


@contextlib.contextmanager
def process_lock(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            raise RunnerError('已有执行器运行，请通过本地页面操作') from e
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
