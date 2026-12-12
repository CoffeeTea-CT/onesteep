"""Short-lived read-only Feishu pairing sessions."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
from queue import Empty, Full, Queue
import re
import secrets
import subprocess
from threading import Event, RLock, Thread
from time import monotonic

from ..util import RunnerError
from .feishu_materials import SAFE_ID
from .feishu_openapi import CHAT_ID, OPEN_ID

TTL = 300
READY_TIMEOUT = 8
_ALPHABET = '0123456789ABCDEFGHJKMNPQRSTVWXYZ'
_CODE = re.compile(rf'CT-[{_ALPHABET}]{{16}}')
_PAIRING_ID = re.compile(r'[0-9a-f]{32}')
_CANDIDATE = {'app_id', 'owner_open_id', 'chat_id', 'message_id'}


def is_pairing_code(value):
    return isinstance(value, str) and _CODE.fullmatch(value) is not None


def _spawn(values):
    from .feishu_event_worker import spawn_pairing

    return spawn_pairing(values)


def _stop_process(process):
    try:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        if process.poll() is None:
            return False
    for pipe in (process.stdin, process.stdout, process.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass
    return True


@dataclass
class Session:
    id: str
    app_id: str
    expires_at: str
    deadline: float
    bot_name: str
    bot_open_id: str
    credentials: dict | None = field(repr=False)
    process: object = field(repr=False)
    stop: Event = field(default_factory=Event, repr=False)
    ready: Event = field(default_factory=Event, repr=False)
    disconnected: Event = field(default_factory=Event, repr=False)
    thread: Thread | None = field(default=None, repr=False)
    status: str = 'waiting'
    match: dict | None = field(default=None, repr=False)
    last_error: str | None = None
    consumed: bool = False

    def public(self):
        data = {'pairing_id': self.id, 'bot_name': self.bot_name, 'expires_at': self.expires_at,
                'status': self.status}
        if self.last_error:
            data['last_error'] = self.last_error
        return data

    def expire(self):
        self.credentials = self.match = None
        self.status = 'expired'
        self.last_error = None
        self.stop.set()


class FeishuPairings:
    def __init__(self, *, process_factory=_spawn, ttl=TTL, allowed=lambda: True):
        self.lock = RLock()
        self.sessions = {}
        self.process_factory, self.ttl, self.allowed = process_factory, ttl, allowed
        self.closed = False

    def _get(self, pairing_id):
        if not isinstance(pairing_id, str) or not _PAIRING_ID.fullmatch(pairing_id):
            raise RunnerError('飞书配对标识无效')
        session = self.sessions.get(pairing_id)
        if session and not session.consumed and session.status in ('waiting', 'matched') and monotonic() >= session.deadline:
            session.expire()
        return session

    def _prune(self):
        current = monotonic()
        self.sessions = {key: session for key, session in self.sessions.items()
                         if current - session.deadline < TTL or session.process.poll() is None
                         or (session.thread and session.thread.is_alive())}

    @staticmethod
    def _occupied(session):
        return (session.process.poll() is None or
                not session.consumed and session.status in ('waiting', 'matched') and monotonic() < session.deadline)

    def active(self, app_id, *, except_id=None):
        with self.lock:
            self._prune()
            return any(key != except_id and session.app_id == app_id and self._occupied(session)
                       for key, session in self.sessions.items())

    def start(self, credentials, transport):
        with self.lock:
            if self.closed:
                raise RunnerError('OneSteep 后台服务正在停止')
            if not self.allowed():
                raise RunnerError('当前设备尚不能接管飞书连接')
            if self.active(credentials['app_id']):
                raise RunnerError('该飞书应用已有正在进行的配对，请先取消或保存')
            if len(self.sessions) >= 64 or sum(self._occupied(session) for session in self.sessions.values()) >= 8:
                raise RunnerError('本机有太多配对会话，请稍后重试')
        verified = transport.verify_bot()
        bot = verified.get('bot_open_id')
        if not isinstance(bot, str) or not OPEN_ID.fullmatch(bot):
            raise RunnerError('未能验证飞书机器人身份')
        label = verified.get('bot_name')
        if isinstance(label, str):
            label = ''.join(char for char in label if char.isprintable()).strip()[:120]
        else:
            label = None
        # Only the initial browser response and the ephemeral SDK child receive the code.
        code = 'CT-' + ''.join(secrets.choice(_ALPHABET) for _ in range(16))
        issued = datetime.now(timezone.utc)
        expires_at = (issued + timedelta(seconds=self.ttl)).isoformat()
        deadline = monotonic() + self.ttl
        with self.lock:
            if self.closed or not self.allowed() or self.active(credentials['app_id']):
                raise RunnerError('飞书应用暂时无法开始新的配对')
            try:
                process = self.process_factory(dict(credentials, code=code, start_at=issued.isoformat(),
                                                    expires_at=expires_at))
            except (OSError, RunnerError):
                raise RunnerError('本机无法启动飞书配对监听') from None
            session = Session(secrets.token_hex(16), credentials['app_id'], expires_at, deadline,
                              label or '飞书机器人', bot, dict(credentials), process)
            session.thread = Thread(target=self._run, args=(session, transport), name='feishu-pairing', daemon=True)
            self.sessions[session.id] = session
            session.thread.start()
        until = monotonic() + min(READY_TIMEOUT, self.ttl)
        while not session.ready.is_set() and monotonic() < until and session.process.poll() is None:
            session.ready.wait(0.1)
        with self.lock:
            if (not session.ready.is_set() or session.status not in ('waiting', 'matched')
                    or monotonic() >= session.deadline
                    or (session.disconnected.is_set() and session.status != 'matched')):
                session.expire()
            else:
                return {**session.public(), 'code': code, 'status': 'waiting'}
        if session.process.poll() is None:
            session.thread.join(4.5)
        raise RunnerError('飞书长连接尚未就绪，请检查事件订阅后重新配对')

    def _candidate(self, session):
        lines = Queue(maxsize=2)

        def read(stdout, stream):
            try:
                for line in stream:
                    if not stdout:
                        marker = line.strip()
                        if marker == 'feishu-websocket: connected':
                            session.ready.set()
                        elif marker == 'feishu-websocket: disconnected' and session.ready.is_set():
                            session.disconnected.set()
                        continue
                    try:
                        lines.put_nowait(line)
                    except Full:
                        continue
            except (OSError, ValueError):
                pass
            finally:
                if stdout:
                    try:
                        lines.put_nowait(None)
                    except Full:
                        pass

        for stdout, pipe in ((True, session.process.stdout), (False, session.process.stderr)):
            Thread(target=read, args=(stdout, pipe), daemon=True).start()
        while (not session.stop.is_set() and not session.disconnected.is_set()
               and monotonic() < session.deadline and self.allowed()):
            try:
                line = lines.get(timeout=0.15)
            except Empty:
                if session.process.poll() is not None:
                    break
                continue
            if line is None:
                break
            try:
                candidate = json.loads(line) if len(line) <= 2048 else None
            except (ValueError, RecursionError):
                continue
            if (isinstance(candidate, dict) and set(candidate) == _CANDIDATE
                    and all(isinstance(value, str) for value in candidate.values())
                    and candidate['app_id'] == session.app_id
                    and OPEN_ID.fullmatch(candidate['owner_open_id']) and candidate['owner_open_id'] != session.bot_open_id
                    and CHAT_ID.fullmatch(candidate['chat_id']) and SAFE_ID.fullmatch(candidate['message_id'])
                    and candidate['message_id'].startswith('om_')):
                return candidate
        return None

    def _run(self, session, transport):
        error = None
        candidate = None
        try:
            candidate = self._candidate(session)
        except (OSError, ValueError, TypeError, AttributeError):
            error = '飞书配对监听无法读取事件'
        if not _stop_process(session.process):
            candidate, error = None, '飞书配对监听未能关闭'
        if candidate and not session.stop.is_set() and monotonic() < session.deadline and self.allowed():
            try:
                transport.verify_pairing_chat(candidate['chat_id'], candidate['owner_open_id'], session.bot_open_id)
            except Exception:
                candidate, error = None, '无法核验你与机器人的会话，请检查机器人读取会话信息的权限'
        with self.lock:
            if session.stop.is_set() or monotonic() >= session.deadline or not self.allowed():
                session.expire()
            elif candidate is None:
                session.status = 'failed'
                session.credentials = None
                session.last_error = error or '飞书配对监听已断开，请重新开始配对'
            else:
                session.match, session.status = candidate, 'matched'
        if session.status == 'matched':
            session.stop.wait(max(0, session.deadline - monotonic()))
            with self.lock:
                if not session.consumed:
                    session.expire()

    def status(self, pairing_id, *, cancel=False):
        with self.lock:
            session = self._get(pairing_id)
            if session is None:
                return {'pairing_id': pairing_id, 'status': 'expired'}
            if cancel and not session.consumed:
                session.expire()
            result = session.public()
        if cancel and session.process.poll() is None and session.thread:
            session.thread.join(4.5)
        return result

    def claim(self, pairing_id):
        with self.lock:
            session = self._get(pairing_id)
            if session and session.consumed:
                return None
            if not session or session.status != 'matched':
                raise RunnerError('请先向机器人发送有效的配对码')
            if session.process.poll() is None:
                raise RunnerError('飞书配对监听仍在结束，请稍后重试')
            return session

    def consume(self, session):
        with self.lock:
            session.consumed = True
            session.credentials = session.match = None
            session.stop.set()

    def close(self):
        with self.lock:
            self.closed = True
            sessions = list(self.sessions.values())
            for session in sessions:
                if not session.consumed:
                    session.expire()
        end = monotonic() + 5
        for session in sessions:
            if session.thread:
                session.thread.join(max(0, end - monotonic()))
