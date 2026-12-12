"""独立自建机器人使用飞书官方 HTTPS 接口。"""
from dataclasses import dataclass
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
from threading import Lock
from time import monotonic, time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from ..util import RunnerError, canonical
from .feishu_materials import CLIError, SAFE_ID, message_parts, response_data

DOMAIN = 'https://open.feishu.cn'
MESSAGES = '/open-apis/im/v1/messages'
TOKEN_API = '/open-apis/auth/v3/tenant_access_token/internal'
MAX_RESOURCE = 32 * 1024 * 1024
APP_ID = re.compile(r'cli_[A-Za-z0-9]{4,80}')
OPEN_ID = re.compile(r'ou_[A-Za-z0-9]{4,80}')
CHAT_ID = re.compile(r'oc_[A-Za-z0-9]{4,80}')
# 飞书 OpenAPI 通用错误码中明确拒绝无效 tenant_access_token 的两项。
_TENANT_TOKEN_REJECTION = frozenset({99991663, 99991665})


class _TokenRejected(CLIError):
    pass


@dataclass(repr=False)
class _Credential:
    value: str
    monotonic_deadline: float
    wall_deadline: float
    rejected: bool = False

    def usable(self):
        return monotonic() < self.monotonic_deadline and time() < self.wall_deadline


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, *args):
        return None


def app_secret(config):
    value = config.get('app_secret')
    if not isinstance(value, str) or not re.fullmatch(r'[!-~]{8,256}', value):
        raise RunnerError('飞书通道凭据格式无效')
    return value


