"""One-time import of workspace-owned and earlier local Feishu channel settings."""
from hashlib import sha256
import json
import os
from pathlib import Path
from stat import S_ISREG

from ..feishu import stamp
from ..util import RunnerError, atomic, canonical, now, process_lock, read_ready
from .feishu_binding import _identity, private_json
from .feishu_channels import FILE_NAME, MAX_FILE, _manifest_bytes, _matches, _name
from .feishu_openapi import app_secret
from .legacy_workspaces import read_legacy_routing

LEGACY_CHANNEL_PATH = '.agent/integrations/feishu-cli/runner/channel.json'
LEGACY_PERSONAL_FILE = 'feishu-personal-bot-credentials-v1.json'


def _source(path, limit):
    return json.loads(read_ready(path, limit))


def _optional(path, read, limit):
    if not path.exists() and not path.is_symlink():
        return None
    return read(path, limit)


def _read_secret(path):
    if path.resolve(strict=True) != path:
        raise ValueError('invalid secret path')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), encoding='utf-8') as stream:
        meta = os.fstat(stream.fileno())
        if (not S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077
                or meta.st_nlink != 1 or not 0 < meta.st_size <= 1024):
            raise ValueError('invalid secret permissions')
        return app_secret({'app_secret': stream.read(1025).strip()})


def _channel_id(config):
    identity = [config[key] for key in ('app_id', 'owner_open_id', 'chat_id')]
    return 'channel-' + sha256(canonical(identity).encode()).hexdigest()[:32]


def _record(config, registry):
    record = dict(config, workspace=registry.canonical_id(config.get('workspace')))
    _identity(record, require_workspace=False)
    if not isinstance(record['workspace'], str) or not record['workspace'].startswith('ws-'):
        record['workspace'] = None
    if type(record['enabled']) is not bool:
        raise ValueError('invalid enabled flag')
    stamp(record['start_at'])
    _name(record['name'])
    if record['app_secret'] in record['name']:
        record['name'] = '飞书助手'
    if isinstance(record.get('bot_name'), str):
        record['bot_name'] = record['bot_name'].replace(record['app_secret'], '〔已隐藏〕')
    return record


def _workspace_rows(root, preferences, registry):
    if root is None:
        return []
    path = root / LEGACY_CHANNEL_PATH
    config = _optional(path, _source, 65536)
    if config is None:
        return []
    rows = config.get('channels', [config])
    if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
        raise ValueError('invalid source channels')
    defaults = read_legacy_routing(root).get('accounts', {})
    entries = []
    for row in rows:
        if row.get('exclusive_chat_confirmed') is not True:
            continue
        account = row['account']
        application = row.get('application', 'runner' if account == 'work' else 'default')
        if (account not in {'work', 'personal'} or application not in {'runner', 'default'}
                or (application == 'runner' and account != 'work')):
            raise ValueError('invalid source account')
        app, owner, chat = row['expected_app_id'], row['owner_open_id'], row['chat_id']
        signature = [account, application, app, owner, chat]
        old_id = 'managed-' + sha256(canonical(signature).encode()).hexdigest()[:24]
        settings = preferences.get(old_id, {})
        if settings.get('removed'):
            continue
        settings_dir = root / '.agent/integrations/feishu-cli'
        secret_dir = root / '.agent/private/feishu-cli'
        if application == 'runner':
            settings_dir /= 'runner'
            secret_dir /= 'runner'
        account_config = _source(settings_dir / 'accounts.json', 65536)['accounts'][account]
        if account_config.get('appId') != app or account_config.get('brand', 'feishu') != 'feishu':
            raise ValueError('invalid source application')
        secret = _read_secret(secret_dir / f'{account}.app-secret')
        name = settings.get('name') or row.get('display_name') or row.get('bot_name') or '飞书助手'
        record = dict(app_id=app, app_secret=secret, owner_open_id=owner, chat_id=chat, name=name,
                      origin_account=account, binding_application=application,
                      enabled=settings.get('enabled', row.get('enabled') is True),
                      workspace=settings.get('workspace', row.get('workspace', defaults.get(account))),
                      start_at=row.get('start_at') or now(), bot_name=row.get('bot_name'),
                      pairing_messages=settings.get('pairing_messages', []),
                      auto_send_enabled=row.get('auto_send_enabled') is True,
                      dry_run_outbox=row.get('dry_run_outbox', True) is not False)
        if row.get('bot_open_id'):
            record['bot_open_id'] = row['bot_open_id']
        entries.append(_record(record, registry))
    return entries


def migrate_feishu_channels(store, registry, *, legacy_root=None):
    """Atomically import once without opening an external connection."""
    path = store.data_dir / FILE_NAME
    try:
        with process_lock(store.data_dir / 'feishu-channel-migration.lock'):
            previous = _optional(path, private_json, MAX_FILE)
            if isinstance(previous, dict) and previous.get('version') == 2:
                return False
            if previous is None:
                previous = {'channels': {}, 'managed': {}, 'version': 1}
            if previous.get('version') != 1:
                raise ValueError('unknown source catalog')
            channels = {key: _record(config, registry) for key, config in previous['channels'].items()}
            source = _optional(store.data_dir / LEGACY_PERSONAL_FILE, private_json, 16384)
            extra = _workspace_rows(Path(legacy_root).resolve() if legacy_root else None,
                                    previous.get('managed', {}), registry)
            if source is not None:
                source = dict(source, name=source.get('name') or (source.get('bot_name') or '飞书机器人')[:64])
                extra.insert(0, _record(source, registry))
            for row in extra:
                if not any(_matches(row, existing) for existing in channels.values()):
                    channels[_channel_id(row)] = row
            atomic(path, _manifest_bytes({'version': 2, 'channels': channels}))
            return True
    except (OSError, AttributeError, KeyError, TypeError, ValueError, RunnerError) as exc:
        raise RunnerError('无法迁移旧飞书通道，请核对本机凭据和配置后重试') from exc
