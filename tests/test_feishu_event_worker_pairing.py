"""用官方 SDK 的真实事件帧验证临时配对，使用离线 WebSocket。"""
import asyncio
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from runner.sync import device_identity
from runner.v2 import feishu_event_worker
from runner.v2.feishu_gateway import FeishuGateway
from runner.v2.store_v2 import V2Store
from runner.v2.workspace_registry import WorkspaceRegistry
from test_v2_feishu_continuity import FakeFeishu


APP = 'cli_pairtest123'
CHAT = 'oc_pairtest123'
OWNER = 'ou_pairtest123'
CODE = 'CT-0123456789ABCDEF'
SECRET = 'local-pairing-test-secret'
START = datetime(2026, 12, 1, 2, tzinfo=timezone.utc)
EXPIRES = START + timedelta(minutes=5)
RECEIVED_AT = START + timedelta(seconds=3)


def pairing_config():
    return dict(app_id=APP, app_secret=SECRET, code=CODE, start_at=START.isoformat(), expires_at=EXPIRES.isoformat())


def milliseconds(value):
    return str(int(value.timestamp() * 1000))


def event(mid, *, text=CODE, app=APP, chat=CHAT, owner=OWNER, sender_type='user', chat_type='p2p',
          message_type='text', created=START + timedelta(seconds=1), sent=START + timedelta(seconds=2)):
    return dict(schema='2.0', header=dict(event_id='event-' + mid, event_type='im.message.receive_v1',
                                          app_id=app, create_time=milliseconds(sent)), event=dict(
        sender=dict(sender_type=sender_type, sender_id=dict(open_id=owner)),
        message=dict(message_id=mid, content=json.dumps(dict(text=text)), message_type=message_type,
                     chat_id=chat, chat_type=chat_type, create_time=milliseconds(created))))


class PairingWorkerTests(unittest.TestCase):
    def drive(self, frames):
        from lark_oapi.core.log import logger
        from lark_oapi.ws import client as sdk

        output, errors = io.StringIO(), io.StringIO()
        input_data = io.StringIO(json.dumps(pairing_config()) + '\n')
        connection = Mock(send=AsyncMock(), close=AsyncMock())
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        old_handlers, old_propagate, old_level = list(logger.handlers), logger.propagate, logger.level
        self.addCleanup(logger.setLevel, old_level)
        self.addCleanup(setattr, logger, 'propagate', old_propagate)
        self.addCleanup(logger.handlers.__setitem__, slice(None), old_handlers)
        current = [RECEIVED_AT]

        def endpoint(client):
            self.assertEqual((client._app_id, client._app_secret), (APP, SECRET))
            return f'wss://fixture.invalid/?device_id=123&service_id=456&signature={SECRET}'

        async def receive(client):
            for index, (instant, data) in enumerate(frames):
                current[0] = instant
                frame = sdk.Frame(SeqID=index, LogID=index, service=456, method=sdk.FrameType.DATA.value,
                                  payload=json.dumps(data).encode())
                for key, value in ((sdk.HEADER_MESSAGE_ID, str(index)), (sdk.HEADER_TRACE_ID, 'trace'),
                                   (sdk.HEADER_SUM, '1'), (sdk.HEADER_SEQ, '0'),
                                   (sdk.HEADER_TYPE, sdk.MessageType.EVENT.value)):
                    frame.headers.add(key=key, value=value)
                await client._handle_data_frame(frame)
            await client._disconnect()

        async def finish():
            await asyncio.sleep(0)

        with (redirect_stdout(output), redirect_stderr(errors), patch('sys.stdin', input_data),
              patch.object(feishu_event_worker, '_utc_now', side_effect=lambda: current[0]),
              patch.object(feishu_event_worker, 'Thread'), patch.object(sdk, 'loop', loop),
              patch.object(sdk, '_select', finish), patch.object(sdk.Client, '_get_conn_url', endpoint),
              patch.object(sdk.Client, '_receive_message_loop', receive),
              patch.object(sdk.Client, '_ping_loop', AsyncMock()),
              patch.object(sdk.websockets, 'connect', AsyncMock(return_value=connection))):
            self.assertEqual(feishu_event_worker.main(pairing=True), 0)

        self.assertEqual(connection.send.await_count, len(frames))
        for call in connection.send.await_args_list:
            ack = sdk.Frame.FromString(call.args[0])
            self.assertEqual(json.loads(ack.payload)['code'], 200)
        self.assertIn('feishu-websocket: connected', errors.getvalue())
        self.assertIn('feishu-websocket: disconnected', errors.getvalue())
        self.assertNotIn(SECRET, output.getvalue() + errors.getvalue())
        self.assertNotIn(CODE, output.getvalue() + errors.getvalue())
        self.assertNotIn('ou_otherperson', output.getvalue() + errors.getvalue())
        return [json.loads(line) for line in output.getvalue().splitlines()]

    def test_official_sdk_emits_one_exact_identifier_bundle_and_no_message_body(self):
        alternate = dict(owner='ou_otherperson', chat='oc_otherperson')
        ignored = [
            event('om_wrongapp', app='cli_wrongtarget', **alternate),
            event('om_group', chat_type='group', **alternate),
            event('om_bot', sender_type='bot', **alternate),
            event('om_card', message_type='interactive', **alternate),
            event('om_invalid', chat='not_a_chat'),
            event('om_badowner', owner='invalid_owner'),
            event('non_message_id', **alternate),
            event('om_padding', text=CODE + ' ', **alternate),
            event('om_lowercase', text=CODE.lower(), **alternate),
            event('om_othermessage', text='其他对话内容', **alternate),
            event('om_stale', created=START - timedelta(milliseconds=1), **alternate),
            event('om_staleheader', sent=START - timedelta(milliseconds=1), **alternate),
            event('om_future', created=EXPIRES + timedelta(milliseconds=1), **alternate),
        ]
        malformed = event('om_malformed', **alternate)
        malformed['event']['message']['content'] = '{invalid'
        matching = event('om_paired')
        matching['event']['message']['create_time'] = int(matching['event']['message']['create_time'])
        frames = [(RECEIVED_AT, row) for row in [*ignored, malformed, matching, matching,
                                                 event('om_anothermatch', **alternate)]]
        self.assertEqual(self.drive(frames), [dict(app_id=APP, owner_open_id=OWNER, chat_id=CHAT,
                                                   message_id='om_paired')])

    def test_expired_listener_ignores_fresh_looking_match_received_too_late(self):
        self.assertEqual(self.drive([(EXPIRES, event('om_expired')), (EXPIRES, event('om_replayed'))]), [])

    def test_spawn_passes_only_required_pairing_fields_over_stdin(self):
        child = Mock(stdin=io.StringIO())
        with patch.object(feishu_event_worker.subprocess, 'Popen', return_value=child) as popen:
            self.assertIs(feishu_event_worker.spawn_pairing({**pairing_config(), 'workspace': 'fixture'}), child)
        argv = popen.call_args.args[0]
        self.assertEqual(argv[1:], ['-B', '-m', 'runner.v2.feishu_event_worker', '--pair'])
        self.assertNotIn(SECRET, ' '.join(argv))
        self.assertEqual(json.loads(child.stdin.getvalue()), pairing_config())