class FeishuOpenAPI:
    def __init__(self, config, *, opener=None):
        self.app_id = config['app_id']
        self.credentials = {'app_secret': config.get('app_secret')}
        self.chat = config.get('chat_id')
        self.owner = config.get('owner_open_id')
        self.opener = opener or build_opener(ProxyHandler({}), NoRedirect())
        self.lock = Lock()
        self.credential = None

    def _open(self, method, path, *, token=None, params=None, body=None):
        headers = {'Accept': 'application/json'}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        if body is not None:
            headers['Content-Type'] = 'application/json; charset=utf-8'
        url = DOMAIN + path + (('?' + urlencode(params)) if params else '')
        request = Request(url, data=canonical(body).encode() if body is not None else None,
                          headers=headers, method=method)
        return self.opener.open(request, timeout=8)

    @staticmethod
    def _read_json(stream):
        raw = stream.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError('飞书响应超过大小限制')
        result = json.loads(raw)
        if not isinstance(result, dict) or type(result.get('code')) is not int:
            raise ValueError('飞书返回格式无效')
        return result

    @staticmethod
    def _require_success(result):
        code = result['code']
        if code:
            error_type = _TokenRejected if code in _TENANT_TOKEN_REJECTION else CLIError
            raise error_type(f'飞书拒绝了请求（{code}）', rejected=True) from None

    def _response(self, method, path, **fields):
        try:
            return self._open(method, path, **fields)
        except HTTPError as error:
            with error:
                # 网关/服务器错误无法证明发送未执行。只采信 4xx 的明确飞书拒绝回执。
                if not 400 <= error.code < 500:
                    raise CLIError('飞书接口暂不可用') from None
                try:
                    result = self._read_json(error)
                except (HTTPException, OSError, ValueError):
                    raise CLIError('飞书接口暂不可用或返回了无效响应') from None
            self._require_success(result)
            raise CLIError('飞书未返回有效的成功回执') from None

    def _json(self, method, path, **fields):
        try:
            with self._response(method, path, **fields) as stream:
                result = self._read_json(stream)
        except (HTTPException, OSError, ValueError):
            raise CLIError('飞书接口暂不可用或返回了无效响应') from None
        self._require_success(result)
        return result

    def _token_locked(self):
        if self.credential and self.credential.usable():
            return self.credential
        self.credential = None
        started, started_wall = monotonic(), time()
        result = self._json('POST', TOKEN_API, body=dict(app_id=self.app_id, app_secret=app_secret(self.credentials)))
        token, expiry = result.get('tenant_access_token'), result.get('expire', 0)
        if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,1024}', token) or type(expiry) is not int or expiry <= 0:
            raise CLIError('飞书未签发有效的应用访问令牌')
        ttl = max(1, expiry - 120)
        self.credential = _Credential(token, started + ttl, started_wall + ttl)
        return self.credential

    def _replace_rejected(self, credential, *, retry):
        with self.lock:
            # 比较签发结果身份。飞书可能再次签发相同字串，较晚的旧请求不能清除新缓存。
            if self.credential is credential:
                self.credential = None
            already_rejected, credential.rejected = credential.rejected, True
            if not retry:
                return None
            if self.credential and self.credential.usable():
                return self.credential
            if not already_rejected:
                return self._token_locked()
            return None

    def _authenticated(self, operation, *args, **fields):
        with self.lock:
            credential = self._token_locked()
        try:
            return operation(*args, token=credential.value, **fields)
        except _TokenRejected:
            try:
                replacement = self._replace_rejected(credential, retry=True)
            except (CLIError, RunnerError) as error:
                # 首次请求已被明确拒绝，刷新失败发生在再次请求之前。
                raise CLIError(f'飞书访问令牌刷新失败。{error}', rejected=True) from None
            if replacement is None:
                raise
        try:
            return operation(*args, token=replacement.value, **fields)
        except _TokenRejected:
            self._replace_rejected(replacement, retry=False)
            raise

    def _api(self, method, path, **fields):
        return self._authenticated(self._json, method, path, **fields)

    def verify_bot(self):
        try:
            bot = self._api('GET', '/open-apis/bot/v3/info').get('bot')
        except CLIError as error:
            raise RunnerError(f'无法验证飞书机器人。请检查 App ID、App Secret 和发布状态。{error}') from None
        if (not isinstance(bot, dict) or bot.get('activate_status') != 2 or
                not OPEN_ID.fullmatch(str(bot.get('open_id') or ''))):
            raise RunnerError('飞书应用的机器人未启用')
        name = bot.get('app_name')
        return dict(bot_open_id=bot['open_id'], bot_name=(name.replace(app_secret(self.credentials), '〔已隐藏〕')[:120]
                                                           if isinstance(name, str) and name else '飞书机器人'))

    def _verify_chat(self, chat_id):
        chat = response_data(self._api('GET', '/open-apis/im/v1/chats/' + chat_id))
        if chat.get('chat_mode') != 'p2p' or chat.get('chat_id', chat_id) != chat_id:
            raise RunnerError('请选择本人和该机器人之间的单聊')

    def verify_pairing_chat(self, chat_id, owner_open_id, bot_open_id):
        """The authenticated receive event supplies the sender and the exact chat."""
        if (not CHAT_ID.fullmatch(str(chat_id or '')) or not OPEN_ID.fullmatch(str(owner_open_id or ''))
                or not OPEN_ID.fullmatch(str(bot_open_id or '')) or owner_open_id == bot_open_id):
            raise RunnerError('未能验证你与机器人的会话身份')
        try:
            self._verify_chat(chat_id)
        except (CLIError, ValueError):
            raise RunnerError('无法核验你与机器人的会话，请检查机器人读取会话信息的权限') from None

    def verify(self):
        bot = self.verify_bot()
        if bot['bot_open_id'] == self.owner:
            raise RunnerError('飞书应用的机器人未启用，或本人 Open ID 填成了机器人 Open ID')
        try:
            self._verify_chat(self.chat)
            history = response_data(self._api('GET', MESSAGES, params=dict(
                container_id_type='chat', container_id=self.chat, sort_type='ByCreateTimeDesc', page_size=50)))
        except (CLIError, ValueError) as error:
            raise RunnerError(f'无法验证单聊。请检查会话 ID、读取会话信息和消息历史权限。{error}') from None
        items = history.get('items')
        if not isinstance(items, list) or not any(
                str(mid.get('chat_id')) == self.chat and sender == self.owner and kind == 'user' and not mid.get('deleted')
                for mid, sender, kind in (message_parts(row) for row in items if isinstance(row, dict))):
            raise RunnerError('单聊中未找到本人 Open ID 发送的消息，请在飞书先向该机器人发一条文字，再核对并保存')
        return bot

    def __call__(self, args, *, cwd=None):
        if args[:2] == ['api', 'GET']:
            path = args[2]
            if path == MESSAGES:
                params = json.loads(args[args.index('--params') + 1])
                if params.get('container_id_type') != 'chat' or params.get('container_id') != self.chat:
                    raise CLIError('飞书历史请求超出绑定单聊')
                result = self._api('GET', MESSAGES, params=params)
                items = response_data(result).get('items')
                if not isinstance(items, list) or not all(isinstance(row, dict) and
                                                          row.get('chat_id') == self.chat for row in items):
                    raise CLIError('飞书历史响应无法验证属于已绑定单聊')
                return result
            mid = path.removeprefix(MESSAGES + '/')
            if path != f'{MESSAGES}/{mid}' or not SAFE_ID.fullmatch(mid):
                raise CLIError('飞书消息标识无效')
            result = self._api('GET', path)
            items = response_data(result).get('items')
            if not isinstance(items, list) or not items or not isinstance(items[0], dict) or items[0].get('chat_id') != self.chat:
                raise CLIError('飞书引用消息不属于绑定单聊')
            return result

        def flag(key):
            return args[args.index(key) + 1]

        if args[:2] in (['im', '+messages-reply'], ['im', '+messages-send']):
            body = dict(msg_type='text', content=canonical(dict(text=flag('--text'))), uuid=flag('--idempotency-key'))
            if args[1] == '+messages-reply':
                mid = flag('--message-id')
                if not SAFE_ID.fullmatch(mid):
                    raise CLIError('飞书回复标识无效', rejected=True)
                if '--reply-in-thread' in args:
                    body['reply_in_thread'] = True
                return self._api('POST', f'{MESSAGES}/{mid}/reply', body=body)
            if flag('--chat-id') != self.chat:
                raise CLIError('飞书回复超出绑定单聊', rejected=True)
            return self._api('POST', MESSAGES, params={'receive_id_type': 'chat_id'}, body={**body, 'receive_id': self.chat})
        if args[:2] == ['im', '+messages-resources-download']:
            return self._download(cwd, flag('--output'), flag('--message-id'), flag('--file-key'), flag('--type'))
        raise CLIError('飞书操作不在通道支持范围内')

    def _download(self, directory, output, mid, key, kind):
        if not (directory and Path(output).name == output and SAFE_ID.fullmatch(mid) and SAFE_ID.fullmatch(key)
                and kind in {'image', 'file'}):
            raise CLIError('飞书材料标识无效')
        destination = Path(directory) / output
        path = f'{MESSAGES}/{mid}/resources/{quote(key)}'
        return self._authenticated(self._download_resource, path, destination, kind)

    def _download_resource(self, path, destination, kind, *, token):
        with self._response('GET', path, token=token, params={'type': kind}) as stream:
            mime = (stream.headers.get('Content-Type') or '').partition(';')[0].strip().lower()
            if (mime == 'application/json' or mime.endswith('+json')) and not stream.headers.get('Content-Disposition'):
                try:
                    result = self._read_json(stream)
                except (HTTPException, OSError, ValueError):
                    raise CLIError('飞书未返回附件文件') from None
                self._require_success(result)
                raise CLIError('飞书未返回附件文件')
            with os.fdopen(os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as file:
                remaining = MAX_RESOURCE
                while chunk := stream.read(65536):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise CLIError('飞书附件超过 32 MiB')
                    file.write(chunk)
        return {'code': 0}
