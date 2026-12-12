"""以独立子进程运行飞书官方 SDK 长连接，密钥通过标准输入传递。"""
from datetime import datetime, timezone
from hmac import compare_digest
import json
import logging
import os
import re
import subprocess
import sys
from threading import Lock, Thread
from time import sleep

from ..feishu import stamp
from ..util import RunnerError


PAIR_FIELDS = ('app_id', 'app_secret', 'code', 'start_at', 'expires_at')
_TIMESTAMP_MS = re.compile(r'[0-9]{13}')


class ConnectionMarkers(logging.Handler):
    def emit(self, record):
        label = record.msg
        if isinstance(label, str) and label.startswith('connected to '):
            print('feishu-websocket: connected', file=sys.stderr, flush=True)
        elif isinstance(label, str) and label.startswith('disconnected to '):
            print('feishu-websocket: disconnected', file=sys.stderr, flush=True)


def spawn_pairing(config):
    """临时凭据只通过 stdin 进入配对子进程，不进入命令行。"""
    body = json.dumps({key: config[key] for key in PAIR_FIELDS}, ensure_ascii=False) + '\n'
    try:
        child = subprocess.Popen([sys.executable, '-B', '-m', 'runner.v2.feishu_event_worker', '--pair'],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, encoding='utf-8')
    except OSError:
        raise RunnerError('本机无法启动飞书配对监听') from None
    try:
        child.stdin.write(body)
        child.stdin.flush()
    except (OSError, ValueError):
        child.terminate()
        try:
            child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        finally:
            for pipe in (child.stdin, child.stdout, child.stderr):
                try:
                    pipe.close()
                except OSError:
                    pass
        raise RunnerError('本机无法启动飞书配对监听') from None
    return child


def _utc_now():
    return datetime.now(timezone.utc)


def _event_time(value):
    if type(value) in (str, int) and _TIMESTAMP_MS.fullmatch(str(value)):
        return stamp(value)
    return None


def _pairing_callback(config):
    from .feishu_materials import SAFE_ID
    from .feishu_openapi import APP_ID, CHAT_ID, OPEN_ID
    from .feishu_pairing import TTL, is_pairing_code

    if (set(config) != set(PAIR_FIELDS) or not isinstance(config['app_id'], str)
            or not APP_ID.fullmatch(config['app_id']) or not is_pairing_code(config['code'])):
        raise RunnerError('飞书配对参数无效')
    start, expires = stamp(config['start_at']), stamp(config['expires_at'])
    remaining = (expires - _utc_now()).total_seconds()
    if not 0 < (expires - start).total_seconds() <= TTL or not 0 < remaining <= TTL:
        raise RunnerError('飞书配对时限无效')

    challenge = config['code'].encode('ascii')
    claimed = False
    lock = Lock()

    def on_message(data):
        nonlocal claimed
        header, event = data.header, data.event
        if not (data.schema == '2.0' and header and header.app_id == config['app_id']
                and header.event_type == 'im.message.receive_v1' and event and event.message and event.sender):
            return
        message, sender = event.message, event.sender
        if not (message.chat_type == 'p2p' and message.message_type == 'text'
                and sender.sender_type == 'user' and sender.sender_id):
            return
        owner, chat = sender.sender_id.open_id, message.chat_id
        if not (isinstance(owner, str) and OPEN_ID.fullmatch(owner) and isinstance(chat, str)
                and CHAT_ID.fullmatch(chat) and isinstance(message.message_id, str)
                and message.message_id.startswith('om_') and SAFE_ID.fullmatch(message.message_id)):
            return
        created, sent = _event_time(message.create_time), _event_time(header.create_time)
        now = _utc_now()
        if not (created and sent and start <= created <= now and start <= sent <= now < expires):
            return
        if not isinstance(message.content, str) or not 0 < len(message.content) <= 1024:
            return
        try:
            content = json.loads(message.content)
            text = content.get('text') if isinstance(content, dict) else None
            if not isinstance(text, str) or not compare_digest(challenge, text.encode('utf-8')):
                return
        except (ValueError, RecursionError):
            return
        with lock:
            if claimed or _utc_now() >= expires:
                return
            claimed = True
            print(json.dumps(dict(app_id=config['app_id'], owner_open_id=owner, chat_id=chat,
                                  message_id=message.message_id)), flush=True)

    def expire():
        sleep(remaining)
        os._exit(0)

    Thread(target=expire, daemon=True).start()
    return on_message


def main(*, pairing=False):
    try:
        config = json.loads(sys.stdin.readline(4096))

        def parent_lifetime():
            os.read(sys.stdin.fileno(), 1)
            os._exit(0)

        Thread(target=parent_lifetime, daemon=True).start()
        import lark_oapi as lark
        from lark_oapi.core.log import logger
        from .feishu_openapi import app_secret

        # SDK 原始连接日志包含签名地址。只把连接状态传给父进程。
        logger.handlers[:] = [ConnectionMarkers()]
        logger.propagate = False

        def on_message(data):
            event, header = data.event, data.header
            message, sender = event.message, event.sender
            if (header.app_id == config['app_id'] and message.chat_type == 'p2p' and
                    message.chat_id == config['chat_id'] and sender.sender_type == 'user' and
                    sender.sender_id.open_id == config['owner_open_id']):
                print(lark.JSON.marshal(data), flush=True)

        handler = _pairing_callback(config) if pairing else on_message
        dispatcher = (lark.EventDispatcherHandler.builder('', '')
                      .register_p2_im_message_receive_v1(handler).build())
        client = lark.ws.Client(config['app_id'], app_secret(config), event_handler=dispatcher,
                                log_level=lark.LogLevel.INFO)
        print('[event] ready im.message.receive_v1', file=sys.stderr, flush=True)
        client.start()
    except Exception:
        print('飞书长连接无法启动或已断开', file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(pairing=sys.argv[1:] == ['--pair']))
