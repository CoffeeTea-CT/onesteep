"""独立工作区的飞书绑定、事件和送达使用全隔离的模拟开放平台。"""
import asyncio
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

from runner.server import App
from runner.store import Store
from runner.sync import device_identity
from runner.util import RunnerError
from runner.v2.feishu_channels import FILE_NAME
from runner.v2 import feishu_event_worker
from runner.v2.feishu_openapi import DOMAIN, MESSAGES, TOKEN_API, FeishuOpenAPI
from runner.v2.workspace_files import protected


APP = 'cli_fixture1234'
CHAT = 'oc_fixture1234'
OWNER = 'ou_fixture1234'
SECRET = 'fixture-only-secret'
PATH = '/api/v2/feishu/channels'


def event(mid, text, *, sender=OWNER, chat=CHAT, chat_type='p2p', app=APP, parent=None, age=0):
    return dict(header=dict(app_id=app), event=dict(
        sender=dict(sender_type='user', sender_id=dict(open_id=sender)),
        message=dict(message_id=mid, content=json.dumps(dict(text=text)), message_type='text',
                     chat_id=chat, chat_type=chat_type, parent_id=parent,
                     create_time=(datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat())))


class Stream:
    def __init__(self):
        self.queue = Queue()

    def __iter__(self):
        return iter(self.queue.get, None)

    def close(self):
        self.queue.put(None)


class SDKProcess:
    def __init__(self):
        self.stdin = io.StringIO()
        self.stdout, self.stderr = Stream(), Stream()
        self.stderr.queue.put('[event] ready im.message.receive_v1')
        self.stderr.queue.put('feishu-websocket: connected')
        self.exited = False

    def emit(self, payload):
        self.stdout.queue.put(json.dumps(payload))

    def poll(self):
        return 0 if self.exited else None

    def terminate(self):
        self.exited = True
        self.stdout.close()
        self.stderr.close()

    def wait(self, timeout=None):
        return 0


class Platform:
    def __init__(self):
        self.chat_mode = 'p2p'
        self.history = [self.history_message(event('om_setup', '绑定前的身份校验消息', age=120))]
        self.replies = []
        self.sdk_processes = []
        self.token_requests = 0

    @staticmethod
    def history_message(payload):
        info = payload['event']
        return {**info['message'], 'sender': dict(id=info['sender']['sender_id']['open_id'], sender_type='user')}

    def open(self, request, timeout):
        url = urlsplit(request.full_url)
        assert url.scheme + '://' + url.netloc == DOMAIN and timeout == 8
        if url.path == TOKEN_API:
            assert json.loads(request.data) == dict(app_id=APP, app_secret=SECRET)
            self.token_requests += 1
            data = dict(tenant_access_token='t-fixture-token', expire=7200)
        else:
            assert request.get_header('Authorization') == 'Bearer t-fixture-token'
            if url.path == '/open-apis/bot/v3/info':
                data = dict(bot=dict(app_name='我的测试机器人', open_id='ou_botfixture1234', activate_status=2))
            elif url.path == '/open-apis/im/v1/chats/' + CHAT:
                data = dict(data=dict(chat_mode=self.chat_mode))
            elif url.path == MESSAGES:
                assert parse_qs(url.query)['container_id'] == [CHAT]
                data = dict(data=dict(items=list(self.history), has_more=False))
            elif url.path.endswith('/reply'):
                body = json.loads(request.data)
                mid = f'om_reply{len(self.replies) + 1}'
                self.replies.append((mid, url.path, body))
                data = dict(data=dict(message_id=mid, chat_id=CHAT))
            else:
                raise AssertionError(url.path)
        return io.BytesIO(json.dumps(dict(code=0, **data)).encode())

    def spawn(self, config):
        assert config['app_id'] == APP and config['chat_id'] == CHAT
        assert all(process.exited for process in self.sdk_processes)
        process = SDKProcess()
        self.sdk_processes.append(process)
        return process


class PersonalFeishuTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.data = self.base / 'runner'
        root = self.base / 'standalone'
        root.mkdir()
        project = self.base / '普通工作区'
        project.mkdir()
        store = Store(self.data, device_identity(self.data, 'personal-robot-test'), root)
        self.addCleanup(store.db.close)
        self.app = App(store, Mock(), Mock(executable=None), self.base)
        self.app.v2.migrate_legacy_tasks()
        self.platform = Platform()
        self.manager = self.app.feishu_channels
        self.manager.can_run = lambda: True
        self.manager.transport_factory = lambda config: FeishuOpenAPI(config, opener=self.platform)
        self.manager.process_factory = self.platform.spawn
        self.addCleanup(self.manager.close)
        self.project = self.app.direct.registry.bind(str(project))['id']
        self.form = dict(action='save', app_id=APP, app_secret=SECRET, owner_open_id=OWNER, chat_id=CHAT,
                         workspace=self.project)
        mocked_agents = patch('runner.v2.local_workflow.discover_agents', return_value=[
            dict(id='codex', available=True, background=True)])
        mocked_agents.start()
        self.addCleanup(mocked_agents.stop)

    def summary(self):
        return next(iter(self.manager.state()['channels']), {})

    def action(self, action):
        return self.app.v2_post(PATH, dict(action=action, id=self.summary()['id']))

    def wait_for(self, condition, seconds=8):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if value := condition():
                return value
            time.sleep(0.05)
        self.fail(f'飞书夹具未完成预期阶段，状态 {self.app.v2_get(urlsplit(PATH))}')

    def test_binding_verifies_owner_chat_type_workspace_and_never_echoes_secret(self):
        with self.assertRaisesRegex(RunnerError, '工作区'):
            self.app.v2_post(PATH, {**self.form, 'workspace': 'pm'})
        self.assertEqual(self.platform.token_requests, 0)
        self.platform.chat_mode = 'group'
        with self.assertRaisesRegex(RunnerError, '单聊'):
            self.app.v2_post(PATH, self.form)
        self.platform.chat_mode = 'p2p'
        with self.assertRaisesRegex(RunnerError, '本人 Open ID'):
            self.app.v2_post(PATH, {**self.form, 'owner_open_id': 'ou_other1234'})
        self.assertEqual(json.loads((self.data / FILE_NAME).read_bytes())['channels'], {})
        self.assertFalse(self.platform.replies)
        self.assertFalse(self.platform.sdk_processes)
        configured = self.app.v2_post(PATH, self.form)['channels'][0]
        self.assertTrue(configured['enabled'])
        self.assertEqual(configured['bot_name'], '我的测试机器人')
        path = self.data / FILE_NAME
        self.assertTrue(protected(path))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(path.read_text())['channels'][configured['id']]['app_secret'], SECRET)
        self.assertNotIn(SECRET, json.dumps(configured))
        self.assertNotIn(SECRET, json.dumps(self.app.v2_get(urlsplit(PATH))))
        self.assertFalse(self.action('pause')['channels'][0]['enabled'])
        self.assertEqual(self.action('remove')['channels'], [])
        self.assertEqual(json.loads(path.read_text())['channels'], {})

    def test_realtime_and_backfill_dedupe_answer_and_result_return_to_origin(self):
        configured = self.app.v2_post(PATH, self.form)['channels'][0]
        self.wait_for(lambda: self.summary().get('connected'))
        store = self.app.v2
        process = self.platform.sdk_processes[0]
        accepted = event('om_first', '帮我检查那个目录方案并给出一份摘要（/pm）')
        for row in [event('om_group', '群消息', chat_type='group'), event('om_sender', '他人单聊', sender='ou_other1234'),
                    event('om_chat', '其他会话', chat='oc_other1234'), event('om_app', '其他应用', app='cli_different1234'),
                    accepted, accepted]:
            process.emit(row)
        self.platform.history.append(self.platform.history_message(accepted))
        task = self.wait_for(lambda: next(iter(store.list_tasks()), None))
        task_id = task['id']
        self.assertEqual((task['workspace'], task['origin_account'], task['origin_chat_id']),
                         (self.project, configured['account'], CHAT))

        def rows(sql):
            with store.lock:
                return store._rows(sql)

        self.assertEqual(rows('SELECT message_id FROM v2_messages'), [dict(message_id='om_first')])
        self.wait_for(lambda: store.get_task_detail(task_id)['status'] == 'material_ready')
        question = store.ask_question(task_id, prompt_text='请确认用生产环境还是测试环境？')
        question_mid = self.wait_for(lambda: next((q['feishu_message_id'] for q in store.get_task_detail(task_id)['questions']
                                                   if q['id'] == question['id']), None))
        process.emit(event('om_answer', '测试环境', parent=question_mid))
        self.wait_for(lambda: rows("SELECT 1 FROM v2_questions WHERE status='answered'"))
        store._task_feishu_reply(store._task(task_id), 'result', '模拟结果。', 'test-result')
        self.wait_for(lambda: store.get_task_detail(task_id)['status'] == 'delivered')
        self.assertEqual({msg['linked_task_id'] for msg in rows('SELECT linked_task_id FROM v2_messages')}, {task_id})
        self.assertTrue(self.platform.replies)
        self.assertEqual({path for _, path, _ in self.platform.replies}, {f'{MESSAGES}/om_first/reply'})
        ids = [body['uuid'] for _, _, body in self.platform.replies]
        self.assertEqual(len(ids), len(set(ids)))

        self.assertFalse(self.action('pause')['channels'][0]['enabled'])
        self.assertTrue(process.exited)
        self.assertTrue(self.action('resume')['channels'][0]['enabled'])
        self.wait_for(lambda: len(self.platform.sdk_processes) == 2 and self.summary().get('connected'))
        self.app.feishu_channels.start()
        self.assertEqual(len(self.platform.sdk_processes), 2)
        self.assertEqual(len(store.list_tasks()), 1)
        self.assertEqual(len(rows('SELECT message_id FROM v2_messages')), 2)

        self.manager.close()
        restarted = App(store.s, Mock(), Mock(executable=None), self.base)
        restored = restarted.feishu_channels
        self.addCleanup(restored.close)
        restored.can_run = lambda: True
        restored.transport_factory = self.manager.transport_factory
        restored.process_factory = self.platform.spawn
        restarted.feishu_channels.start()
        self.wait_for(lambda: len(self.platform.sdk_processes) == 3 and restored.state()['channels'][0]['connected'])
        self.assertEqual(restored.state()['channels'][0]['account'], configured['account'])
        self.assertEqual(len(store.list_tasks()), 1)

    def test_official_sdk_dispatcher_filters_before_serializing_and_redacts_connection_url(self):
        from lark_oapi.core.log import logger
        from lark_oapi.ws import client as sdk

        def endpoint(instance):
            self.assertEqual((instance._app_id, instance._app_secret), (APP, SECRET))
            return f'wss://fixture.invalid/?device_id=123&service_id=456&signature={SECRET}'

        async def receive(instance):
            for payload in (event('om_ok', '本人消息'), event('om_no', '群消息', chat_type='group')):
                payload['schema'] = '2.0'
                payload['header'].update(event_type='im.message.receive_v1')
                instance._event_handler._do_without_validation(json.dumps(payload).encode())
            await instance._disconnect()

        async def select():
            await asyncio.sleep(0)

        output, errors = io.StringIO(), io.StringIO()
        config = io.StringIO(json.dumps({**self.form, 'app_secret': SECRET}) + '\n')
        old_handlers, old_propagate, old_level = list(logger.handlers), logger.propagate, logger.level
        loop = asyncio.new_event_loop()
        try:
            with (redirect_stdout(output), redirect_stderr(errors), patch('sys.stdin', config),
                  patch.object(sdk, 'loop', loop), patch.object(sdk, '_select', select),
                  patch.object(sdk.Client, '_get_conn_url', endpoint), patch.object(sdk.Client, '_receive_message_loop', receive),
                  patch.object(sdk.Client, '_ping_loop', AsyncMock()),
                  patch.object(sdk.websockets, 'connect', AsyncMock(return_value=Mock(close=AsyncMock()))),
                  patch.object(feishu_event_worker, 'Thread')):
                self.assertEqual(feishu_event_worker.main(), 0)
        finally:
            logger.handlers[:], logger.propagate = old_handlers, old_propagate
            logger.setLevel(old_level)
            loop.close()
        self.assertEqual(json.loads(output.getvalue())['event']['message']['message_id'], 'om_ok')
        self.assertIn('feishu-websocket: connected', errors.getvalue())
        self.assertIn('feishu-websocket: disconnected', errors.getvalue())
        self.assertNotIn(SECRET, errors.getvalue())
