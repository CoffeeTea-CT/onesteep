"""Several independent channel consumers running against isolated Feishu fixtures."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch

from runner.server import App
from runner.store import Store
from runner.sync import device_identity
from runner.util import RunnerError
from runner.v2.feishu_channels import FILE_NAME
from runner.v2.feishu_openapi import MESSAGES, TOKEN_API, FeishuOpenAPI
from runner.v2.workspace_api import workspace_bind, workspace_unbind
from runner.v2.workspace_files import protected

from test_personal_feishu import (APP, CHAT, OWNER, SECRET, Platform as OfflineOpenAPI,
                                  SDKProcess, Stream, event)


def binding(name):
    return dict(app_id='cli_' + name + 'fixture', chat_id='oc_' + name + 'fixture',
                owner_open_id='ou_' + name + 'ownerfixture', app_secret=f'fixture-{name}-private-secret')


class Platform:
    def __init__(self):
        self.verified = []
        self.processes = []
        self.sends = []
        self.pairing_reads = []
        self.pairing_processes = []

    def transport(self, config):
        def request(args, **_):
            if args[:3] == ['api', 'GET', MESSAGES]:
                return {'data': {'items': [], 'has_more': False}}
            if args[:2] == ['im', '+messages-reply']:
                self.sends.append((config['chat_id'], args[args.index('--message-id') + 1]))
                return {'data': {'message_id': f'om_reply{len(self.sends)}', 'chat_id': config['chat_id']}}
            raise AssertionError('Unexpected mock Feishu operation')

        def verify():
            self.verified.append(config['app_id'])
            return {'bot_name': '核验过的机器人', 'bot_open_id': 'ou_fixturebot'}

        def bot():
            self.pairing_reads.append(('bot', config['app_id']))
            return {'bot_name': '核验过的机器人', 'bot_open_id': 'ou_fixturebot'}

        def chat(chat_id, user, expected_bot):
            self.pairing_reads.append(('chat', chat_id, user, expected_bot))

        return Mock(side_effect=request, verify=Mock(side_effect=verify), verify_bot=Mock(side_effect=bot),
                    verify_pairing_chat=Mock(side_effect=chat))

    def spawn(self, config):
        assert all(process.exited or (prior['app_id'] != config['app_id'] and prior['chat_id'] != config['chat_id'])
                   for prior, process in self.processes)
        assert all(child.exited or pair['app_id'] != config['app_id'] for pair, child in self.pairing_processes)
        process = SDKProcess()
        self.processes.append((config, process))
        return process

    def current(self, config):
        return next((process for prior, process in reversed(self.processes)
                     if prior['app_id'] == config['app_id'] and not process.exited), None)

    def spawn_pairing(self, config):
        assert self.current(config) is None
        assert all(child.exited or pair['app_id'] != config['app_id'] for pair, child in self.pairing_processes)
        process = SDKProcess()
        self.pairing_processes.append((config, process))
        return process


class FeishuChannelsTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root, self.data = self.base / 'root', self.base / 'data'
        self.root.mkdir()
        self.project_a, self.project_b = self.base / '项目A', self.base / '项目B'
        self.project_a.mkdir()
        self.project_b.mkdir()
        self.store = Store(self.data, device_identity(self.data, 'channels-fixture'), self.root)
        self.addCleanup(self.store.db.close)
        self.platform = Platform()
        self.app = self.reopen()
        self.manager = self.app.feishu_channels
        self.a = self.app.direct.registry.bind(str(self.project_a))['id']
        self.b = self.app.direct.registry.bind(str(self.project_b))['id']
        agents = patch('runner.v2.local_workflow.discover_agents',
                       return_value=[{'id': 'codex', 'available': True, 'background': True}])
        agents.start()
        self.addCleanup(agents.stop)

    def reopen(self):
        app = App(self.store, Mock(), Mock(executable=None), self.base)
        app.v2.migrate_legacy_tasks()
        manager = app.feishu_channels
        manager.can_run = lambda: True
        manager.transport_factory = self.platform.transport
        manager.process_factory = self.platform.spawn
        manager.pairings.process_factory = self.platform.spawn_pairing
        self.addCleanup(manager.close)
        return app

    def wait_for(self, check, *, timeout=7):
        until = monotonic() + timeout
        while monotonic() < until:
            if value := check():
                return value
            sleep(.025)
        self.fail('Feishu channel fixture did not reach the expected status')

    @staticmethod
    def rows(manager):
        return {row['id']: row for row in manager.state()['channels']}

    def send_fixture(self, config, mid, text):
        self.wait_for(lambda: self.platform.current(config)).emit(event(
            mid, text, app=config['app_id'], chat=config['chat_id'], sender=config['owner_open_id']))

    @staticmethod
    def begin_pairing(manager, config):
        return manager.configure(dict(action='pair_start', name='配对通道',
                                      credentials={key: config[key] for key in ('app_id', 'app_secret')}))

    @staticmethod
    def pair_event(config, mid):
        return {key: config[key] for key in ('app_id', 'owner_open_id', 'chat_id')} | {'message_id': mid}

    def finish_pairing(self, manager, config, start, mid, workspace):
        self.platform.pairing_processes[-1][1].emit(self.pair_event(config, mid))
        status = {'action': 'pair_status', 'pairing_id': start['pairing_id']}
        self.wait_for(lambda: manager.configure(status)['status'] == 'matched')
        payload = dict(action='save', pairing_id=start['pairing_id'], name='完成配对', workspace=workspace)
        return manager.configure(payload), payload

    def test_openapi_pairing_checks_only_the_specific_bot_and_chat(self):
        platform = OfflineOpenAPI()
        calls = []

        def capture(request, timeout):
            calls.append((request.method, request.full_url.split('open.feishu.cn', 1)[-1]))
            if request.full_url.endswith('/im/v1/chats/' + CHAT) or '/im/v1/messages' not in request.full_url:
                return platform.open(request, timeout)
            raise AssertionError('A pairing test must never fetch history or send a message')

        api = FeishuOpenAPI(dict(app_id=APP, app_secret=SECRET), opener=Mock(open=capture))
        bot = api.verify_bot()
        api.verify_pairing_chat(CHAT, OWNER, bot['bot_open_id'])
        self.assertEqual(calls, [('POST', TOKEN_API), ('GET', '/open-apis/bot/v3/info'),
                                 ('GET', '/open-apis/im/v1/chats/' + CHAT)])
        self.assertFalse(platform.replies)
        platform.chat_mode = 'group'
        with self.assertRaises(RunnerError):
            api.verify_pairing_chat(CHAT, OWNER, bot['bot_open_id'])

    def test_pairing_uses_server_identity_once_and_suppresses_exact_event_on_restart(self):
        config = binding('paired')
        first = self.begin_pairing(self.manager, config)
        self.assertRegex(first['code'], r'^CT-[0-9A-HJKMNP-TV-Z]{16}$')
        self.assertEqual(first['status'], 'waiting')
        self.assertGreater(datetime.fromisoformat(first['expires_at']), datetime.now(timezone.utc))
        self.assertEqual(self.platform.pairing_reads, [('bot', config['app_id'])])
        self.assertFalse(self.platform.processes)
        self.assertEqual((self.app.v2.list_tasks(), self.platform.sends), ([], []))
        with self.assertRaisesRegex(RunnerError, '进行的配对'):
            self.begin_pairing(self.manager, config)
        with self.assertRaisesRegex(RunnerError, '配对码'):
            self.manager.configure(dict(action='save', pairing_id=first['pairing_id'], name='等待', workspace=self.a))
        with self.assertRaisesRegex(RunnerError, '正在配对'):
            self.manager.configure(dict(action='save', name='冲突', workspace=self.a, credentials=config))
        status = dict(action='pair_status', pairing_id=first['pairing_id'])
        listener = self.platform.pairing_processes[0][1]
        listener.emit(self.pair_event(dict(config, app_id=APP), 'om_wrong'))
        self.assertEqual(self.manager.configure(status)['status'], 'waiting')
        saved, payload = self.finish_pairing(self.manager, config, first, 'om_pair_current', self.a)
        self.assertTrue(listener.exited)
        self.assertEqual(self.platform.verified, [])
        self.assertEqual(self.platform.pairing_reads, [
            ('bot', config['app_id']), ('chat', config['chat_id'], config['owner_open_id'], 'ou_fixturebot'),
        ])
        public = json.dumps(self.manager.configure(status))
        self.assertNotIn(first['code'], public)
        self.assertNotIn(config['app_secret'], public)
        self.assertNotIn(config['owner_open_id'], public)
        self.assertNotIn(config['chat_id'], public)
        self.assertEqual(len(saved['channels']), 1)
        channel_id = saved['channels'][0]['id']
        self.assertEqual(self.manager.configure(payload)['channels'][0]['id'], channel_id)
        self.assertEqual(len(self.manager.state()['channels']), 1)
        self.assertEqual(len(self.platform.pairing_processes), 1)
        self.assertNotIn(first['code'], (self.data / FILE_NAME).read_text())
        self.assertEqual(self.app.v2.list_tasks(), [])

        gateway = self.manager.workers[channel_id][0]
        replay = event('om_pair_current', first['code'], app=config['app_id'], chat=config['chat_id'],
                       sender=config['owner_open_id'])
        self.assertFalse(gateway.linker.record(replay))
        self.assertEqual((self.app.v2.list_tasks(), self.platform.sends), ([], []))
        self.manager.close()
        restored = self.reopen()
        restored.feishu_channels.start()
        gateway = restored.feishu_channels.workers[channel_id][0]
        self.assertFalse(gateway.linker.record(replay))
        self.assertFalse(gateway.linker.record(dict(replay['event']['message'], sender={
            'id': config['owner_open_id'], 'sender_type': 'user',
        }), history=True))
        self.assertEqual((restored.v2.list_tasks(), self.platform.sends), ([], []))
        daily = event('om_regular', first['code'], app=config['app_id'], chat=config['chat_id'],
                      sender=config['owner_open_id'])
        self.assertTrue(gateway.linker.record(daily))

    def test_pairing_expiry_cancellation_and_failed_ready_release_the_child(self):
        config = binding('cancel')
        first = self.begin_pairing(self.manager, config)
        status = self.manager.configure(dict(action='pair_cancel', pairing_id=first['pairing_id']))
        self.assertEqual(status['status'], 'expired')
        self.assertTrue(self.platform.pairing_processes[-1][1].exited)

        self.manager.pairings.ttl = 0.20
        first = self.begin_pairing(self.manager, config)
        child = self.platform.pairing_processes[-1][1]
        self.wait_for(lambda: child.exited)
        self.assertEqual(self.manager.configure(dict(action='pair_status', pairing_id=first['pairing_id']))['status'],
                         'expired')
        self.manager.pairings.ttl = 300

        def offline(values):
            process = SDKProcess()
            process.stderr = Stream()
            self.platform.pairing_processes.append((values, process))
            return process

        self.manager.pairings.process_factory = offline
        with patch('runner.v2.feishu_pairing.READY_TIMEOUT', .05):
            with self.assertRaisesRegex(RunnerError, '长连接尚未就绪'):
                self.begin_pairing(self.manager, config)
        self.wait_for(lambda: self.platform.pairing_processes[-1][1].exited)
        self.assertFalse(self.manager.state()['channels'])
        self.assertFalse(self.platform.sends)
        self.assertEqual(json.loads((self.data / FILE_NAME).read_bytes())['channels'], {})

    def test_pairing_disconnect_reports_failure_and_shutdown_clears_waiting_session(self):
        config = binding('disconnect')
        start = self.begin_pairing(self.manager, config)
        child = self.platform.pairing_processes[-1][1]
        child.stderr.queue.put('feishu-websocket: disconnected')
        pending = dict(action='pair_status', pairing_id=start['pairing_id'])
        failure = self.wait_for(lambda: state if (state := self.manager.configure(pending))['status'] == 'failed' else None)
        self.assertTrue(child.exited)
        self.assertIn('重新', failure['last_error'])
        self.assertNotIn('code', failure)
        renewed = self.begin_pairing(self.manager, config)
        child = self.platform.pairing_processes[-1][1]
        self.manager.close()
        self.assertTrue(child.exited)
        session = self.manager.pairings.sessions[renewed['pairing_id']]
        self.assertEqual((session.status, session.credentials, session.match), ('expired', None, None))

    def test_channel_cannot_verify_before_bootstrap(self):
        config = binding('bootstrap')
        self.app.bootstrap_ready = False
        self.assertFalse(self.manager.state()['available'])
        with self.assertRaisesRegex(RunnerError, '初始化'):
            self.manager.configure(dict(action='verify', credentials=config))
        with self.assertRaisesRegex(RunnerError, '初始化'):
            self.manager.configure(dict(action='save', workspace=self.a, **config))
        self.assertEqual(self.platform.verified, [])
        self.assertEqual(self.platform.processes, [])
        self.assertEqual(json.loads((self.data / FILE_NAME).read_bytes())['channels'], {})

    def test_multiple_channels_verify_without_send_and_route_independently(self):
        a, b = binding('first'), binding('second')
        self.assertEqual(self.manager.configure(dict(action='verify', credentials=a)),
                         {'verified': True, 'bot_name': '核验过的机器人'})
        self.assertEqual(self.platform.verified, [a['app_id']])
        self.assertEqual((self.platform.processes, self.platform.sends), ([], []))
        first = self.manager.configure(dict(action='save', name='一号通道', workspace=self.a,
                                            credentials=a))['channels'][0]
        self.assertEqual(self.platform.verified, [a['app_id']])
        next_state = self.manager.configure(dict(action='save', name='二号通道', workspace=self.b, credentials=b))
        second = next(row for row in next_state['channels'] if row['id'] != first['id'])
        self.assertEqual(self.platform.verified, [a['app_id'], b['app_id']])
        self.wait_for(lambda: all(row['connected'] for row in self.rows(self.manager).values()))
        self.send_fixture(a, 'om_first_fixture', '请帮我整理本轮一号工作区的说明')
        self.send_fixture(b, 'om_second_fixture', '请帮我整理本轮二号工作区的说明')
        tasks = self.wait_for(lambda: (rows if len(rows := self.app.v2.list_tasks()) == 2 else None))
        self.assertEqual({(task['origin_account'], task['origin_chat_id'], task['workspace']) for task in tasks}, {
            (first['account'], a['chat_id'], self.a), (second['account'], b['chat_id'], self.b),
        })
        origins = {(a['chat_id'], 'om_first_fixture'), (b['chat_id'], 'om_second_fixture')}
        for task in tasks:
            self.app.v2._task_feishu_reply(self.app.v2._task(task['id']), 'result', '隔离验收结果', 'result-fixture')
        self.wait_for(lambda: origins <= set(self.platform.sends))
        self.assertEqual(set(self.platform.sends), origins)

        old_process = self.platform.current(a)
        self.manager.configure(dict(action='save', id=first['id'], name='改名', workspace=self.b))
        self.wait_for(lambda: self.platform.current(a) is not None and self.platform.current(a) is not old_process)
        self.assertTrue(old_process.exited)
        self.assertEqual(self.platform.verified, [a['app_id'], b['app_id']])
        updated = self.rows(self.manager)[first['id']]
        self.assertEqual((updated['account'], updated['workspace'], updated['name']), (first['account'], self.b, '改名'))
        self.send_fixture(a, 'om_third_fixture', '新任务：请整理改默认区之后的核对清单')
        tasks = self.wait_for(lambda: (rows if len(rows := self.app.v2.list_tasks()) == 3 else None))
        self.assertEqual({task['workspace'] for task in tasks if task['origin_chat_id'] == a['chat_id']},
                         {self.a, self.b})
        self.assertNotIn(a['app_secret'], json.dumps(self.manager.state()))
        path = self.data / FILE_NAME
        self.assertTrue(protected(path))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.manager.close()
        reopened = self.reopen().feishu_channels
        reopened.start()
        self.wait_for(lambda: all(row['connected'] for row in self.rows(reopened).values()))
        self.assertEqual({row['id']: row['account'] for row in self.rows(reopened).values()},
                         {first['id']: first['account'], second['id']: second['account']})

    def test_duplicates_and_failed_reconfiguration_do_not_replace_existing_consumers(self):
        config = binding('duplicate')
        row = self.manager.configure(dict(action='save', workspace=self.a, credentials=config))['channels'][0]
        active = self.wait_for(lambda: self.platform.current(config))
        other = binding('other')
        for collision in (dict(other, app_id=config['app_id']), dict(other, chat_id=config['chat_id'])):
            with self.subTest(identity=collision['app_id']), self.assertRaisesRegex(RunnerError, '接管'):
                self.manager.configure(dict(action='save', workspace=self.b, credentials=collision))
        self.assertIs(self.platform.current(config), active)
        docket = (self.data / FILE_NAME).read_bytes()
        with patch('runner.v2.feishu_channels.atomic', side_effect=OSError('synthetic write failure')):
            with self.assertRaisesRegex(RunnerError, '无法更新'):
                self.manager.configure(dict(action='save', id=row['id'], workspace=self.b))
        self.assertTrue(active.exited)
        self.wait_for(lambda: self.platform.current(config))
        self.assertEqual(self.rows(self.manager)[row['id']]['workspace'], self.a)
        self.assertEqual((self.data / FILE_NAME).read_bytes(), docket)

    def test_workspace_unbind_stops_connection_then_same_binding_resumes(self):
        config = binding('standalone')
        row = self.manager.configure(dict(action='save', workspace=self.a, credentials=config))['channels'][0]
        child = self.wait_for(lambda: self.platform.current(config))
        self.wait_for(lambda: self.rows(self.manager)[row['id']]['connected'])
        workspace_unbind(self.app, {'id': self.a})
        blocked = self.rows(self.manager)[row['id']]
        self.assertEqual((blocked['enabled'], blocked['connected'], blocked['status']),
                         (True, False, 'workspace_unavailable'))
        self.wait_for(lambda: child.exited)
        child.emit(event('om_after_unbind', '这条模拟消息不会进入已解绑工作区', app=config['app_id'],
                         chat=config['chat_id'], sender=config['owner_open_id']))
        self.assertEqual(self.app.v2.list_tasks(), [])
        rebound = workspace_bind(self.app, {'path': str(self.project_a)})
        self.assertIn(self.a, {entry['id'] for entry in rebound['workspaces']})
        self.wait_for(lambda: self.rows(self.manager)[row['id']]['connected'])
        self.assertIsNot(self.platform.current(config), child)
        self.manager.configure(dict(action='pause', id=row['id']))
        self.assertFalse(self.rows(self.manager)[row['id']]['enabled'])
        self.manager.configure(dict(action='resume', id=row['id']))
        self.wait_for(lambda: self.rows(self.manager)[row['id']]['connected'])
        self.assertEqual(self.platform.verified, [config['app_id']])
        self.manager.configure(dict(action='remove', id=row['id']))
        self.assertEqual(self.rows(self.manager), {})
        self.assertIsNone(self.platform.current(config))
