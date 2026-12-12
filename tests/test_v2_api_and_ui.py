"""S5 App HTTP、会话定位与工作流续办。"""
from base64 import b64decode
from copy import deepcopy
from hashlib import sha256
from http.client import HTTPConnection
import gzip
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4
from urllib.parse import urlencode

from runner.server import App
from runner.store import Store
from runner.sync import device_identity
from runner.v2.workflow_engine import WorkflowEngine
from runner.v2.workflows import load_yaml
from test_v2_routing_and_workflow import FakeRunner, use_local_model_fixture
from runner.v2.adapters import TurnResult


class V2APIAndUITests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        use_local_model_fixture(self, self.home)
        self.root = self.home / 'workspace'
        self.project = self.root / 'demo'
        self.project.mkdir(parents=True)
        data = self.home / 'runner'
        store = Store(data, device_identity(data, 's5-tests'), self.root)
        self.addCleanup(store.db.close)
        self.app = App(store, Mock(), Mock(executable=None), Path(__file__).resolve().parents[1] / 'ui')
        self.project_id = self.app.direct.registry.bind(str(self.project))['id']
        self.app.background = lambda execute: None
        self.app.execution_loop = lambda: None
        thread = Thread(target=self.app.serve, kwargs={'port': 0}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 5
        while self.app.http_server is None and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIsNotNone(self.app.http_server)

        def close():
            self.app.http_server.shutdown()
            thread.join(5)
            self.assertFalse(thread.is_alive())

        self.addCleanup(close)
        self.port = self.app.http_server.server_port
        self.token = self.app.auth.exchange(self.app.auth.ticket())
        self.store = self.app.v2

    def http(self, path, body=None, *, authorized=True, csrf=True, owner=False, scope=None):
        conn = HTTPConnection('127.0.0.1', self.port, timeout=8)
        credential = self.app.auth.owner if owner else self.token
        headers = {'Authorization': 'Bearer ' + credential} if authorized else {}
        if scope:
            headers['X-Runner-Window'] = scope
        if body is not None:
            headers['Content-Type'] = 'application/json'
            if csrf:
                headers['X-Runner-CSRF'] = self.app.csrf
        try:
            conn.request('GET' if body is None else 'POST', path,
                         None if body is None else json.dumps(body), headers=headers)
            response = conn.getresponse()
            raw = response.read()
            return response.status, dict(response.getheaders()), (
                json.loads(raw) if response.getheader('Content-Type', '').startswith('application/json') else raw)
        finally:
            conn.close()

    def ok(self, path, body=None):
        status, headers, data = self.http(path, body)
        self.assertEqual(status, 200, data)
        self.assertIn("img-src 'self' data: blob:", headers['Content-Security-Policy'])
        return data

    def test_antigravity_refresh_and_retry_never_scan_other_clients(self):
        binary = self.home / '.gemini/bin/agy'
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text('#!/bin/sh\nexit 0\n')
        binary.chmod(0o700)
        path = '/api/v2/models?agent=antigravity'
        with patch.object(self.app.direct, 'model_catalog', side_effect=AssertionError('不应读取全量目录')):
            self.assertEqual(set(self.ok(path)), {'antigravity'})
            def wait_for_catalog(action):
                entry = self.ok(path + '&refresh=' + action)['antigravity']
                deadline = time.monotonic() + 2
                while entry['loading'] and time.monotonic() < deadline:
                    time.sleep(.02)
                    entry = self.ok(path)['antigravity']
                self.assertFalse(entry['loading'])
                return entry

            self.assertEqual(len(wait_for_catalog('antigravity')['models']), 1)
            binary.write_text('#!/bin/sh\necho "gemini-4-neon-high Gemini 4 Neon (High)"\n')
            result = wait_for_catalog('retry')
            self.assertEqual(result['models'][1]['model_ids']['high'], 'gemini-4-neon-high')
            self.assertTrue(result['capabilities']['open_origin'])

    def test_packaged_editor_serves_identical_script_with_and_without_gzip(self):
        source = b'window.RunnerEditor = {};'
        self.app.ui = self.home / 'ui'
        self.app.ui.mkdir()
        packed = gzip.compress(source)
        (self.app.ui / 'vendor-editor.js.gz').write_bytes(packed)
        self.assertEqual(self.ok('/vendor-editor.js'), source)
        conn = HTTPConnection('127.0.0.1', self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request('GET', '/vendor-editor.js', headers={'Accept-Encoding': 'gzip, deflate'})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader('Content-Encoding'), 'gzip')
        self.assertEqual(response.read(), packed)

    def test_full_access_send_requires_one_time_native_grant_for_exact_request(self):
        body = dict(agent='codex', workspace=self.project_id, text='合成权限测试', permission_mode='full_access',
                    queued_request_id=str(uuid4()))
        raw = json.dumps(body).encode()
        scope = str(uuid4())
        grant = str(uuid4())
        grant_dir = self.store.data_dir / 'direct-mention-grants'
        grant_dir.mkdir(mode=0o700)
        fd = os.open(grant_dir / grant, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as file:
            json.dump(dict(scope=scope, sha256=sha256(raw).hexdigest()), file)

        def send(payload, key=None, *, owner=False):
            conn = HTTPConnection('127.0.0.1', self.port, timeout=8)
            headers = {'Authorization': 'Bearer ' + (self.app.auth.owner if owner else self.token),
                       'X-Runner-CSRF': self.app.csrf, 'Content-Type': 'application/json',
                       'X-Runner-Window': scope, 'Origin': f'http://127.0.0.1:{self.port}'}
            if key:
                headers['X-Runner-Mention-Grant'] = key
            try:
                conn.request('POST', '/api/v2/direct/send', payload, headers)
                response = conn.getresponse()
                response.read()
                return response.status
            finally:
                conn.close()

        with patch.object(self.app.direct, 'send', return_value={'run_id': 'synthetic'}) as direct:
            self.assertEqual(send(raw), 403)
            self.assertEqual(send(json.dumps(dict(body, agent='claude_code', permission_mode='workspace_write')).encode()), 403)
            self.assertEqual(send(raw, grant, owner=True), 403)
            self.assertEqual(send(raw + b' ', grant), 403)
            direct.assert_not_called()
            self.assertEqual(send(raw, grant), 200)
            direct.assert_called_once_with(body, scope, window_handoff=True)
            self.assertEqual(send(raw, grant), 403)

    def test_direct_steer_and_stop_are_bound_to_the_active_window_scope(self):
        workspace = self.app.direct.registry.get(self.project_id)
        self.assertIsNotNone(workspace)
        scope, thread_id = str(uuid4()), str(uuid4())
        run_id, request_id = uuid4().hex, str(uuid4())
        native_steer = Mock(return_value={'state': 'accepted', 'turn_id': 'turn-api'})
        job = dict(id=run_id, agent='codex', workspace=self.project_id, cwd=Path(workspace['path']),
                   workspace_root=Path(workspace['path']), thread_id=thread_id, window_scope=scope,
                   permission_mode='workspace_write', turn_id='turn-api', steer_enabled=True,
                   native_steer=native_steer, steer_lock=Lock(), steer_pending={}, cancel=Event(), done=False)
        with self.app.direct.lock:
            self.app.direct.jobs[run_id] = job
        self.addCleanup(self.app.direct.jobs.pop, run_id, None)

        body = dict(run_id=run_id, thread_id=thread_id, request_id=request_id, text='补充同一活动轮')
        status, _, accepted = self.http('/api/v2/direct/steer', body, scope=scope)
        self.assertEqual(status, 200, accepted)
        self.assertEqual(accepted, dict(accepted=True, run_id=run_id, thread_id=thread_id,
                                        request_id=request_id))
        native_steer.assert_called_once()

        wrong_scope = str(uuid4())
        self.assertEqual(self.http('/api/v2/direct/steer', body, scope=wrong_scope)[0], 409)
        self.assertEqual(self.http('/api/v2/direct/steer', dict(body, context_paths=['/tmp/outside.md']),
                                   scope=scope)[0], 409)
        self.assertEqual(self.http('/api/v2/direct/stop', dict(run_id=run_id), scope=wrong_scope)[0], 409)
        self.assertFalse(job['cancel'].is_set())
        status, _, stopped = self.http('/api/v2/direct/stop', dict(run_id=run_id), scope=scope)
        self.assertEqual(status, 200, stopped)
        self.assertEqual(stopped, {'stopping': True})
        self.assertTrue(job['cancel'].is_set())

    def test_settings_and_sync_directory_round_trip(self):
        settings = self.ok('/api/v2/settings?health=0')
        self.assertIn(self.project_id, settings['default_owners'])
        self.assertNotIn('matrix_path', settings)
        folder = self.home / 'shared'
        folder.mkdir()
        self.ok('/api/v2/sync-directory', {'path': str(folder)})
        self.assertEqual(self.ok('/api/v2/sync-directory'), {'path': str(folder)})
        self.assertEqual(self.ok('/api/v2/sync-directory', {'path': None}), {'path': None})

    def test_session_origin_transcript_and_finder(self):
        task = self.store.open_or_get_task(title='会话定位')
        sid = str(uuid4())
        claude = self.home / '.claude/projects/workspace' / f'{sid}.jsonl'
        codex = self.home / '.codex/sessions/2026' / f'rollout-s5-{sid}.jsonl'
        ag = self.home / '.gemini/antigravity/brain' / sid / '.system_generated/logs/transcript.jsonl'
        for file in (claude, codex, ag):
            file.parent.mkdir(parents=True)
            file.write_text('最近进展\n', encoding='utf-8')

        def node(tool):
            return self.store.start_node(task['id'], key=tool, title=tool, tool=tool, role='owner', actor=tool,
                                         session_id=sid, cwd=str(self.root))

        with (patch('pathlib.Path.home', return_value=self.home),
              patch('runner.v2.session_open.shutil.which', return_value='/usr/local/bin/claude'),
              patch('runner.v2.session_open.subprocess.run') as run):
            cdx, cc, ag_node = [node(tool) for tool in ('codex', 'claude_code', 'antigravity')]
            nodes = {row['tool']: row for row in self.ok('/api/v2/tasks/' + task['id'])['nodes']}
            self.assertTrue(nodes['codex']['session_jump']['can_open_origin'])
            self.assertFalse(nodes['claude_code']['session_jump']['can_open_origin'])
            self.assertFalse(nodes['antigravity']['session_jump']['can_open_origin'])
            path = '/api/v2/sessions/open'
            self.ok(path, {'node_id': cdx['id'], 'mode': 'origin'})
            run.assert_called_once_with(['/usr/bin/open', f'codex://threads/{sid}'], check=True, timeout=10)
            run.reset_mock()
            for record in (cc, ag_node):
                self.assertEqual(self.http(path, {'node_id': record['id'], 'mode': 'origin'})[0], 409)
            run.assert_not_called()

            preview = self.ok('/api/v2/sessions/' + ag_node['id'] + '/transcript')
            self.assertTrue(preview['can_reveal'])
            self.assertIn('最近进展', preview['text'])
            self.assertTrue(preview['events'])
            self.ok(path, {'node_id': ag_node['id'], 'mode': 'finder'})
            self.assertEqual(run.call_args.args[0], ['/usr/bin/open', '-R', str(ag.resolve())])

            self.store.finish_node(cc['id'], status='succeeded')
            nodes = self.ok('/api/v2/tasks/' + task['id'])['nodes']
            self.assertTrue(next(row for row in nodes if row['id'] == cc['id'])['session_jump']['can_open_origin'])
            self.ok(path, {'node_id': cc['id'], 'mode': 'origin'})
            command = run.call_args.args[0]
            self.assertEqual(command[:3], ['/usr/bin/open', '-a', 'Terminal'])
            launcher = Path(command[3])
            self.assertEqual(launcher.suffix, '.command')
            self.assertIn(f'exec /usr/local/bin/claude --resume {sid}', launcher.read_text())
            self.assertEqual(launcher.stat().st_mode & 0o777, 0o700)

            ag_sid = str(uuid4())
            ag_origin = self.home / '.gemini/antigravity/brain' / ag_sid / '.system_generated/logs/transcript.jsonl'
            ag_origin.parent.mkdir(parents=True)
            ag_origin.write_text(
                json.dumps({'type': 'USER_INPUT', 'content': '<USER_REQUEST>重设计 App</USER_REQUEST>'}) + '\n'
                + json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': '已完成方案'}) + '\n',
                encoding='utf-8')
            agy_bin = self.home / '.gemini/bin/agy'
            agy_bin.parent.mkdir(parents=True, exist_ok=True)
            agy_bin.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
            agy_bin.chmod(0o755)
            self.app.direct.agy = str(agy_bin)
            self.store.finish_node(ag_node['id'], status='succeeded')
            ag_task = self.store.open_or_get_task(title='AG 原会话测试', workspace=self.project_id, owner='antigravity',
                                                  origin_conversation_id=ag_sid, entry_type='antigravity_manual')
            ag_owner = self.store.start_node(ag_task['id'], key='owner', title='Antigravity', tool='antigravity',
                                             role='owner', actor='antigravity', session_id=ag_sid, cwd=str(self.root / 'demo'))
            self.store.finish_node(ag_owner['id'], status='succeeded')
            ag_nodes = self.ok('/api/v2/tasks/' + ag_task['id'])['nodes']
            self.assertTrue(ag_nodes[0]['session_jump']['can_open_origin'])
            direct_ag = self.ok(f'/api/v2/direct/threads/antigravity/{ag_sid}?origin=1')
            self.assertEqual(direct_ag['turns'][0]['text'], '重设计 App')
            self.assertFalse(direct_ag['native_cli'])
            self.assertIsNone(direct_ag['resume_command'])
            target = f'antigravity-ide://google.google-antigravity/open-conversation?cascadeId={ag_sid}'
            body = dict(thread_id=ag_sid, agent='antigravity', origin=True, cwd='/untrusted-client-cwd')
            receipt = self.ok('/api/v2/direct/open-origin', body)
            self.assertEqual(receipt['cwd'], str(self.root / 'demo'))
            self.assertEqual(run.call_args.args[0][-1], target)
            run.reset_mock()
            self.ok(path, {'node_id': ag_owner['id'], 'mode': 'origin'})
            self.assertEqual(run.call_args.args[0][-1], target)

    def test_authenticated_image_raw_and_javascript(self):
        image = b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aX1sAAAAASUVORK5CYII=')
        local = self.store.data_dir / 'materials' / 'fixture.png'
        local.parent.mkdir()
        local.write_bytes(image)
        with self.store._tx():
            self.store._insert('v2_materials', dict(id='fixture', message_id='om_mock', item_index=1, kind='image',
                               local_path=str(local), mime_type='image/png', status='ready', created_at='2026-01-01'))
        endpoint = '/api/v2/materials/fixture/raw'
        self.assertEqual(self.http(endpoint, authorized=False)[0], 401)
        status, headers, raw = self.http(endpoint)
        self.assertEqual((status, headers['Content-Type'], raw), (200, 'image/png', image))
        self.assertIn("blob:", headers['Content-Security-Policy'])
        html, css, js = (self.ok(path).decode() for path in ('/', '/style.css', '/app.js'))
        for selector in ('app-shell', 'sidebar', 'nav-count', 'handoff-band', 'sidebar-status',
                         'task-panel', 'search-box', 'detail-panel', 'task-dialog'):
            self.assertIn(f'class="{selector}', html)
        for component in ('detail-tabs', 'pipeline-flow', 'flow-step', 'flow-dot', 'flow-node-card',
                          'node-inspector', 'flow-parallel-group', 'flow-children', 'flow-join',
                          'chat-composer', 'chat-steps', 'sidebar-collapsed'):
            self.assertIn(f'.{component}', css)
            self.assertIn(component, js)
        subprocess.run(['node', '--check', str(self.app.ui / 'app.js')], check=True, capture_output=True)
        self.assertIn('if (event.isComposing || event.keyCode === 229) return;', js)
        for label in ('节点流程', '结论与记录', '运行信息', '本任务冻结的角色配置'):
            self.assertIn(label, js)
        for removed in ('旧版记录', 'new-dialog', 'settings-button', 'storage-button', 'refresh-button',
                        'system-strip', 'page-footer'):
            self.assertNotIn(removed, html)
        for removed in ('原始材料', '配置快照', 'node-model-bar', '直接观察事实', 'orchestrate'):
            self.assertNotIn(removed, js)

    def test_documents_http_authorization_conflict_and_sse_event(self):
        document = self.root / 'demo/示例.md'
        document.write_bytes(b'---\r\nname: Steep\r\n---\r\n# before\n')
        url = '/api/v2/files/read?' + urlencode(dict(path=document.name, cwd='demo'))
        self.assertEqual(self.http(url, authorized=False)[0], 401)
        status, headers, original = self.http(url)
        self.assertEqual(status, 200)
        self.assertIn("script-src 'self'; style-src 'self' 'unsafe-inline';", headers['Content-Security-Policy'])
        self.assertTrue(self.ok('/vendor-editor.js'))
        write = '/api/v2/files/write'
        body = dict(path=str(document), content=original['content'].replace('before', 'after'),
                    expected_sha256=original['sha256'])
        self.assertEqual(self.http(write, body, csrf=False)[0], 403)
        self.ok(write, body)
        status, _, conflict = self.http(write, body)
        self.assertEqual(status, 409)
        self.assertEqual(conflict['disk']['content'], body['content'])
        event_stream = HTTPConnection('127.0.0.1', self.port, timeout=3)
        try:
            event_stream.request('GET', '/api/v2/stream', headers={'Authorization': 'Bearer ' + self.token})
            response = event_stream.getresponse()
            self.assertEqual(response.getheader('Transfer-Encoding'), 'chunked')
            lines = [response.readline().decode() for _ in range(7)]
            self.assertIn('event: file_updated\n', lines)
            data = next(line.removeprefix('data: ') for line in lines if '"file_updated"' in line)
            self.assertEqual(json.loads(data)['path'], str(document.resolve()))
        finally:
            event_stream.close()

        external = self.home / 'Downloads/附件.md'
        external.parent.mkdir()
        external.write_text('# 外部附件')
        scope = str(uuid4())
        authorize = '/api/v2/files/authorize'
        grant = dict(window=scope, paths=[str(external)])
        self.assertEqual(self.http(authorize, grant)[0], 401)
        self.assertEqual(self.http(authorize, grant, owner=True)[0], 200)
        url = '/api/v2/files/read?' + urlencode(dict(path=str(external)))
        self.assertEqual(self.http(url)[0], 409)
        self.assertEqual(self.http(url, scope=scope)[2]['content'], '# 外部附件')

    def test_removed_imported_workspace_rejects_new_app_task_until_rebound(self):
        record = next(row for row in self.ok('/api/v2/workspaces')['workspaces'] if row['id'] == self.project_id)
        self.ok('/api/v2/workspaces/unbind', {'id': self.project_id})
        for scope in (self.project_id, 'auto'):
            status, _, _ = self.http('/api/v2/tasks', dict(goal='核对采购订单', workspace=scope,
                                     mode='direct', request_id='removed-' + scope))
            self.assertEqual(status, 409)
        self.assertEqual(self.http('/api/v2/workspaces/bind', {'path': record['path']}, owner=True)[0], 200)
        task = self.ok('/api/v2/tasks', dict(goal='核对采购订单', workspace=self.project_id,
                       mode='direct', request_id='restored-pm'))
        self.assertEqual(task['workspace'], self.project_id)

    def test_create_in_app_transfer_answer_and_resume_managed_task(self):
        payload = dict(goal='请核对订单仓库', workspace=self.project_id, mode='direct', request_id='app-new-fixture')
        created = self.ok('/api/v2/tasks', payload)
        task_id = created['id']
        endpoint = '/api/v2/tasks/' + task_id
        self.assertEqual(self.ok('/api/v2/tasks', payload)['id'], task_id)
        self.assertEqual(created['workspace'], self.project_id)
        self.assertFalse(created['dual_plan'])
        original = self.ok(endpoint)
        self.assertEqual(original['material_bundles'][0]['version'], 1)
        self.assertIn(payload['goal'], original['material_bundles'][0]['items_json'])
        self.assertIn('dsh', original['transfer_owners'])
        replacement = next(agent for agent in original['transfer_owners'] if agent != 'dsh')
        self.ok(endpoint + '/owner', {'owner': replacement})
        self.assertEqual(self.ok(endpoint)['owner'], replacement)

        asked = False

        def ask_once(turn, session):
            nonlocal asked
            if not asked:
                asked = True
                return TurnResult(session_id=session, text='{"question":"查测试还是生产？","options":["测试","生产"]}')
            self.assertIn('测试', turn.prompt)
            return TurnResult(session_id=session, text='已查测试环境')

        calls, lock = [], Lock()
        runners = {actor: FakeRunner(self.store, calls, lock, {'work': ask_once})
                   for actor in ('claude_code', 'codex')}
        engine = WorkflowEngine(self.store, runners)
        engine.tick()
        waiting = self.ok(endpoint)
        self.assertEqual(waiting['status'], 'waiting_user', waiting['status_detail'])
        question, = waiting['questions']
        self.assertEqual(question['status'], 'pending')
        self.assertEqual(self.ok('/api/v2/state')['tasks'][0]['needs_user_summary'], '查测试还是生产？')
        self.ok(endpoint + '/answer', dict(question_id=question['id'], version=question['version'], answer_text='测试'))
        engine.tick()
        finished = self.ok(endpoint)
        self.assertEqual(finished['status'], 'completed')
        self.assertEqual(finished['result_text'], '已查测试环境')
        self.assertEqual(finished['outbox'], [])
        work = [session for key, _, session in calls if key == 'work']
        self.assertEqual(len(work), 2)
        self.assertEqual(work[0], work[1])

        self.assertEqual([node['title'] for node in finished['nodes']], ['第 1 轮回复', '第 2 轮回复'])
        self.assertEqual(len(finished['chat_replies']), 2)
        self.assertEqual(self.http('/api/v2/tasks', dict(goal='需求', workspace='other', mode='requirements',
                                                       request_id='app-wrong-mode'))[0], 409)


if __name__ == '__main__':
    unittest.main()
