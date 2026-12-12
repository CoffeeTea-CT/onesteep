"""使用临时目录和模拟官方平台验证受管飞书通道迁移。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.message import Message
from hashlib import sha256
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

from runner.server import App
from runner.store import Store
from runner.sync import device_identity
from runner.util import RunnerError, canonical
from runner.v2.feishu_binding import personal_gateway, spawn_sdk
from runner.v2.feishu_materials import CLIError
from runner.v2.feishu_openapi import MESSAGES, TOKEN_API, FeishuOpenAPI

from test_personal_feishu import APP, CHAT, OWNER, SECRET, Platform, event


class TokenRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.grants = 0
        self.requests = []
        self.binary_resource = b'test attachment bytes'
        self.allow = lambda _request: self.json_response()
        self.get_grant = lambda: self.json_response(tenant_access_token=f't-fixture-{self.grants}', expire=7200)
        self.client = FeishuOpenAPI(dict(app_id=APP, app_secret=SECRET, chat_id=CHAT, owner_open_id=OWNER),
                                    opener=Mock(open=self.open_request))

    def open_request(self, request, timeout):
        self.assertEqual(timeout, 8)
        if urlsplit(request.full_url).path == TOKEN_API:
            self.grants += 1
            return self.get_grant()
        self.requests.append(request)
        return self.allow(request)

    @staticmethod
    def json_response(code=0, **fields):
        response = io.BytesIO(json.dumps(dict(code=code, **fields)).encode())
        response.headers = {'Content-Type': 'application/json; charset=utf-8'}
        return response

    def http_error(self, request, status, code=None):
        headers = Message()
        headers['Content-Type'] = 'application/json'
        raw = self.json_response(code) if code is not None else io.BytesIO(b'upstream response')
        return HTTPError(request.full_url, status, 'fixture', headers, raw)

    def send(self):
        return self.client(['im', '+messages-send', '--chat-id', CHAT, '--text', 'synthetic message',
                            '--idempotency-key', 'same-logical-request'])

    def test_wall_time_expires_cached_token_on_sleep_and_monotonic_ignores_wall_clock_rollback(self):
        steady, wall = [100], [100_000]
        with (patch('runner.v2.feishu_openapi.monotonic', side_effect=lambda: steady[0]),
              patch('runner.v2.feishu_openapi.time', side_effect=lambda: wall[0])):
            self.client._api('GET', '/fixture')
            steady[0] += 1
            wall[0] += 7200
            self.client._api('GET', '/fixture')
            self.client._api('GET', '/fixture')
            steady[0] += 7200
            wall[0] -= 7200
            self.client._api('GET', '/fixture')
        tokens = [request.get_header('Authorization') for request in self.requests]
        self.assertEqual(tokens, ['Bearer t-fixture-1', 'Bearer t-fixture-2', 'Bearer t-fixture-2', 'Bearer t-fixture-3'])

    def test_explicit_invalid_token_replays_same_post_body_once_with_fresh_identity(self):
        def accepted(request):
            if request.get_header('Authorization') == 'Bearer t-fixture-1':
                return self.json_response(99991663, msg='fixture sensitive string')
            return self.json_response(data={'message_id': 'om_fixture'})

        self.allow = accepted
        self.assertEqual(self.send()['data']['message_id'], 'om_fixture')
        self.assertEqual(self.grants, 2)
        first, second = self.requests
        self.assertEqual((first.method, first.full_url, first.data), (second.method, second.full_url, second.data))
        self.assertEqual(json.loads(second.data)['uuid'], 'same-logical-request')
        self.assertNotEqual(first.get_header('Authorization'), second.get_header('Authorization'))

    def test_repeated_explicit_rejection_invalidates_replacement_without_another_replay(self):
        self.allow = lambda _: self.json_response(99991663, msg='fixture sensitive string')
        with self.assertRaisesRegex(CLIError, '99991663') as denied:
            self.send()
        self.assertTrue(denied.exception.rejected)
        self.assertNotIn('fixture sensitive', str(denied.exception))
        self.assertEqual((self.grants, len(self.requests)), (2, 2))
        self.allow = lambda _: self.json_response()
        self.send()
        self.assertEqual((self.grants, len(self.requests)), (3, 3))

    def test_timeout_after_valid_auth_replay_preserves_unknown_delivery(self):
        def platform(request):
            if request.get_header('Authorization') == 'Bearer t-fixture-1':
                return self.json_response(99991663)
            raise TimeoutError('fixture could have delivered before timeout')

        self.allow = platform
        with self.assertRaises(CLIError) as timed_out:
            self.send()
        self.assertFalse(timed_out.exception.rejected)
        self.assertEqual((self.grants, len(self.requests)), (2, 2))

    def test_no_retry_for_nonidentity_business_errors_or_ambiguous_post_outcomes(self):
        def fail_http(status, code):
            def fail(request):
                raise self.http_error(request, status, code)
            return fail

        def time_out(_request):
            raise TimeoutError('fixture timeout')

        ambiguous = [time_out, fail_http(503, 99991663), fail_http(401, None),
                     fail_http(400, 0), lambda _: io.BytesIO(b'{"code":"99991663"}')]
        business = [lambda _: self.json_response(99991664), lambda _: self.json_response(99991676),
                    fail_http(403, 230001)]
        for clear, outcomes in [(False, ambiguous), (True, business)]:
            for failure in outcomes:
                self.allow = failure
                calls = len(self.requests)
                with self.assertRaises(CLIError) as denied:
                    self.send()
                self.assertEqual(denied.exception.rejected, clear)
                self.assertEqual(len(self.requests), calls + 1)
        self.assertEqual(self.grants, 1)

    def test_resource_download_uses_http_or_json_auth_rejection_and_preserves_json_attachment(self):
        def download(folder, filename):
            args = ['im', '+messages-resources-download', '--message-id', 'om_fixture', '--file-key', 'fixture_key',
                    '--type', 'file', '--output', filename]
            return self.client(args, cwd=folder)

        def payload():
            response = io.BytesIO(self.binary_resource)
            response.headers = {'Content-Type': 'application/octet-stream', 'Content-Disposition': 'attachment'}
            return response

        with TemporaryDirectory() as directory:
            folder = Path(directory)

            def http_then_file(request):
                if request.get_header('Authorization') == 'Bearer t-fixture-1':
                    raise self.http_error(request, 401, 99991665)
                self.assertFalse((folder / 'http.bin').exists())
                return payload()

            self.allow = http_then_file
            self.assertEqual(download(folder, 'http.bin'), {'code': 0})
            self.assertEqual((folder / 'http.bin').read_bytes(), self.binary_resource)

            def json_then_file(request):
                if request.get_header('Authorization') == 'Bearer t-fixture-2':
                    return self.json_response(99991663)
                self.assertFalse((folder / 'json.bin').exists())
                return payload()

            self.allow = json_then_file
            self.assertEqual(download(folder, 'json.bin'), {'code': 0})
            self.assertEqual((folder / 'json.bin').read_bytes(), self.binary_resource)
            attachment = self.json_response(99991663)
            attachment.headers['Content-Disposition'] = 'attachment; filename="example.json"'
            self.allow = lambda _: attachment
            self.assertEqual(download(folder, 'example.json'), {'code': 0})
            self.assertEqual(json.loads((folder / 'example.json').read_bytes())['code'], 99991663)
        self.assertEqual((self.grants, len(self.requests)), (3, 5))

    def test_concurrent_rejections_refresh_once_even_when_platform_reissues_same_token_string(self):
        simultaneous = Barrier(2, timeout=3)
        lock = Lock()
        attempts = 0
        self.get_grant = lambda: self.json_response(tenant_access_token='t-same-fixture', expire=7200)

        def platform(_request):
            nonlocal attempts
            with lock:
                attempts += 1
                rejected = attempts <= 2
            if rejected:
                simultaneous.wait()
                return self.json_response(99991663)
            return self.json_response()

        self.allow = platform
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.client._api, 'GET', '/fixture') for _ in range(2)]
            self.assertEqual([future.result(timeout=4) for future in futures], [{'code': 0}, {'code': 0}])
        self.assertEqual((self.grants, len(self.requests)), (2, 4))

    def test_late_rejection_from_old_request_does_not_refresh_already_rejected_generation(self):
        waiting, release = Event(), Event()

        def platform(request):
            if urlsplit(request.full_url).path == '/fixture-later':
                waiting.set()
                self.assertTrue(release.wait(3))
            return self.json_response(99991663)

        self.allow = platform
        with ThreadPoolExecutor(max_workers=1) as pool:
            late = pool.submit(self.client._api, 'GET', '/fixture-later')
            try:
                self.assertTrue(waiting.wait(3))
                with self.assertRaisesRegex(CLIError, '99991663'):
                    self.client._api('GET', '/fixture-first')
            finally:
                release.set()
            with self.assertRaisesRegex(CLIError, '99991663'):
                late.result(timeout=4)
        self.assertEqual((self.grants, len(self.requests)), (2, 3))

    def test_failed_refresh_uses_clear_rejection_but_does_not_attempt_post_again(self):
        self.allow = lambda _: self.json_response(99991663)

        def grant():
            if self.grants > 1:
                raise TimeoutError('fixture timeout')
            return self.json_response(tenant_access_token='t-first-fixture', expire=7200)

        self.get_grant = grant
        with self.assertRaisesRegex(CLIError, '令牌刷新失败') as denied:
            self.send()
        self.assertTrue(denied.exception.rejected)
        self.assertEqual((self.grants, len(self.requests)), (2, 1))


class ManagedPlatform(Platform):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.bad_token = False

    def open(self, request, timeout):
        url = urlsplit(request.full_url)
        self.calls.append((request.method, url.path))
        if self.bad_token and url.path == TOKEN_API:
            return io.BytesIO(b'{"code":12345}')
        if url.path == MESSAGES + '/om_record':
            response = {'code': 0, 'data': {'items': [self.history_message(event('om_record', 'some content'))]}}
            return io.BytesIO(json.dumps(response).encode())
        if url.path == MESSAGES + '/om_record/resources/token_fixture':
            self.assert_authorized(request)
            stream = io.BytesIO(b'test image material')
            stream.headers = {'Content-Type': 'image/png'}
            return stream
        return super().open(request, timeout)

    def assert_authorized(self, request):
        assert request.get_header('Authorization') == 'Bearer t-fixture-token'



class ManagedFeishuTransportTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        home = self.root / 'home'
        home.mkdir()
        environment = patch.dict(os.environ, {'HOME': str(home), 'TMPDIR': str(self.root),
                                              'CODEX_HOME': str(self.root / 'codex')}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        accounts = self.workspace / '.agent/integrations/feishu-cli/runner/accounts.json'
        accounts.parent.mkdir(parents=True)
        accounts.write_text(json.dumps({'accounts': {'work': {'appId': APP}}}))
        self.secret = self.workspace / '.agent/private/feishu-cli/runner/work.app-secret'
        self.secret.parent.mkdir(parents=True)
        self.secret.write_text(SECRET + '\n')
        self.secret.chmod(0o600)
        self.secret_hash = sha256(self.secret.read_bytes()).hexdigest()
        self.data = self.root / 'daemon'
        self.store = Store(self.data, device_identity(self.data, 'managed-fixture'), self.workspace)
        self.addCleanup(self.store.db.close)
        self.app = App(self.store, None, None, self.root)
        self.app.v2.migrate_legacy_tasks()
        self.platform = ManagedPlatform()
        self.bound = self.app.direct.registry.bind(str(self.workspace))['id']
        self.config = dict(app_id=APP, app_secret=SECRET, chat_id=CHAT, owner_open_id=OWNER,
                           workspace=self.bound, origin_account='work', binding_application='runner',
                           start_at='2026-01-01T00:00:00+00:00', auto_send_enabled=True, dry_run_outbox=False)

    def gateway(self):
        return personal_gateway(self.app.v2, self.config, can_run=lambda: True, wake=lambda: None,
                                transport_factory=lambda identity: FeishuOpenAPI(identity, opener=self.platform),
                                process_factory=self.platform.spawn)

    @staticmethod
    def wait_for(check, timeout=4):
        end = monotonic() + timeout
        while monotonic() < end:
            if check():
                return True
            sleep(.01)
        return False

    def test_old_binding_retains_watermark_and_namespace_then_only_one_sdk_subscribes(self):
        gateway = self.gateway()
        previous = datetime.now(timezone.utc) - timedelta(seconds=5)
        self.store.setmeta(gateway.state_key, {'binding': gateway.binding, 'watermark': previous.isoformat()})
        self.assertEqual(gateway._watermark(), previous)
        self.assertEqual(gateway.state()['account'], 'work')
        self.assertEqual(gateway.binding['application'], 'runner')
        self.assertEqual(gateway.state()['transport'], 'official_openapi_sdk')
        self.assertFalse(gateway.state()['identity_verified'])
        self.assertFalse(gateway.state()['connected'])
        stop = Event()
        with patch.object(gateway, '_tick'), patch.object(gateway.linker, 'process_pending'):
            thread = Thread(target=gateway.run, args=(stop,), daemon=True)
            thread.start()
            try:
                self.assertTrue(self.wait_for(lambda: gateway.state()['connected']))
                self.assertTrue(gateway.state()['identity_verified'])
                self.assertEqual(len(self.platform.sdk_processes), 1)
                self.assertEqual(self.platform.token_requests, 1)
                self.assertGreaterEqual(gateway._watermark(), previous)
                self.assertNotIn('fixture-token', canonical(gateway.state()))
                self.assertNotIn(SECRET, canonical(gateway.state()))
                process = self.platform.sdk_processes[0]
                process.emit(event('om_untrusted', 'drop', app='cli_otherfixture'))
                process.emit(event('om_repeated', 'keep'))
                process.emit(event('om_repeated', 'duplicate'))
                self.assertTrue(self.wait_for(lambda: self.app.v2._row(
                    'SELECT COUNT(*) AS total FROM v2_messages')['total'] >= 2))
                self.assertEqual(self.app.v2._rows('SELECT message_id FROM v2_messages ORDER BY message_id'),
                                 [{'message_id': 'om_repeated'}, {'message_id': 'om_setup'}])
            finally:
                stop.set()
                thread.join(timeout=3)
        self.assertTrue(self.platform.sdk_processes[0].exited)
        self.assertEqual(sha256(self.secret.read_bytes()).hexdigest(), self.secret_hash)
        self.assertFalse((self.data / 'feishu-personal-bot-credentials-v1.json').exists())

    def test_invalid_auth_or_mismatched_chat_does_not_advance_or_spawn(self):
        gateway = self.gateway()
        baseline = {'binding': gateway.binding, 'watermark': '2026-01-02T00:00:00+00:00'}
        self.store.setmeta(gateway.state_key, baseline)
        self.platform.bad_token = True
        stop = Event()
        thread = Thread(target=gateway.run, args=(stop,), daemon=True)
        thread.start()
        try:
            self.assertTrue(self.wait_for(lambda: gateway.state()['last_error']))
            self.assertFalse(gateway.state()['identity_verified'])
            self.assertFalse(gateway.state()['connected'])
            self.assertEqual(self.store.meta(gateway.state_key), baseline)
            self.assertFalse(self.platform.sdk_processes)
        finally:
            stop.set()
            thread.join(timeout=3)
        self.platform.bad_token = False
        self.platform.history = [self.platform.history_message(event('om_other', 'other', chat='oc_another1234'))]
        with self.assertRaisesRegex(CLIError, '属于已绑定单聊'):
            gateway.backfill()
        self.assertEqual(self.store.meta(gateway.state_key), baseline)

    def test_native_materials_reply_chain_and_idempotency_match_original(self):
        gateway = self.gateway()
        gateway.linker.record(event('om_record', 'original'))
        detail = gateway.linker.parser._detail('om_record')
        self.assertEqual(detail[0]['message_id'], 'om_record')
        target = self.data / 'fixture-material.png'
        gateway.transport(['im', '+messages-resources-download', '--message-id', 'om_record',
                           '--file-key', 'token_fixture', '--type', 'image', '--output', target.name],
                          cwd=self.data)
        self.assertEqual(target.read_bytes(), b'test image material')
        draft = dict(chat_id=CHAT, reply_to_message_id='om_record', text_body='synthetic reply',
                     idempotency_key='x' * 50)
        self.assertEqual(gateway.outbox._send(draft), 'om_reply1')
        _, route, body = self.platform.replies[0]
        self.assertEqual(route, MESSAGES + '/om_record/reply')
        self.assertEqual(body['uuid'], draft['idempotency_key'])
        self.assertIs(body['reply_in_thread'], True)
        self.assertEqual(json.loads(body['content']), {'text': draft['text_body']})
        with self.assertRaisesRegex(CLIError, '超过 50'):
            gateway.outbox._send(dict(draft, idempotency_key='x' * 51))
        with self.assertRaisesRegex(CLIError, '不属于已绑定单聊'):
            gateway.outbox._send(dict(draft, reply_to_message_id='om_other'))
        self.assertEqual(len(self.platform.replies), 1)

    def test_sdk_child_receives_only_app_owned_credentials(self):
        child_input = io.StringIO()
        cfg = dict(app_id=APP, chat_id=CHAT, owner_open_id=OWNER, app_secret=SECRET)
        with patch('runner.v2.feishu_binding.subprocess.Popen') as spawn:
            spawn.return_value.stdin = child_input
            spawn_sdk(cfg)
            self.assertEqual(json.loads(child_input.getvalue()), cfg)