class PairingMessageExclusionTests(unittest.TestCase):
    def test_only_the_paired_message_is_excluded_on_live_delivery_backfill_and_reference(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        root, state, project = (base / name for name in ('runner-root', 'state', 'bound-project'))
        root.mkdir()
        project.mkdir()
        workspace = WorkspaceRegistry(root, state).bind(str(project))
        store = V2Store(state, device_identity(state, 'pairing-fixture'), root)
        self.addCleanup(store.db.close)
        store.migrate_legacy_tasks()
        fake = FakeFeishu()
        config = dict(account='bot-pairing-fixture', application='official', official_sdk=True, expected_app_id=APP,
                      owner_open_id=OWNER, chat_id=CHAT, workspace=workspace['id'], pairing_messages=[
                          dict(app_id=APP, chat_id=CHAT, message_id='om_paired'),
                          dict(app_id='cli_otherapp', chat_id=CHAT, message_id='om_otherapp'),
                          dict(app_id=APP, chat_id='oc_otherchat', message_id='om_otherchat'),
                      ])

        def linker():
            return FeishuGateway(store, config, fake, clock=lambda: RECEIVED_AT).linker

        self.assertFalse(linker().record(event('om_paired')))
        history = event('om_paired')
        history.pop('header')
        self.assertFalse(linker().record(history, history=True))
        self.assertTrue(linker().record(event('om_same_text')))
        self.assertTrue(linker().record(event('om_otherapp')))
        self.assertTrue(linker().record(event('om_otherchat')))
        followup = event('om_followup', text='请核对这条普通任务')
        followup['event']['message']['parent_id'] = 'om_paired'
        self.assertTrue(linker().record(followup))
        with patch('runner.v2.local_workflow.discover_agents', return_value=[
                dict(id='codex', available=True, background=True)]):
            linker().process_pending()

        rows = store._rows('SELECT message_id FROM v2_messages')
        self.assertEqual({row['message_id'] for row in rows}, {'om_same_text', 'om_otherapp', 'om_otherchat', 'om_followup'})
        self.assertEqual(fake.calls, [])
        self.assertFalse(store._rows("SELECT * FROM v2_materials WHERE kind='quoted_text'"))
