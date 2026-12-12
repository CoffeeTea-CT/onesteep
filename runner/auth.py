"""本机设备凭据与短期浏览器会话；不进入iCloud任务载荷。"""
import base64
import fcntl
import hashlib
import hmac
import json
import os
import secrets
import stat
import threading
import time
from uuid import UUID

from .util import RunnerError


def owner_token(device):
    seed = base64.b64decode(device['private'], validate=True)
    if len(seed) != 32:
        raise RunnerError('本机设备凭据无效')
    return hmac.new(seed, b'steep-runner-local-api-v1', hashlib.sha256).hexdigest()


def consume_mention_grant(data_dir, token, scope, payload):
    """核对原生窗口为本次正文写下的摘要；重复使用同一凭据会被拒绝。"""
    directory = None
    try:
        if str(UUID(token)) != token or str(UUID(scope)) != scope.lower():
            return False
        directory = os.open(data_dir / 'direct-mention-grants', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(token, flags, dir_fd=directory), 'rb') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            info = os.fstat(stream.fileno())
            named = os.stat(token, dir_fd=directory, follow_symlinks=False)
            if (not os.path.samestat(info, named) or info.st_nlink != 1 or not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid() or info.st_mode & 0o077
                    or not 0 <= time.time() - info.st_mtime <= 60 or info.st_size > 512):
                return False
            grant = json.loads(stream.read(513))
            if (not isinstance(grant, dict) or grant.get('scope') != scope
                    or grant.get('sha256') != hashlib.sha256(payload).hexdigest()):
                return False
            os.unlink(token, dir_fd=directory)
            return True
    except (ValueError, TypeError, OSError, AttributeError):
        return False
    finally:
        if directory is not None:
            os.close(directory)


class LocalAuth:
    def __init__(self, device, clock=time.monotonic):
        self.owner = owner_token(device)
        self.clock = clock
        self.tickets = {}
        self.sessions = {}
        self.lock = threading.Lock()

    def _prune(self):
        now = self.clock()
        for entries in (self.tickets, self.sessions):
            for key, expires in list(entries.items()):
                if expires <= now:
                    del entries[key]

    def authorized(self, header, owner_only=False):
        token = header.removeprefix('Bearer ') if header.startswith('Bearer ') else ''
        if not token.isascii():
            return False
        if secrets.compare_digest(token, self.owner):
            return True
        with self.lock:
            self._prune()
            return not owner_only and token in self.sessions

    def ticket(self):
        with self.lock:
            self._prune()
            if len(self.tickets) >= 64:
                raise RunnerError('打开请求过多，请稍后重试')
            token = secrets.token_urlsafe(32)
            self.tickets[token] = self.clock() + 60
            return token

    def exchange(self, ticket):
        with self.lock:
            self._prune()
            if not isinstance(ticket, str) or ticket not in self.tickets:
                raise RunnerError('打开链接已失效，请从Mac App重新打开任务总览')
            if len(self.sessions) >= 64:
                raise RunnerError('会话数量达到上限，请稍后重试')
            del self.tickets[ticket]
            token = secrets.token_urlsafe(32)
            self.sessions[token] = self.clock() + 12 * 3600
            return token
