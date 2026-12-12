"""Credentials and official transport for App-owned Feishu channels."""
from hashlib import sha256
import json
import os
import re
from stat import S_ISREG
import subprocess
import sys

from ..util import RunnerError, canonical
from .feishu_gateway import FeishuGateway
from .feishu_openapi import APP_ID, CHAT_ID, OPEN_ID

CREDENTIAL_KEYS = ('app_id', 'app_secret', 'owner_open_id', 'chat_id')


def spawn_sdk(config):
    child = subprocess.Popen([sys.executable, '-B', '-m', 'runner.v2.feishu_event_worker'], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8')
    try:
        fields = ('app_id', 'owner_open_id', 'chat_id', 'app_secret')
        child.stdin.write(canonical({key: config[key] for key in fields}) + '\n')
        child.stdin.flush()
    except OSError:
        child.terminate()
        child.wait(timeout=2)
        for pipe in (child.stdin, child.stdout, child.stderr):
            pipe.close()
        raise RunnerError('本机无法启动飞书长连接') from None
    return child


def _account(config):
    binding = [config[key] for key in ('app_id', 'owner_open_id', 'chat_id')]
    return config.get('origin_account') or 'bot-' + sha256(canonical(binding).encode()).hexdigest()[:24]


def validate_application(config):
    if not isinstance(config.get('app_id'), str) or not APP_ID.fullmatch(config['app_id']):
        raise RunnerError('请输入有效的飞书 App ID')
    if not isinstance(config.get('app_secret'), str) or not re.fullmatch(r'[!-~]{8,256}', config['app_secret']):
        raise RunnerError('请输入飞书 App Secret')


def _identity(config, *, require_workspace=True):
    validate_application(config)
    for key, pattern, label in (('chat_id', CHAT_ID, '单聊 ID'), ('owner_open_id', OPEN_ID, '本人 Open ID')):
        if not isinstance(config.get(key), str) or not pattern.fullmatch(config[key]):
            raise RunnerError(f'请输入有效的飞书{label}')
    if require_workspace and (not isinstance(config.get('workspace'), str) or not config['workspace']):
        raise RunnerError('请选择默认任务工作区')


def private_json(path, limit):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), encoding='utf-8') as file:
        info = os.fstat(file.fileno())
        if (not S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                or info.st_nlink != 1 or info.st_size > limit):
            raise RunnerError('飞书本机配置权限无效')
        return json.loads(file.read(limit + 1))


def personal_gateway(store, config, *, can_run, wake, transport_factory, process_factory, transport=None):
    gateway_config = {key: config[key] for key in ('owner_open_id', 'chat_id', 'workspace', 'start_at')}
    gateway_config.update(account=_account(config), application=config.get('binding_application', 'official'),
                          expected_app_id=config['app_id'],
                          display_name=config.get('name') or config.get('bot_name') or '本人飞书机器人',
                          pairing_messages=config.get('pairing_messages', []),
                          official_sdk=True, auto_send_enabled=config.get('auto_send_enabled', True),
                          dry_run_outbox=config.get('dry_run_outbox', False))
    return FeishuGateway(store, gateway_config, transport=transport or transport_factory(config),
                         process_factory=lambda: process_factory(config), can_run=can_run, wake=wake)
