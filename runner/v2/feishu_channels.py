"""Local Feishu channel catalog and the lifecycle of its consumers."""

from hashlib import sha256
import re
from threading import Event, RLock, Thread
from time import monotonic
from uuid import uuid4

from ..feishu import stamp
from ..util import RunnerError, atomic, canonical, now
from .feishu_binding import (CREDENTIAL_KEYS, _account, _identity, personal_gateway, private_json,
                             spawn_sdk, validate_application)
from .feishu_materials import SAFE_ID
from .feishu_openapi import APP_ID, CHAT_ID, OPEN_ID, FeishuOpenAPI
from .feishu_pairing import FeishuPairings

FILE_NAME = 'feishu-channel-credentials-v1.json'
MAX_FILE = 128 * 1024
_LOCAL_ID = re.compile(r'channel-[a-f0-9]{32}')
_PAIRING_KEYS = {'app_id', 'chat_id', 'message_id'}


def _name(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 64 or not value.isprintable():
        raise RunnerError('请输入 1–64 字的通道名称')
    return value.strip()


def _channel_identity(config):
    return config.get('app_id', config.get('expected_app_id')), config.get('owner_open_id'), config.get('chat_id')


def _matches(left, right):
    app, _, chat = _channel_identity(left)
    prior_app, _, prior_chat = _channel_identity(right)
    return bool((app and app == prior_app) or (chat and chat == prior_chat))


def _manifest_bytes(manifest):
    encoded = canonical(manifest).encode()
    if len(encoded) > MAX_FILE:
        raise RunnerError('本机飞书通道配置超过上限')
    return encoded


def _pairing_messages(config):
    messages = config.get('pairing_messages', [])
    if not isinstance(messages, list) or not all(
            isinstance(item, dict) and set(item) == _PAIRING_KEYS and
            all(isinstance(item[key], str) and pattern.fullmatch(item[key])
                for key, pattern in (('app_id', APP_ID), ('chat_id', CHAT_ID), ('message_id', SAFE_ID)))
            for item in messages):
        raise ValueError('invalid pairing message identity')
    return messages


def _paired_messages(config, match):
    messages = _pairing_messages(config or {})
    if match:
        marker = {key: match[key] for key in _PAIRING_KEYS}
        if marker not in messages:
            return [*messages, marker]
    return messages


class FeishuChannels:
    def __init__(self, store, *, registry, ready, can_run, wake):
        self.store, self.registry, self.ready, self.wake = store, registry, ready, wake
        self.can_run = can_run
        self.allowed = True
        self.lock = RLock()
        self.path = store.data_dir / FILE_NAME
        self.error = None
        self.manifest = self._load()
        self.workers = {}
        self.errors = {}
        self.verified = {}
        self.transport_factory = FeishuOpenAPI
        self.process_factory = spawn_sdk
        self.pairings = FeishuPairings(allowed=lambda: self.available and self.can_run())

    @property
    def available(self):
        return self.allowed and self.error is None and self.ready()

    def _load(self):
        empty = {'version': 2, 'channels': {}}
        try:
            value = private_json(self.path, MAX_FILE)
            if (not isinstance(value, dict) or value.get('version') != 2
                    or not isinstance(value.get('channels'), dict)):
                raise ValueError('invalid catalog')
            for channel_id, config in value['channels'].items():
                if (not _LOCAL_ID.fullmatch(channel_id) or not isinstance(config, dict)
                        or type(config.get('enabled')) is not bool or not isinstance(config.get('start_at'), str)
                        or (config.get('bot_open_id') is not None
                            and not OPEN_ID.fullmatch(str(config['bot_open_id'])))):
                    raise ValueError('invalid channel')
                _identity(config, require_workspace=False)
                if config.get('workspace') is not None and not isinstance(config['workspace'], str):
                    raise ValueError('invalid project')
                _name(config.get('name'))
                stamp(config['start_at'])
                _pairing_messages(config)
            return value
        except FileNotFoundError:
            return empty
        except (OSError, ValueError, TypeError, RunnerError):
            self.error = '本机飞书通道登记无法读取，请核对配置文件'
            return empty

    def _workspace(self, workspace):
        entry = self.registry().get(workspace)
        if not entry:
            raise RunnerError('所选工作区尚未添加或已不可用')
        return entry

    def _route_available(self, workspace):
        try:
            self._workspace(workspace)
        except RunnerError:
            return False
        return True

    @staticmethod
    def _settings(config):
        return config.get('name') or config.get('bot_name') or '飞书助手', config['workspace'], config['enabled']

    def _ensure_unique(self, config, channel_id=None, *, pairing_id=None):
        if self.error:
            raise RunnerError(self.error)
        if not self.ready():
            raise RunnerError('本机飞书通道正在初始化，请稍后重试')
        self._check_pairing(config, pairing_id)
        for key, existing in self.manifest['channels'].items():
            if key != channel_id and _matches(config, existing):
                raise RunnerError('该应用或单聊已由现有飞书通道接管')

    def _check_pairing(self, config, pairing_id=None):
        if self.pairings.active(_channel_identity(config)[0], except_id=pairing_id):
            raise RunnerError('该飞书应用正在配对，请先取消或保存配对')

    def _start(self, channel_id, config, *, pairing_id=None):
        if not self.available:
            return
        _, workspace, enabled = self._settings(config)
        if not enabled or not self._route_available(workspace):
            return
        current = self.workers.get(channel_id)
        if current and current[2].is_alive():
            return
        stop = Event()
        try:
            self._ensure_unique(config, channel_id, pairing_id=pairing_id)
            gateway = personal_gateway(
                self.store, config, wake=self.wake, transport_factory=self.transport_factory,
                process_factory=self.process_factory, can_run=lambda: (
                    not stop.is_set() and self.available and self.can_run() and self._route_available(workspace)))
        except RunnerError as error:
            self.errors[channel_id] = str(error)
            return
        self.errors.pop(channel_id, None)
        thread = Thread(target=gateway.run, args=(stop,), name=f'feishu-{channel_id}', daemon=True)
        self.workers[channel_id] = gateway, stop, thread
        thread.start()

    def start(self):
        with self.lock:
            if not self.available:
                return
            for channel_id, config in self.manifest['channels'].items():
                self._start(channel_id, config)

    def reconcile(self):
        if self.lock.acquire(blocking=False):
            try:
                self.start()
            finally:
                self.lock.release()

    def _stop(self, channel_id):
        if worker := self.workers.get(channel_id):
            _, stop, thread = worker
            stop.set()
            thread.join(timeout=12)
            if thread.is_alive():
                raise RunnerError('飞书通道正在结束当前请求，请稍后重试')
            self.workers.pop(channel_id, None)

    def close(self):
        with self.lock:
            self.pairings.close()
            for _, stop, _ in self.workers.values():
                stop.set()
            for channel_id in tuple(self.workers):
                try:
                    self._stop(channel_id)
                except RunnerError:
                    continue

    def _watermark(self, account, app_id, owner, chat, application, start_at):
        binding = dict(account=account, expected_app_id=app_id, owner_open_id=owner, chat_id=chat,
                       application=application)
        state = self.store.s.meta(f'v2_feishu:{account}:{chat}') or self.store.s.meta(f'feishu:{account}')
        try:
            if isinstance(state, dict) and state.get('binding') == binding:
                return max(stamp(start_at), stamp(state['watermark'])).isoformat() if start_at else state['watermark']
        except (ValueError, TypeError, KeyError):
            pass
        return start_at

    def _summary(self, channel_id, config):
        app, owner, chat = _channel_identity(config)
        account = _account(config)
        name, workspace, enabled = self._settings(config)
        worker = self.workers.get(channel_id)
        live = worker[0].state() if worker else {}
        state = dict(ready=False, connected=False, status='waiting', last_error=None,
                     watermark=self._watermark(account, app, owner, chat,
                                               config.get('binding_application', 'official'), config['start_at']))
        state.update(live)
        state.update(id=channel_id, name=name, display_name=name, workspace=workspace, enabled=bool(enabled),
                     account=account, app_id=app, owner_open_id=owner, chat_id=chat,
                     bot_name=config.get('bot_name'))
        if not enabled or not self.allowed:
            state.update(status='disabled', ready=False, connected=False)
        elif not self._route_available(workspace):
            state.update(status='workspace_unavailable', ready=False, connected=False,
                         last_error='默认任务工作区尚未绑定，可重新绑定或更换默认工作区')
        elif error := self.error or self.errors.get(channel_id):
            state.update(status='configuration_error', ready=False, connected=False, last_error=error)
        elif worker and worker[1].is_set():
            state.update(status='stopping', ready=False, connected=False)
        return state

    def state(self):
        summaries = [self._summary(channel_id, config) for channel_id, config in self.manifest['channels'].items()]
        return {'channels': summaries, 'available': self.available, 'last_error': self.error}

    def workspace_for_origin(self, account, chat_id):
        """Read with the channel lock acquired before the task store transaction."""
        if not isinstance(account, str) or not isinstance(chat_id, str) or not account or not chat_id:
            return None
        with self.lock:
            if self.error or not self.ready():
                return None
            matches = [config['workspace'] for config in self.manifest['channels'].values()
                       if config['chat_id'] == chat_id and _account(config) == account]
            if len(matches) == 1 and self._route_available(matches[0]):
                return matches[0]
        return None

    @staticmethod
    def _credentials(body, prior):
        supplied = body.get('credentials', {key: body[key] for key in CREDENTIAL_KEYS if key in body})
        if not isinstance(supplied, dict) or set(supplied) - set(CREDENTIAL_KEYS):
            raise RunnerError('飞书通道凭据格式无效')
        saved = prior or {}
        merged = {key: supplied.get(key, saved.get(key)) for key in CREDENTIAL_KEYS}
        if (not merged['app_secret'] and merged['app_id'] == saved.get('app_id')):
            merged['app_secret'] = saved.get('app_secret')
        if ('app_id' in supplied and supplied['app_id'] != saved.get('app_id')
                and not supplied.get('app_secret')):
            merged['app_secret'] = None
        _identity(merged, require_workspace=False)
        return merged

    def _verification(self, credentials):
        fingerprint = sha256(canonical(credentials).encode()).hexdigest()
        current = monotonic()
        self.verified = {key: entry for key, entry in self.verified.items() if entry[0] > current}
        if fingerprint in self.verified:
            return self.verified[fingerprint][1]
        verified = self.transport_factory(credentials).verify()
        bot = verified.get('bot_open_id')
        if not isinstance(bot, str) or not OPEN_ID.fullmatch(bot):
            raise RunnerError('未能验证飞书机器人身份')
        label = verified.get('bot_name')
        if isinstance(label, str):
            label = ''.join(char for char in label if char.isprintable()).strip()[:120]
        result = {'bot_open_id': bot, 'bot_name': label or '飞书机器人'}
        if len(self.verified) >= 16:
            self.verified.pop(next(iter(self.verified)))
        self.verified[fingerprint] = current + 300, result
        return result

    def _persist(self, channel_id, value, *, pairing_id=None):
        entries = dict(self.manifest['channels'])
        if value is None:
            entries.pop(channel_id, None)
        else:
            entries[channel_id] = value
        manifest = {**self.manifest, 'channels': entries}
        encoded = _manifest_bytes(manifest)
        self._stop(channel_id)
        try:
            atomic(self.path, encoded)
        except OSError:
            if original := self.manifest['channels'].get(channel_id):
                self._start(channel_id, original)
            raise RunnerError('无法更新本机飞书通道登记') from None
        self.manifest = manifest
        self.errors.pop(channel_id, None)
        if active := self.manifest['channels'].get(channel_id):
            self._start(channel_id, active, pairing_id=pairing_id)

    def _change_personal(self, channel_id, action, body, prior, *, pairing=None):
        if action == 'save':
            credentials = self._credentials(body, prior)
            workspace = body.get('workspace', prior.get('workspace') if prior else None)
            if not prior or 'workspace' in body:
                self._workspace(workspace)
            selected_name = _name(body['name']) if 'name' in body else prior.get('name') if prior else None
            pairing_id = pairing.id if pairing else None
            self._ensure_unique(credentials, channel_id, pairing_id=pairing_id)
            same_credentials = prior and all(prior.get(key) == credentials[key] for key in CREDENTIAL_KEYS)
            if pairing:
                verified = {'bot_open_id': pairing.bot_open_id, 'bot_name': pairing.bot_name}
            elif same_credentials:
                verified = {key: prior.get(key) for key in ('bot_open_id', 'bot_name')}
            else:
                verified = self._verification(credentials)
            fallback = verified.get('bot_name')
            name = selected_name or ((fallback or '本人飞书机器人')[:64]).strip()
            if not name or not name.isprintable():
                name = '本人飞书机器人'
            if credentials['app_secret'] in name:
                raise RunnerError('通道名称不可包含飞书凭据')
            same_binding = prior and all(prior.get(key) == credentials[key]
                                         for key in ('app_id', 'owner_open_id', 'chat_id'))
            origin = {key: prior[key] for key in ('origin_account', 'binding_application',
                                                  'auto_send_enabled', 'dry_run_outbox') if key in prior} if same_binding else {}
            start = prior['start_at'] if same_binding else now()
            config = dict(credentials, **verified, **origin, workspace=workspace, name=name,
                          enabled=prior['enabled'] if prior else True, start_at=start,
                          pairing_messages=_paired_messages(prior, pairing.match if pairing else None))
        elif action == 'remove':
            config = None
        else:
            if action == 'resume':
                self._workspace(prior['workspace'])
                self._ensure_unique(prior, channel_id)
            config = dict(prior, enabled=action == 'resume')
        self._persist(channel_id or 'channel-' + uuid4().hex, config,
                      pairing_id=pairing.id if pairing else None)

    def _start_pairing(self, body):
        if set(body) != {'action', 'name', 'credentials'}:
            raise RunnerError('飞书配对参数无效')
        _name(body['name'])
        credentials = body['credentials']
        if not isinstance(credentials, dict) or set(credentials) != {'app_id', 'app_secret'}:
            raise RunnerError('飞书配对仅需 App ID 和 App Secret')
        validate_application(credentials)
        for config in self.manifest['channels'].values():
            if _matches(credentials, config):
                raise RunnerError('该飞书应用已有通道，请直接修改原通道')
        return self.pairings.start(credentials, self.transport_factory(credentials))

    def _save_pairing(self, body):
        if set(body) != {'action', 'pairing_id', 'name', 'workspace'}:
            raise RunnerError('保存配对通道只接受名称和默认工作区')
        self._workspace(body['workspace'])
        _name(body['name'])
        with self.pairings.lock:
            pairing = self.pairings.claim(body['pairing_id'])
            if pairing is None:
                return self.state()
            match = pairing.match
            credentials = dict(pairing.credentials, owner_open_id=match['owner_open_id'], chat_id=match['chat_id'])
            self._change_personal(None, 'save', {
                'name': body['name'], 'workspace': body['workspace'], 'credentials': credentials,
            }, None, pairing=pairing)
            self.pairings.consume(pairing)
        return self.state()

    def configure(self, body):
        if not isinstance(body, dict):
            raise RunnerError('飞书通道参数无效')
        action, channel_id = body.get('action'), body.get('id')
        if action not in ('verify', 'save', 'pause', 'resume', 'remove', 'pair_start', 'pair_status', 'pair_cancel'):
            raise RunnerError('未知的飞书通道操作')
        if channel_id is not None and not isinstance(channel_id, str):
            raise RunnerError('飞书通道标识无效')
        with self.lock:
            if not self.available:
                if self.allowed and not self.error and not self.ready():
                    raise RunnerError('本机飞书通道正在初始化，请稍后重试')
                raise RunnerError(self.error or 'OneSteep 后台服务已按启动参数关闭飞书通道')
            if action == 'pair_start':
                return self._start_pairing(body)
            if action in ('pair_status', 'pair_cancel'):
                if set(body) != {'action', 'pairing_id'}:
                    raise RunnerError('飞书配对查询参数无效')
                return self.pairings.status(body['pairing_id'], cancel=action == 'pair_cancel')
            if action == 'save' and 'pairing_id' in body:
                return self._save_pairing(body)
            prior = self.manifest['channels'].get(channel_id)
            if (channel_id and not prior) or (not prior and action not in ('verify', 'save')):
                raise RunnerError('找不到已登记的飞书通道')
            if action == 'verify':
                credentials = self._credentials(body, prior)
                if workspace := body.get('workspace'):
                    self._workspace(workspace)
                self._ensure_unique(credentials, channel_id)
                return {'verified': True, 'bot_name': self._verification(credentials).get('bot_name')}
            self._change_personal(channel_id, action, body, prior)
            return self.state()
