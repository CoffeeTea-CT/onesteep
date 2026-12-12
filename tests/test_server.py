import base64
import contextlib
import http.client
import io
import json
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from unittest.mock import patch

import runner.server as server_module
from runner.engine import Engine
from runner.server import App
from runner.store import Store
from runner.sync import Sync, device_identity
from runner.util import RunnerError, digest


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        local = self.root / "local"
        self.store = Store(local, device_identity(local, "A"), self.workspace)
        self.sync = Sync(self.store, self.root / "shared", workspace_id="server-test")
        self.sync.initialize()
        self.engine = Engine(self.store, self.sync, self.workspace, executable=str(self.root / "unused-codex"))
        self.app = App(self.store, self.sync, self.engine, self.root / "ui")

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    @staticmethod
    def task_report(request_id='server-task'):
        return {'operation': 'task.open', 'request_id': request_id,
                'arguments': {'title': '服务端测试任务', 'goal': '验证状态接口'}}

    def insert_history(self):
        report = '历史产物'
        task = {'id': 'historical', 'title': '历史任务', 'status': 'succeeded',
                'updated_at': '2026-11-22T00:00:00+00:00', 'version': 3, 'artifacts': [
                    {'id': 'report', 'sha256': digest(report.encode()), 'content': report},
                ]}
        self.store.db.execute('INSERT INTO tasks VALUES (?,?)', (task['id'], json.dumps(task)))
        return task

    def request(self, port, method, path, data=None, headers=None):
        request_headers = {"Authorization": "Bearer " + self.app.auth.owner, **(headers or {})}
        body = None
        if data is not None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            connection.request(method, path, body=body, headers=request_headers)
            response = connection.getresponse()
            payload = response.read()
            return response.status, dict(response.getheaders()), payload
        finally:
            connection.close()

    def request_when_ready(self, port, method, path, data=None, headers=None):
        deadline = time.monotonic() + 5
        last_error = None
        while time.monotonic() < deadline:
            try:
                return self.request(port, method, path, data, headers)
            except OSError as error:
                last_error = error
                time.sleep(0.02)
        self.fail(f"本地HTTP服务未就绪：{last_error}")

    def test_state_and_storage_remain_readable_while_sync_lock_is_held(self):
        from runner.storage import cleanup_plan
        task = self.insert_history()
        held, release = threading.Event(), threading.Event()
        def hold():
            with self.store.lock:
                held.set()
                release.wait(3)
        worker = threading.Thread(target=hold)
        worker.start()
        held.wait()
        try:
            started = time.monotonic()
            state = self.app.state()
            usage = cleanup_plan(self.store)
            self.assertLess(time.monotonic() - started, 1)
            self.assertTrue(state['sync_waiting'])
            self.assertFalse(state['ownership']['can_execute'])
            self.assertEqual(state['tasks'][0]['id'], task['id'])
            self.assertIn('program_bytes', usage)
            self.assertIsNone(state['storage']['shared_bytes'])
        finally:
            release.set()
            worker.join()
            self.app._state_worker.join(3)
        self.assertTrue(self.app.state()['ownership']['can_execute'])

    def test_workspace_options_follow_registry(self):
        self.assertEqual(self.app.state()['workspaces'], [])
        (self.workspace / 'Unregistered-Workspace').mkdir()
        project = self.workspace / 'Bound-Workspace'
        project.mkdir()
        row = self.app.direct.registry.bind(str(project))
        self.assertEqual(self.app.state()['workspaces'], [row])

    def test_app_post_controls_service_pause_and_sync(self):
        self.assertTrue(self.app.state()['ownership']['can_execute'])
        self.assertEqual(self.app.post('/api/pause', {'paused': True}), {'paused': True})
        self.assertTrue(self.app.state()['paused'])
        self.assertEqual(self.app.post('/api/pause', {'paused': False}), {'paused': False})
        self.assertFalse(self.app.state()['paused'])
        self.assertEqual(self.app.post('/api/sync', {})['errors'], [])

    def test_archived_evidence_is_task_scoped_and_verified(self):
        history = self.insert_history()
        attachment = b'\0original attachment'
        manifest = '{"messages":[]}'
        intermediate = '历史阶段记录'
        baseline = b'current filename may have different bytes'
        wrapper = json.dumps({'data': base64.b64encode(attachment).decode()})
        initial = json.dumps({'data': base64.b64encode(baseline).decode()})

        def item(identifier, body, **extra):
            return dict(id=identifier, name=identifier, sha256=digest(body.encode()), content=body, **extra)

        stored = self.store.artifact_meta(item('attachment / one', wrapper, role='inbox_attachment',
                                              raw_sha256=digest(attachment)))
        history['intermediate_artifacts'] = [item('stage', intermediate)]
        history['source_artifacts'] = [item('manifest', manifest, role='inbox_manifest'), stored,
                                       item('corrupt-binary', wrapper, role='archive_file', raw_sha256='0' * 64)]
        history['input_artifacts'] = [item('input', initial, role='input_baseline', size=len(baseline),
                                          raw_sha256=digest(baseline)),
                                      item('corrupt-input', initial, role='input_baseline', size=len(baseline) + 1,
                                           raw_sha256=digest(baseline))]
        history['artifacts'].append(dict(item('corrupt-report', intermediate), sha256='0' * 64))
        self.store.db.execute('UPDATE tasks SET body=? WHERE id=?', (json.dumps(history), history['id']))
        other = {'id': 'other', 'title': '另一条归档', 'status': 'succeeded', 'updated_at': history['updated_at'],
                 'artifacts': [item('report', '另一份报告')]}
        self.store.db.execute('INSERT INTO tasks VALUES (?,?)', (other['id'], json.dumps(other)))
        self.app.migrate_history()
        detail = self.app.v2_get(urlsplit('/api/v2/tasks/historical'))
        self.assertEqual(json.loads(detail['legacy_body_json']), history)
        links = {record['id']: record['download_url'] for record in detail['archive_evidence']}
        self.assertIn('attachment%20%2F%20one', links['attachment / one'])
        expected = {
            'report': ('历史产物'.encode(), 'text/plain; charset=utf-8'),
            'stage': (intermediate.encode(), 'text/plain; charset=utf-8'),
            'manifest': (manifest.encode(), 'application/json; charset=utf-8'),
            'attachment / one': (attachment, 'application/octet-stream'),
            'input': (baseline, 'application/octet-stream'),
        }
        for identifier, response in expected.items():
            with self.subTest(identifier=identifier):
                self.assertEqual(self.app.v2_get(urlsplit(links[identifier])), response)
        for identifier in ('corrupt-binary', 'corrupt-input', 'corrupt-report'):
            with self.subTest(identifier=identifier), self.assertRaisesRegex(RunnerError, '校验失败'):
                self.app.v2_get(urlsplit(links[identifier]))
        with self.assertRaisesRegex(RunnerError, '没有此证据'):
            self.app.v2_get(urlsplit(links['attachment / one'].replace('/historical/', '/other/')))
        other_report = links['report'].replace('/historical/', '/other/')
        self.assertEqual(self.app.v2_get(urlsplit(other_report))[0], '另一份报告'.encode())
        live = self.app.v2.open_or_get_task(title='运行任务')
        live_path = links['report'].replace('/historical/', f"/{live['id']}/")
        with self.assertRaisesRegex(RunnerError, '没有此证据'):
            self.app.v2_get(urlsplit(live_path))
        self.assertEqual(self.store.task('historical'), history)
        self.assertEqual(self.app.v2_get(urlsplit('/api/v2/tasks/historical')), detail)

    def test_old_evidence_routes_have_no_http_handler(self):
        self.insert_history()
        app = self.app
        responses = {}
        path = '/api/v2/tasks/historical/archive-evidence/artifacts/report'

        class InMemoryServer:
            server_port = 8769

            def __init__(self, _address, handler):
                self.handler = handler

            def serve_forever(self, **_options):
                calls = [
                    ('GET', '/api/tasks/historical', True),
                    ('GET', '/api/artifacts/report', True),
                    ('GET', '/api/sources/attachment', True),
                    ('GET', path, False),
                    ('GET', path, True),
                    ('POST', path, True),
                ]
                for method, endpoint, authorized in calls:
                    auth = f'Authorization: Bearer {app.auth.owner}\r\n' if authorized else ''
                    body = b'{}' if method == 'POST' else b''
                    request = (f'{method} {endpoint} HTTP/1.0\r\nHost: 127.0.0.1:{self.server_port}\r\n'
                               f'{auth}X-Runner-CLI: 1\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n').encode() + body
                    received = bytearray()
                    socket = SimpleNamespace(makefile=lambda *args: io.BytesIO(request), sendall=received.extend)
                    self.handler(socket, ('127.0.0.1', 50000), self)
                    headers, body = received.split(b'\r\n\r\n', 1)
                    responses[method, endpoint, authorized] = (int(headers.split()[1]), body)

            def server_close(self):
                pass

        with (patch.object(server_module, 'ThreadingHTTPServer', InMemoryServer),
              patch.object(app, 'background'), patch.object(app.feishu_channels, 'start'),
              contextlib.redirect_stdout(io.StringIO())):
            app.serve()
        for endpoint in ('/api/tasks/historical', '/api/artifacts/report', '/api/sources/attachment'):
            self.assertEqual(responses['GET', endpoint, True][0], 404)
        self.assertEqual(responses['GET', path, False][0], 401)
        self.assertEqual(responses['GET', path, True], (200, '历史产物'.encode()))
        self.assertEqual(responses['POST', path, True][0], 409)

    def test_http_enforces_host_origin_and_csrf_for_writes(self):
        old_task = self.insert_history()
        servers = []
        server_created = threading.Event()
        app_thread = None
        http_server = None
        output = io.StringIO()

        class CapturedHTTPServer(ThreadingHTTPServer):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                servers.append(self)
                server_created.set()

        try:
            with patch.object(server_module, "ThreadingHTTPServer", CapturedHTTPServer), contextlib.redirect_stdout(output):
                app_thread = threading.Thread(target=self.app.serve, kwargs={"port": 0, "execute": False}, daemon=True)
                app_thread.start()
                self.assertTrue(server_created.wait(5), "HTTP服务未创建")
                http_server = servers[0]
                port = http_server.server_port

                status, _, session_body = self.request_when_ready(port, "GET", "/api/session")
                self.assertEqual(status, 200)
                csrf = json.loads(session_body)["csrf"]
                origin = f"http://127.0.0.1:{port}"

                for endpoint in ("/api/session", "/api/state", "/api/storage", "/api/v2/tasks/historical/archive-evidence/artifacts/report"):
                    status, _, _ = self.request(port, "GET", endpoint, headers={"Authorization": ""})
                    self.assertEqual(status, 401)
                status, _, _ = self.request(port, "POST", "/api/v2/report", self.task_report("unauthorized"),
                    {"Authorization": "", "X-Runner-CSRF": csrf})
                self.assertEqual(status, 401)
                status, _, ticket_body = self.request(port, "POST", "/api/auth/ticket", {}, {"X-Runner-CSRF": csrf})
                self.assertEqual(status, 200)
                ticket = json.loads(ticket_body)["ticket"]
                status, _, _ = self.request(port, "POST", "/api/auth/exchange", {"ticket":ticket},
                    {"Authorization":"", "Origin":"https://evil.example"})
                self.assertEqual(status, 403)
                status, _, token_body = self.request(port, "POST", "/api/auth/exchange", {"ticket":ticket}, {"Authorization":""})
                self.assertEqual(status, 200)
                bearer = "Bearer " + json.loads(token_body)["token"]
                status, _, _ = self.request(port, "GET", "/api/state", headers={"Authorization":bearer})
                self.assertEqual(status, 200)
                channels_path = "/api/v2/feishu/channels"
                status, _, channels = self.request(port, "GET", channels_path, headers={"Authorization": bearer})
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(channels)["channels"], [])
                self.assertEqual(self.request(port, "GET", channels_path, headers={"Authorization": ""})[0], 401)
                self.assertEqual(self.request(port, "POST", channels_path, {"action": "verify"},
                                              {"Authorization": bearer, "Origin": origin})[0], 403)
                self.assertEqual(self.request(port, "POST", channels_path, {"action": "verify"},
                                              {"Authorization": bearer, "Origin": origin, "X-Runner-CSRF": csrf})[0], 409)
                status, _, _ = self.request(port, "POST", "/api/auth/ticket", {}, {"Authorization":bearer, "X-Runner-CSRF":csrf})
                self.assertEqual(status, 401)
                status, _, _ = self.request(port, "POST", "/api/auth/exchange", {"ticket":ticket}, {"Authorization":""})
                self.assertEqual(status, 409)

                status, _, _ = self.request(port, "GET", "/api/state", headers={"Host": "evil.example"})
                self.assertEqual(status, 403)

                status, _, _ = self.request(
                    port, "GET", "/api/state", headers={"Origin": "https://evil.example"}
                )
                self.assertEqual(status, 403)

                status, _, _ = self.request(
                    port,
                    "POST",
                    "/api/v2/report",
                    self.task_report("missing-csrf"),
                    {"Origin": origin},
                )
                self.assertEqual(status, 403)

                status, _, _ = self.request(
                    port,
                    "POST",
                    "/api/v2/report",
                    self.task_report("bad-origin"),
                    {"Origin": "https://evil.example", "X-Runner-CSRF": csrf},
                )
                self.assertEqual(status, 403)

                status, _, _ = self.request(
                    port,
                    "POST",
                    "/api/v2/report",
                    self.task_report("cross-site"),
                    {"Origin": origin, "X-Runner-CSRF": csrf, "Sec-Fetch-Site": "cross-site"},
                )
                self.assertEqual(status, 403)
                self.assertEqual(self.app.v2.list_tasks(include_legacy=False), [])

                status, _, task_body = self.request(
                    port,
                    "POST",
                    "/api/v2/report",
                    self.task_report("valid-write"),
                    {"Origin": origin, "X-Runner-CSRF": csrf, "Authorization": bearer},
                )
                self.assertEqual(status, 200)
                task = json.loads(task_body)
                self.assertEqual(task["status"], "received")

                for endpoint in ('/api/tasks/historical', '/api/artifacts/report', '/api/sources/attachment'):
                    self.assertEqual(self.request(port, 'GET', endpoint)[0], 404)
                status, _, detail_body = self.request(port, 'GET', '/api/v2/tasks/historical')
                self.assertEqual(status, 200)
                historical = json.loads(detail_body)
                self.assertEqual(json.loads(historical['legacy_body_json']), old_task)
                evidence_path = historical['archive_evidence'][0]['download_url']
                status, _, artifact = self.request(port, 'GET', evidence_path)
                self.assertEqual(status, 200)
                self.assertEqual(artifact.decode(), '历史产物')
                status, _, state_body = self.request(port, 'GET', '/api/v2/state')
                self.assertEqual(status, 200)
                tasks = {record['id']: record['status'] for record in json.loads(state_body)['tasks']}
                self.assertEqual(tasks, {task['id']: 'received', old_task['id']: 'legacy_readonly'})
        finally:
            if http_server is not None:
                http_server.shutdown()
            if app_thread is not None:
                app_thread.join(timeout=10)
            self.app.stop_event.set()

        self.assertIsNotNone(app_thread)
        self.assertFalse(app_thread.is_alive(), "HTTP服務线程未退出")


if __name__ == "__main__":
    unittest.main()
