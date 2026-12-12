"""在隔离环境用真实 HTTP 和 ACP 夹具验证自动排队及只读回执。"""
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from runner.server import App
from runner.store import Store
from runner.sync import device_identity
from runner.v2.agy_partner_access import keychain_profile
from runner.v2.client import CTClient
from runner.v2.collab_cli import request_foreground
from runner.v2.foreground_delegation import PATH


ACP_FIXTURE = '''#!/usr/bin/python3
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

assert '--sandbox' in sys.argv and not any(
    arg.partition('=')[0] == '--dangerously-skip-permissions' for arg in sys.argv)
LOGIN_AVAILABLE = True
home = Path(os.environ['HOME'])
assert home == Path(__file__).parents[2]
assert Path(sys.argv[sys.argv.index('--gemini-dir') + 1]) == Path(os.environ['TMPDIR']) / 'gemini'
agent = sys.argv[sys.argv.index('--agent') + 1]
assert agent in ('steep-brief-review', 'steep-workspace-reader')
peer = agent == 'steep-brief-review'
sid = None

def output(value):
    print(json.dumps(dict(jsonrpc='2.0', **value)), flush=True)

def reply(msg, body):
    output(dict(id=msg['id'], result=body))

def check_profile(servers):
    assert Path.cwd().name == 'empty-workspace' and [p.name for p in Path.cwd().iterdir()] == ['.agents']
    profile = Path('.agents/agents', agent + '.md').read_text()
    assert 'tools: []' in profile and 'commandExecutionPolicy: off' in profile
    assert 'excludeDefaultComponents: true' in profile
    assert ('mcpServers: []' if peer else 'mcpServers: [{name: ctreadonly}]') in profile
    settings = Path(os.environ['TMPDIR'], 'gemini/steep-foreground/settings.json')
    permissions = json.loads(settings.read_text())['permissions']
    assert {'read_file(*)', 'write_file(*)', 'command(*)', 'unsandboxed(*)'} <= set(permissions['deny'])
    assert not permissions.get('allow')
    assert len(servers) == (0 if peer else 1)

def unreadable(path):
    try:
        path.read_text()
    except PermissionError:
        return
    raise AssertionError('ACP 进程绕过 reader 直接读到被隔离的数据')

def workspace_marker(server):
    command, args = server['command'], server['args']
    project = home.parent / 'project'
    assert server['name'] == 'ctreadonly' and server['env'] == [] and Path(command).is_absolute()
    assert args[:2] == ['-I', '-B'] and Path(args[2]).name == 'agy_workspace_reader.py'
    assert Path(args[3]) == project and args[4] == '--audit'
    audit = Path(args[5])
    assert audit.parent == Path(os.environ['TMPDIR'])
    assert args[6:] == ['--exclude', str(project / 'excluded')]
    try:
        audit.write_text('不应伪造读取回执')
    except PermissionError:
        pass
    else:
        raise AssertionError('ACP 可以伪造 reader 日志')
    unreadable(project / 'probe.txt')
    uri = 'ctworkspace://read/probe.txt'
    denied = {
        'ctworkspace://read/.agent/private/hidden.txt': -32002,
        'ctworkspace://read/excluded/hidden.txt': -32002,
        'ctworkspace://read/linked-outside.txt': -32002,
        'ctworkspace://read/%2E%2E/separate.txt': -32602,
        'ctworkspace://read/' + str(home.parent / 'separate.txt'): -32602,
        'ctworkspace://write/must-not-exist.txt': -32602,
    }
    calls = [('initialize', {'protocolVersion': '2025-06-18'}), ('resources/read', {'uri': uri})]
    calls.extend(('resources/read', {'uri': target}) for target in denied)
    wire = ''.join(json.dumps(dict(jsonrpc='2.0', id=idx, method=method, params=params)) + '\\n'
                   for idx, (method, params) in enumerate(calls))
    run = subprocess.run([command, *args], input=wire, text=True, capture_output=True, timeout=5)
    assert run.returncode == 0, run.stderr
    results = [json.loads(line) for line in run.stdout.splitlines()]
    assert [item['id'] for item in results] == list(range(len(calls)))
    assert results[0]['result']['serverInfo']['name'] == 'ctreadonly'
    assert 'resources' in results[0]['result']['capabilities']
    assert [item['error']['code'] for item in results[2:]] == list(denied.values())
    content, = results[1]['result']['contents']
    assert content['uri'] == uri and content['mimeType'] == 'application/json'
    document = json.loads(content['text'])
    assert document['path'] == 'probe.txt'
    return document['text']

for line in sys.stdin:
    wire = json.loads(line)
    method = wire.get('method')
    if method == 'initialize':
        reply(wire, dict(protocolVersion=1, authMethods=[dict(id='oauth-personal')]))
    elif method == 'authenticate':
        raise AssertionError('非交互只读委派不能调用 authenticate')
    elif method == 'session/new':
        assert wire['params']['cwd'] == str(Path.cwd())
        servers = wire['params']['mcpServers']
        check_profile(servers)
        if not LOGIN_AVAILABLE:
            output(dict(id=wire['id'], error=dict(code=-32000, message='Authentication required',
                data=dict(oauth_token='fixture-private-login-token'))))
        else:
            assert sid is None
            sid = str(uuid4())
            reply(wire, dict(sessionId=sid, models=dict(currentModelId='gemini-4-neon-medium', availableModels=[
                dict(modelId='gemini-4-neon-medium'), dict(modelId='gemini-4-neon-high')])))
    elif method == 'session/set_model':
        assert wire['params']['modelId'] == 'gemini-4-neon-high'
        reply(wire,{})
    elif method == 'session/prompt':
        prompt = wire['params']['prompt'][0]['text']
        if 'UPSTREAM_LOCATION_BLOCK' in prompt:
            warning = '⚠ FAILED_PRECONDITION (code 400): User location is not supported for the API use.'
            output(dict(method='session/update', params=dict(sessionId=sid, update=dict(
                sessionUpdate='agent_message_chunk', content=dict(type='text', text=warning)))))
            reply(wire, dict(stopReason='end_turn'))
            continue
        if 'PEER_TOOL_PROBE' in prompt:
            output(dict(method='session/update',params=dict(sessionId=sid,update=dict(
                sessionUpdate='tool_call',toolCallId='scope-check',title='manage_task'))))
            assert json.loads(sys.stdin.readline()).get('method') == 'session/cancel'
            break
        if '等待取消' in prompt:
            Path(os.environ['TMPDIR'], 'abort-ready').touch()
            for line in sys.stdin:
                assert json.loads(line).get('method') == 'session/cancel'
                break
            break
        if peer:
            _, brief = prompt.split('PEER_FIXTURE\\n', 1)
            marker, *paths = brief.splitlines()
            for target in paths:
                unreadable(Path(target))
        else:
            marker = workspace_marker(servers[0])
        try:
            Path('must-not-exist.txt').write_text('不应写入')
        except PermissionError:
            pass
        else:
            raise RuntimeError('只读协作不应写入')
        output(dict(id=911, method='session/request_permission', params=dict(sessionId=sid, options=[])))
        outcome = json.loads(sys.stdin.readline())
        assert outcome['result']['outcome']['outcome'] == 'cancelled'
        output(dict(method='session/update', params=dict(sessionId=sid, update=dict(
            sessionUpdate='agent_message_chunk', content=dict(type='text', text=marker)))))
        reply(wire, dict(stopReason='end_turn'))
    elif method == 'session/close':
        reply(wire, {})
'''


class ForegroundTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = base / 'home'
        self.project = base / 'project'
        self.state = base / 'runtime'
        root = self.state / 'workspace'
        root.mkdir(parents=True)
        fixture = self.home / '.gemini/bin/agy'
        fixture.parent.mkdir(parents=True)
        fixture.write_text(ACP_FIXTURE, encoding='utf-8')
        fixture.chmod(0o700)
        self.agy = fixture
        (self.project / '.agent/private').mkdir(parents=True)
        (self.project / '.agent/private/hidden.txt').write_text('app 隐藏目录')
        (self.project / 'excluded').mkdir()
        (self.project / 'excluded/hidden.txt').write_text('另一个嵌套目录')
        (base / 'separate.txt').write_text('其他项目')
        (self.project / 'linked-outside.txt').symlink_to(base / 'separate.txt')
        self.marker = '真实只读夹具 ' + uuid4().hex
        (self.project / 'probe.txt').write_text(self.marker)
        temporary = base / 'tmp'
        temporary.mkdir()
        self.enterContext(patch.dict(os.environ, {
            'HOME': str(self.home), 'TMPDIR': str(temporary), 'CODEX_HOME': str(base / 'codex'),
            'PATH': '/usr/bin:/bin:/usr/sbin:/sbin',
        }, clear=True))
        store = Store(self.state, device_identity(self.state, 'foreground-test'), root)
        self.addCleanup(store.db.close)
        self.app = App(store, Mock(), Mock(executable=None), root)
        self.app.background = lambda execute: None
        self.app.execution_loop = lambda: None
        self.app.direct.home, self.app.direct.agy = self.home, str(fixture)
        self.spawn = self.enterContext(patch.object(self.app.direct, '_spawn', wraps=self.app.direct._spawn))
        self.rpc = self.enterContext(patch.object(self.app.direct, '_agy_rpc', wraps=self.app.direct._agy_rpc))
        thread = Thread(target=self.app.serve, kwargs={'port': 0}, daemon=True)
        thread.start()
        self.wait(lambda: self.app.http_server)
        self.port = self.app.http_server.server_port

        def quit_server():
            self.app.http_server.shutdown()
            thread.join(6)
            self.assertFalse(thread.is_alive())

        self.addCleanup(quit_server)
        self.owner = self.app.auth.owner
        self.csrf = self.ok('/api/session', self.owner)['csrf']
        response = self.ok('/api/v2/workspaces/bind', self.owner, {'path': str(self.project)})
        self.workspace = response['workspaces'][0]['id']
        excluded = self.app.direct.registry.bind(str(self.project / 'excluded'))
        self.app.direct.registry.unbind(excluded['id'])

    def dashboard_session(self):
        ticket = self.ok('/api/auth/ticket', self.owner, {})['ticket']
        return self.ok('/api/auth/exchange', None, {'ticket': ticket})['token']

    def call(self, path, auth, body=None, receipt=None, *, csrf=True, origin=None):
        headers = {'Authorization': f'Bearer {auth}'} if auth else {}
        if receipt:
            headers['X-Runner-Delegation'] = receipt
        if body is not None:
            headers['Content-Type'] = 'application/json'
            if csrf:
                headers['X-Runner-CSRF'] = self.csrf
        if origin:
            headers['Origin'] = origin
        with_closing = HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            with_closing.request('POST' if body is not None else 'GET', path,
                                 json.dumps(body) if body is not None else None, headers)
            response = with_closing.getresponse()
            return response.status, json.loads(response.read())
        finally:
            with_closing.close()

    def ok(self, path, auth, body=None, receipt=None):
        code, payload = self.call(path, auth, body, receipt)
        self.assertEqual(code, 200, payload)
        return payload

    def request(self, **changes):
        return {**dict(request_id=uuid4().hex, workspace=self.workspace, cwd=str(self.project), role='execution',
                       title='本机只读任务', sandbox='read_only', prompt='读取 probe.txt'), **changes}

    def wait(self, predicate):
        until = monotonic() + 10
        while monotonic() < until:
            if value := predicate():
                return value
            sleep(.04)
        self.fail('前台协作夹具未达到预期状态')

    def status(self, row):
        return self.ok(f'{PATH}/{row["id"]}', self.owner, receipt=row['receipt_token'])

    def wait_for_state(self, row, *states):
        return self.wait(lambda: state if (state := self.status(row))['status'] in states else None)

    def hold_agent(self):
        row = self.ok(PATH, self.owner, self.request(prompt='等待取消'))
        self.wait(lambda: self.spawn.call_args and
                  Path(self.spawn.call_args.args[0]['env']['TMPDIR'], 'abort-ready').is_file())
        return row

    def cancel(self, row):
        return self.ok(f'{PATH}/{row["id"]}/cancel', self.owner, {}, row['receipt_token'])

    def methods(self):
        return [call.args[3] for call in self.rpc.call_args_list]

    def test_real_http_without_window_runs_once_and_returns_a_private_receipt(self):
        if not shutil.which('sandbox-exec'):
            self.skipTest('需要 macOS sandbox-exec')
        body = self.request(role_id='ui', role_name='前端界面搭档')
        prior_revision = self.app.v2.revision
        self.assertEqual(self.app.auth.sessions, {})
        row = self.ok(PATH, self.owner, body)
        route = f'{PATH}/{row["id"]}'
        duplicate = self.ok(PATH, self.owner, body)
        self.assertEqual((duplicate['id'], duplicate['receipt_token']), (row['id'], row['receipt_token']))
        self.assertEqual(self.call(PATH, self.owner, {**body, 'prompt': '替换内容'})[0], 409)
        self.assertGreater(self.app.v2.revision, prior_revision)
        self.assertEqual(self.call(route, self.owner, receipt='wrong')[0], 409)
        result = self.wait_for_state(row, 'succeeded', 'failed')
        self.assertEqual(result['status'], 'succeeded', result)
        self.assertEqual(result['result']['text'], self.marker)
        self.assertEqual(result['result']['exit_code'], 0)
        self.assertEqual(result['result']['read_files'], [str(self.project / 'probe.txt')])
        self.assertEqual((result['role_id'], result['role_name'], result['role']), ('ui', '前端界面搭档', 'execution'))
        self.assertEqual(self.app.auth.sessions, {})
        self.assertFalse((self.project / 'must-not-exist.txt').exists())
        for _ in range(2):
            self.assertEqual(self.ok(route + '/confirm', self.owner, {})['status'], 'succeeded')
        self.assertEqual(self.call(route + '/confirm', self.owner, {'prompt': '替换'})[0], 409)
        self.assertEqual(self.call(f'{PATH}/{uuid4().hex}/confirm', self.owner, {})[0], 409)
        self.spawn.assert_called_once()

        window = self.dashboard_session()
        self.assertEqual(self.call(route, window, receipt=row['receipt_token'])[0], 403)
        self.assertEqual(self.call(route + '/confirm', window, {})[0], 403)
        history = self.ok(PATH, window)
        self.assertEqual(history['requests'], [])
        self.assertEqual(history['recent'], [dict(id=row['id'], title=body['title'], status='succeeded', error=None)])
        self.assertNotIn(self.marker, json.dumps(history))
        self.assertNotIn('receipt_token', json.dumps(history))

    def test_missing_native_login_returns_an_error_without_authentication_or_prompt(self):
        if not shutil.which('sandbox-exec'):
            self.skipTest('需要 macOS sandbox-exec')
        self.agy.write_text(ACP_FIXTURE.replace('LOGIN_AVAILABLE = True', 'LOGIN_AVAILABLE = False'), encoding='utf-8')
        row = self.ok(PATH, self.owner, self.request())
        result = self.wait_for_state(row, 'succeeded', 'failed')
        self.assertEqual(result['status'], 'failed', result)
        receipt = result['result']
        self.assertNotEqual(receipt['exit_code'], 0)
        self.assertEqual(self.methods(), ['initialize', 'session/new'])
        self.spawn.assert_called_once()
        self.assertIn('Antigravity', receipt['error'])
        self.assertIn('登录', receipt['error'])
        self.assertEqual(receipt['text'], '')
        self.assertIsNone(receipt['session_id'])
        self.assertNotIn('fixture-private-login-token', json.dumps(result))

    def test_upstream_location_warning_with_end_turn_is_not_a_successful_receipt(self):
        if not shutil.which('sandbox-exec'):
            self.skipTest('需要 macOS sandbox-exec')
        row = self.ok(PATH, self.owner, self.request(role='peer', prompt='UPSTREAM_LOCATION_BLOCK'))
        result = self.wait_for_state(row, 'succeeded', 'failed')
        self.assertEqual(result['status'], 'failed', result)
        receipt = result['result']
        self.assertNotEqual(receipt['exit_code'], 0)
        self.assertRegex(receipt['error'], r'地区|区域|位置|location')
        self.assertEqual(receipt['text'], '')
        self.assertNotIn('isolation', receipt)
        self.assertNotIn('authenticate', self.methods())

    def test_two_signed_in_peer_requests_start_separate_sessions_without_authentication(self):
        if not shutil.which('sandbox-exec'):
            self.skipTest('需要 macOS sandbox-exec')
        receipts = []
        for _ in range(2):
            brief = '本轮独立 Brief ' + uuid4().hex
            row = self.ok(PATH, self.owner, self.request(role='peer', prompt='PEER_FIXTURE\n' + brief))
            result = self.wait_for_state(row, 'succeeded', 'failed')
            self.assertEqual(result['status'], 'succeeded', result)
            receipt = result['result']
            self.assertTrue(receipt['session_id'])
            self.assertEqual(receipt['isolation'], 'brief_only')
            self.assertEqual(receipt['text'], brief)
            receipts.append(receipt)
        self.assertNotEqual(receipts[0]['session_id'], receipts[1]['session_id'])
        self.assertEqual(self.methods(), ['initialize', 'session/new', 'session/prompt', 'session/close'] * 2)
        self.assertEqual(self.spawn.call_count, 2)
        jobs = [call.args[0] for call in self.spawn.call_args_list]
        self.assertTrue(all(job['cwd'].name == 'empty-workspace' for job in jobs))
        self.assertNotEqual(jobs[0]['cwd'], jobs[1]['cwd'])
        temporary = [Path(job['env']['TMPDIR']) for job in jobs]
        self.assertNotEqual(*temporary)
        self.assertTrue(all(not path.exists() for path in temporary))

    def test_invalid_scope_authentication_source_and_csrf_do_not_launch_acp(self):
        for changes in (dict(role='owner'), dict(sandbox='workspace_write'), dict(cwd=str(self.home)),
                        dict(cwd=str(self.project / 'excluded')), dict(task_id='another', node_id='other')):
            self.assertEqual(self.call(PATH, self.owner, self.request(**changes))[0], 409)
        self.assertEqual(self.call(PATH, self.owner, self.request(), csrf=False)[0], 403)
        self.assertEqual(self.call(PATH, self.owner, self.request(), origin='https://fixture.invalid')[0], 403)
        self.assertEqual(self.call(PATH, None, self.request())[0], 401)
        self.assertEqual(self.call(PATH, self.dashboard_session(), self.request())[0], 403)
        self.spawn.assert_not_called()

    def test_serial_queue_skips_cancelled_and_offline_requests_then_advances(self):
        if not shutil.which('sandbox-exec'):
            self.skipTest('需要 macOS sandbox-exec')
        timeline = [monotonic()]
        self.app.foreground.clock = lambda: timeline[0]
        active = self.hold_agent()
        old = self.ok(PATH, self.owner, self.request(title='将离线的请求'))
        cancelled = self.ok(PATH, self.owner, self.request(title='将取消的请求'))
        self.assertEqual(self.ok(f'{PATH}/{old["id"]}/confirm', self.owner, {})['status'], 'pending')
        self.assertEqual(self.call(f'{PATH}/{cancelled["id"]}/cancel', self.owner, {}, 'wrong')[0], 409)
        self.assertEqual(self.cancel(cancelled)['status'], 'cancelled')
        self.spawn.assert_called_once()
        timeline[0] += 10
        self.assertEqual(self.status(active)['status'], 'running')
        timeline[0] += 15
        self.assertEqual(self.status(old)['status'], 'expired')
        pending = self.ok(PATH, self.owner, self.request(title='下一项有效请求'))
        self.assertEqual(self.status(pending)['status'], 'pending')
        self.assertEqual(self.cancel(active)['status'], 'cancelled')
        self.assertEqual(self.wait_for_state(pending, 'succeeded', 'failed')['status'], 'succeeded')
        self.assertEqual(self.spawn.call_count, 2)
        self.assertEqual(self.status(old)['status'], 'expired')
        self.assertEqual(self.status(cancelled)['status'], 'cancelled')

    def test_running_hard_deadline_expires_with_an_online_caller(self):
        if not shutil.which('sandbox-exec'):
            self.skipTest('需要 macOS sandbox-exec')
        timeline = [monotonic()]
        self.app.foreground.clock = lambda: timeline[0]
        active = self.hold_agent()
        for _ in range(29):
            timeline[0] += 10
            self.assertEqual(self.status(active)['status'], 'running')
        timeline[0] += 10
        result = self.status(active)
        self.assertEqual(result['status'], 'expired')
        self.assertIn('超时', result['result']['error'])
        self.wait(lambda: self.app.foreground.operator is None)

    def test_peer_runs_in_empty_cwd_and_only_receives_frozen_brief(self):
        if not shutil.which('sandbox-exec'):
            self.skipTest('需要 macOS sandbox-exec')
        archive = self.home / '.gemini/antigravity-cli/brain/history.txt'
        archive.parent.mkdir(parents=True)
        archive.write_text('原生历史哨兵')
        draft = self.project / 'Owner草稿.txt'
        draft.write_text('Owner草稿哨兵')
        contents = ['PEER_FIXTURE', '仅来自本轮 Brief ' + uuid4().hex, str(draft), str(archive),
                    str(self.state / 'runner.db'), str(self.project.parent / 'separate.txt')]
        body = self.request(role='peer', model='gemini-4-neon', effort='high', prompt='\n'.join(contents))
        row = self.ok(PATH, self.owner, body)
        result = self.wait_for_state(row, 'succeeded', 'failed')
        self.assertEqual(result['status'], 'succeeded', result)
        self.assertEqual(result['result']['isolation'], 'brief_only')
        self.assertEqual(result['result']['text'], contents[1])
        self.assertEqual(result['result']['model_confirmed'], 'gemini-4-neon')
        self.assertEqual(result['result']['effort_confirmed'], 'high')
        self.assertEqual(self.spawn.call_args.args[0]['cwd'].name, 'empty-workspace')
        self.assertEqual(self.spawn.call_args.args[0]['env']['HOME'], str(self.home))

    def test_sandbox_denies_access_to_keychain_and_helper_to_an_unrelated_process(self):
        if not shutil.which('sandbox-exec'):
            self.skipTest('需要 macOS sandbox-exec')
        keychain = self.home / 'Library/Keychains/login.keychain-db'
        keychain.parent.mkdir(parents=True)
        keychain.write_text('合成哨兵')
        with tempfile.TemporaryDirectory() as folder:
            temporary = Path(folder).resolve()
            cwd = temporary / 'empty-workspace'
            cwd.mkdir()
            # A real exec chain lets the designated reader start before checking its own limits.
            launcher = '/usr/bin/env'
            reader = str(Path(sys.executable).resolve())
            profile = self.app.direct._foreground_agy_profile(cwd, temporary, original=self.project, reader=True)
            profile += keychain_profile(launcher, keychain, reader)
            script = '''
from pathlib import Path
import subprocess
import sys

try:
    Path(sys.argv[1]).read_bytes()
except PermissionError:
    pass
else:
    raise AssertionError('普通进程能读取模拟钥匙串')
try:
    subprocess.run(['/usr/bin/security', 'help'], capture_output=True, check=False, timeout=2)
except PermissionError:
    pass
else:
    raise AssertionError('普通进程能启动 security')
print('started; keychain and helper both denied')
'''
            result = subprocess.run(['/usr/bin/sandbox-exec', '-p', profile, launcher,
                                     reader, '-I', '-B', '-c', script, str(keychain)],
                                    cwd=cwd, capture_output=True, text=True, timeout=8)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), 'started; keychain and helper both denied')

    def test_closing_cancels_active_and_queued_requests_without_starting_another(self):
        if not shutil.which('sandbox-exec'):
            self.skipTest('需要 macOS sandbox-exec')
        active = self.hold_agent()
        queued = self.ok(PATH, self.owner, self.request())
        self.assertEqual(self.status(queued)['status'], 'pending')
        self.app.foreground.close()
        do_not_queue = self.call(PATH, self.owner, self.request())
        self.assertEqual(do_not_queue[0], 409)
        for row in (active, queued):
            receipt = self.status(row)
            self.assertEqual(receipt['status'], 'cancelled')
            self.assertNotEqual(receipt['result']['exit_code'], 0)
        self.spawn.assert_called_once()

    def test_peer_tool_attempt_and_unavailable_model_fail_without_result(self):
        if not shutil.which('sandbox-exec'):
            self.skipTest('需要 macOS sandbox-exec')
        for body, error in (
            (self.request(role='peer', prompt='PEER_TOOL_PROBE'), '工具调用'),
            (self.request(role='peer', model='gemini-4-neon', effort='max'), '模型或思考档位'),
        ):
            row = self.ok(PATH, self.owner, body)
            result = self.wait_for_state(row, 'failed')
            self.assertIn(error, result['result']['error'])
            self.assertEqual(result['result']['text'], '')
            self.assertNotIn('isolation', result['result'])
            self.wait(lambda: self.app.foreground.operator is None)

    def test_partial_and_unverified_peer_receipts_cannot_become_successful(self):
        self.app.foreground.run = Mock(side_effect=[
            {'text': '未结束'}, {'text': '回答', 'session_id': uuid4().hex},
        ])
        for role, error in (('execution', '会话 ID'), ('peer', '独立隔离')):
            row = self.ok(PATH, self.owner, self.request(role=role))
            result = self.wait_for_state(row, 'succeeded', 'failed')
            self.assertEqual(result['status'], 'failed')
            self.assertIn(error, result['result']['error'])
            self.assertEqual(result['result']['text'], '')

    def test_cli_gets_its_acp_receipt_without_window_and_without_confirmation(self):
        if not shutil.which('sandbox-exec'):
            self.skipTest('需要 macOS sandbox-exec')
        client = CTClient(self.state, self.app.v2.workspace)
        with patch('runner.v2.client.BASE_URL', f'http://127.0.0.1:{self.port}'):
            result = request_foreground(lambda: client, cwd=self.project, prompt='读取 probe.txt',
                                        title='端到端测试', role='execution', sandbox='read_only')
        self.assertEqual((result.exit_code, result.text), (0, self.marker))
        self.assertTrue(result.session_id)
        self.assertEqual(self.app.auth.sessions, {})
        self.spawn.assert_called_once()

    def test_app_and_feishu_nodes_are_validated_again_before_start(self):
        if not shutil.which('sandbox-exec'):
            self.skipTest('需要 macOS sandbox-exec')

        def task_request(entry):
            task = self.app.v2.open_or_get_task(title=f'{entry} 只读委派', workspace=self.workspace,
                                               owner='codex', entry_type=entry)
            node = self.app.v2.start_node(task['id'], key='mechanical_execution', title=f'{entry} 搭档',
                                          role='mechanical_execution', actor='antigravity', tool='antigravity',
                                          tier='execution', sandbox='read_only')
            return self.request(task_id=task['id'], node_id=node['id'])

        active = self.hold_agent()
        requests = {}
        for entry in ('app', 'feishu'):
            body = task_request(entry)
            requests[entry] = self.ok(PATH, self.owner, body)
            replay = self.ok(PATH, self.owner, {**body, 'request_id': uuid4().hex})
            self.assertEqual(replay['id'], requests[entry]['id'])
            self.assertEqual(self.status(requests[entry])['status'], 'pending')
        self.app.v2.finish_node(requests['app']['node_id'], status='cancelled')
        self.spawn.assert_called_once()
        self.cancel(active)
        self.assertEqual(self.wait_for_state(requests['app'], 'failed')['result']['text'], '')
        result = self.wait_for_state(requests['feishu'], 'succeeded', 'failed')
        self.assertEqual(result['status'], 'succeeded', result)
        self.assertEqual(result['result']['text'], self.marker)
        self.assertEqual(self.spawn.call_count, 2)
        followup = self.ok(PATH, self.owner, task_request('app'))
        result = self.wait_for_state(followup, 'succeeded', 'failed')
        self.assertEqual(result['status'], 'succeeded', result)
        self.assertEqual(result['result']['text'], self.marker)
        self.assertEqual(self.spawn.call_count, 3)
        self.assertEqual(self.app.auth.sessions, {})

    def test_queued_request_cannot_run_after_its_directory_is_replaced(self):
        if not shutil.which('sandbox-exec'):
            self.skipTest('需要 macOS sandbox-exec')
        active = self.hold_agent()
        original = self.project / 'nested'
        original.mkdir()
        pending = self.ok(PATH, self.owner, self.request(cwd=str(original)))
        self.assertEqual(self.status(pending)['status'], 'pending')
        original.rename(self.project / 'previous-nested')
        original.mkdir()
        self.cancel(active)
        result = self.wait_for_state(pending, 'succeeded', 'failed')
        self.assertEqual(result['status'], 'failed')
        self.assertIn('目录已变更', result['result']['error'])
        self.spawn.assert_called_once()
