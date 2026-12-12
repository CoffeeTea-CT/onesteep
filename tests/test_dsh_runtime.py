from dataclasses import replace
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from runner.util import RunnerError
from runner.v2.adapters import AgentTurn
from runner.v2.dsh_runtime import DshRunner, _Acp, dsh_catalog
from runner.v2.dsh_sessions import dsh_history, dsh_session_id, dsh_sessions

SESSION_ID = 'session-22222222-2222-4222-8222-222222222222'
BARE_ID = '33333333-3333-4333-8333-333333333333'


class DshRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ct-dsh-test-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / 'home'
        self.dsh = self.home / '.dsh'
        self.cwd = self.root / 'workspace'
        for directory in (self.dsh, self.cwd, self.root / 'tmp', self.root / 'codex'):
            directory.mkdir(parents=True)
        env = dict(HOME=str(self.home), TMPDIR=str(self.root / 'tmp'), DSH_HOME=str(self.dsh),
                   CODEX_HOME=str(self.root / 'codex'), PATH='/usr/bin:/bin', DSH_SESSION_ID='parent-session')
        environment = patch.dict(os.environ, env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.turn = AgentTurn('synthetic task', self.cwd, 'task', 'node', 'dsh', 'owner', 'read_only',
                              {}, self.root / 'data', 'work', model='mock/x/mock-model', effort='high')
        self.observed = []

    def executable(self, code):
        fixture = self.root / 'dsh-fixture.py'
        interpreter = self.root / 'python'
        interpreter.symlink_to(sys.executable)
        fixture.write_text(
            '#!' + str(interpreter) + '\nimport json, os, signal, sys, time\nfrom pathlib import Path\n' +
            'SID = ' + repr(SESSION_ID) + '\nBARE = ' + repr(BARE_ID) + '\n' +
            textwrap.dedent(code), encoding='utf-8')
        fixture.chmod(0o700)
        return fixture

    def observe_managed(self, *, pid=None, session_id=None, text=None, usage=None, read_files=None,
                        partial_output=None, model_confirmed=None, effort_confirmed=None):
        self.observed.append({k: v for k, v in locals().copy().items() if k != 'self' and v is not None})

    def test_headless_native_resume_read_evidence_and_compatible_observer(self):
        mock = self.executable("""
            assert sys.argv[1:3] == ['--profile', 'headless']
            patch = Path(sys.argv[4])
            assert patch.stat().st_mode & 0o777 == 0o600
            profiles = {row['id']: row['config'] for row in json.loads(patch.read_bytes())}
            assert profiles['agent-default-model'] == {'provider':'mock','model':'x/mock-model','reasoningEffort':'high'}
            assert profiles['permission']['presets']['read-only']['sandbox'] == 'read-only'
            assert '--approval-policy' in sys.argv and 'never' in sys.argv
            assert '--permission-mode' in sys.argv and 'read-only' in sys.argv
            assert '--add-dir' not in sys.argv and 'DSH_SESSION_ID' not in os.environ
            assert os.environ['STEEP_TASK_OWNER'] == 'dsh' and os.environ['STEEP_TASK_ID'] == 'task'
            prompt = sys.stdin.read()
            assert prompt.endswith('synthetic task') and 'ct agents' in prompt
            if '--session-id' in sys.argv:
                assert sys.argv[sys.argv.index('--session-id') + 1] == SID
            for row in (
                {'type': 'session', 'sessionId': SID},
                {'type': 'thinking', 'text': 'fixture thought'},
                {'type': 'tool_call', 'callId': 'read1', 'tool': 'read_file', 'input': {'path': 'AGENTS.md'}},
                {'type': 'tool_result', 'callId': 'read1', 'status': 'completed'},
                {'type': 'text', 'text': 'fixture reply'},
                {'type': 'status', 'phase': 'step_end', 'usage': {'inputTokens': 8, 'outputTokens': 2}},
                {'type': 'final', 'sessionId': SID, 'text': 'fixture reply', 'reason': {'kind': 'completed'}},
            ):
                print(json.dumps(row), flush=True)
        """)
        runner = DshRunner(mock, home=self.home)
        first = runner.run(self.turn, self.observe_managed)
        self.assertEqual((first.session_id, first.exit_code, first.text), (SESSION_ID, 0, 'fixture reply'))
        self.assertEqual(first.read_files, [str(self.cwd / 'AGENTS.md')])
        self.assertEqual(first.usage, {'input_tokens': 8, 'output_tokens': 2})
        second = runner.run(replace(self.turn, session_id=SESSION_ID, resume=True), self.observe_managed)
        self.assertEqual(second.session_id, first.session_id)
        self.assertEqual(sum(value.get('session_id') == SESSION_ID for value in self.observed), 1)

    def test_workflow_stop_uses_process_group_interrupt(self):
        mock = self.executable("""
            def stop(sig, frame):
                raise SystemExit(130)
            signal.signal(signal.SIGINT, stop)
            print(json.dumps({'type': 'session', 'sessionId': SID}), flush=True)
            while True:
                time.sleep(1)
        """)
        runner = DshRunner(mock, home=self.home)
        started, done = Event(), Event()
        out = []

        def observe(**facts):
            if facts.get('session_id'):
                started.set()

        def run():
            try:
                out.append(runner.run(self.turn, observe))
            finally:
                done.set()

        thread = Thread(target=run, daemon=True)
        thread.start()
        try:
            self.assertTrue(started.wait(4))
            runner.stop_node(self.turn.node_id)
            self.assertTrue(done.wait(4))
            self.assertEqual((out[0].session_id, out[0].exit_code), (SESSION_ID, 130))
        finally:
            runner.stop()
            thread.join(timeout=2)

    def test_acp_image_turn_preserves_native_binding_read_paths_and_observations(self):
        picture = self.cwd / 'synthetic.png'
        picture.write_bytes(b'fixture')
        mock = self.executable("""
            assert sys.argv[1:3] == ['--profile', 'acp']
            config = {row['id']: row['config'] for row in json.loads(Path(sys.argv[4]).read_bytes())}
            assert os.environ['STEEP_TASK_OWNER'] == 'dsh' and 'STEEP_TASK_ID' not in os.environ
            assert config['sandbox-policy']['additionalWritableRoots'] == [os.getcwd()]
            options = [{'id': 'model', 'currentValue': json.dumps(['mock','x/mock-model'])},
                       {'id': 'reasoning_effort', 'currentValue': 'high'}]
            def emit(response):
                print(json.dumps({'jsonrpc':'2.0',**response}), flush=True)
            for line in sys.stdin:
                request = json.loads(line)
                params = request.get('params')
                method = request['method']
                if method == 'initialize':
                    result = {'agentCapabilities': {'promptCapabilities': {'image': True}}}
                elif method == 'session/new':
                    assert params['cwd'] == os.getcwd()
                    result = {'sessionId': BARE, 'configOptions': options}
                elif method == 'session/prompt':
                    assert params['sessionId'] == BARE and params['prompt'][1] == {
                        'type': 'image', 'mimeType': 'image/png', 'data': 'Zml4dHVyZQ=='}
                    emit({'method':'session/update','params':{'sessionId':BARE,'update':{
                        'sessionUpdate':'agent_message_chunk','content':{'text':'ACP reply'}}}})
                    emit({'method':'session/update','params':{'sessionId':BARE,'update':{
                        'sessionUpdate':'usage_update','used':12_000,'size':200_000}}})
                    emit({'method':'session/update','params':{'sessionId':BARE,'update':{
                        'sessionUpdate':'tool_call_update','toolCallId':'edit1','status':'completed','kind':'edit',
                        'locations':[{'path':'notes.md'}],'content':[{'type':'diff','path':'notes.md'}]}}})
                    result = {'stopReason':'end_turn'}
                elif method == 'session/close':
                    assert params['sessionId'] == BARE
                    result = {}
                else:
                    raise AssertionError(method)
                emit({'id':request['id'],'result':result})
        """)
        runner = DshRunner(mock, home=self.home)
        result = runner.run(replace(self.turn, task_id='', sandbox='workspace_write',
                                    image_paths=(str(picture),), add_dirs=(str(self.cwd),)),
                            lambda **facts: self.observed.append(facts))
        self.assertEqual((result.session_id, result.text, result.exit_code), (BARE_ID, 'ACP reply', 0))
        event, = [item['tool_event'] for item in self.observed if 'tool_event' in item]
        self.assertEqual((event['kind'], event['locations'], event['content']),
                         ('edit', [{'path': 'notes.md'}], [{'type': 'diff', 'path': 'notes.md'}]))
        self.assertEqual((result.model_confirmed, result.effort_confirmed), ('mock/x/mock-model', 'high'))
        self.assertIn({'partial_output': 'ACP reply'}, self.observed)
        self.assertIn({'context_usage': {'used_tokens': 12_000, 'limit_tokens': 200_000, 'percent': 6}}, self.observed)

    def test_acp_write_lock_reports_how_to_release_session(self):
        error = {'message': 'Session rejected', 'data': {
            'details': 'Session is ALREADY OWNED BY AN ACTIVE WRITE HANDLE'}}
        process = SimpleNamespace(stdin=StringIO(), stdout=[json.dumps({'id': 1, 'error': error})])
        with self.assertRaises(RunnerError) as raised:
            _Acp(process, self.fail).request('session/resume', {})
        self.assertEqual(str(raised.exception),
                         '这条 DSH 会话正被另一个 DeepSeek Harness 窗口占用，请在原窗口切走或关闭该会话后重试')

    def test_acp_native_error_uses_redacted_summary_or_fallback(self):
        details = 'Invalid model, api_key=test-fixture-key ' + 'x' * 180
        redacted = 'Invalid model, api_key=[已隐藏] '
        for error, expected in (
            ({'message': 'Request rejected', 'data': {'details': details}},
             'DeepSeek Harness 拒绝 session/prompt：' + redacted + 'x' * (180 - len(redacted))),
            ({'message': 'Model unavailable', 'data': {'details': '  '}},
             'DeepSeek Harness 拒绝 session/prompt：Model unavailable'),
            ({'code': -32603}, 'DeepSeek Harness 拒绝 session/prompt，请检查原会话状态、工作目录和模型配置'),
        ):
            with self.subTest(expected=expected):
                process = SimpleNamespace(stdin=StringIO(), stdout=[json.dumps({'id': 1, 'error': error})])
                with self.assertRaises(RunnerError) as raised:
                    _Acp(process, self.fail).request('session/prompt', {})
                self.assertEqual(str(raised.exception), expected)

    def test_native_sessions_use_projection_and_stream_only_requested_history(self):
        import zstandard

        def fixture(session_id, name, events, corrupt=False):
            folder = self.dsh / 'sessions' / name / session_id
            folder.mkdir(parents=True)
            log = folder / 'session.v4.jsonl.zstd'
            log.write_bytes(b'invalid' if corrupt else b''.join(zstandard.ZstdCompressor().compress(
                (json.dumps(event) + '\n').encode('utf-8')) for event in events))
            return log

        other = self.root / 'other'
        image = b'native-image-fixture'
        digest = sha256(image).hexdigest()
        asset = self.dsh / 'attachments/objects' / digest[:2] / digest
        asset.parent.mkdir(parents=True)
        asset.write_bytes(image)
        main = fixture(SESSION_ID, 'work', [
            {'type': 'session', 'version': 4, 'id': SESSION_ID, 'cwd': str(self.cwd), 'agentPreset': 'native'},
            {'type': 'user/message', 'surfaceOp': 'append', 'data': {'source': {'kind': 'user'}, 'content': [
                {'type': 'text', 'text': 'probe'}, {'type': 'image', 'attachment': {
                    'attachmentId': 'sha256:' + digest, 'mediaType': 'image/png', 'bytes': len(image)}}]}},
            {'type': 'user/message', 'surfaceOp': 'append', 'data': {'source': {'kind': 'runtime-context'},
             'content': [{'type': 'text', 'text': 'internal fixture'}]}},
            {'type': 'request/header', 'data': {'header': {'config': {
                'provider': 'mock', 'model': 'x/mock-model', 'reasoningEffort': 'high'}}}},
            {'type': 'assistant/message', 'surfaceOp': 'append', 'data': {'message': {'content': [
                {'type': 'reasoning', 'text': 'reasoning'}, {'type': 'text', 'text': 'answer'}]}}},
        ])
        project = self.dsh / 'storages/session_projcache/sessions' / (SESSION_ID + '.json')
        project.parent.mkdir(parents=True)
        project.write_text(json.dumps(dict(version=7, record=dict(identity={'cwd': str(self.cwd)}, rows={
            'title': {'val': 'native title'}, 'agentPreset': {'val': 'native'}}))), encoding='utf-8')
        fixture(BARE_ID, 'other', [{'type': 'session', 'id': BARE_ID, 'cwd': str(other)}])
        fixture('session-99999999-9999-4999-8999-999999999999', 'corrupt', [], corrupt=True)
        self.assertEqual({row['session_id'] for row in dsh_sessions(self.home)}, {SESSION_ID, BARE_ID})
        with patch('runner.v2.dsh_sessions._records', side_effect=AssertionError('列表解压了会话')):
            self.assertEqual([row['title'] for row in dsh_sessions(self.home, cwd=self.cwd)], ['native title'])
        detail = dsh_history(SESSION_ID, self.home)
        self.assertEqual(detail['transcript_path'], str(main))
        self.assertFalse(detail['headless_compatible'])
        self.assertEqual([(m['role'], m['text']) for m in detail['messages']], [('user', 'probe'), ('assistant', 'answer')])
        self.assertTrue(detail['messages'][0]['images'][0].startswith('data:image/png;base64,'))
        self.assertEqual((detail['model'], detail['effort']), ('mock/x/mock-model', 'high'))
        self.assertTrue(dsh_session_id(BARE_ID))
        self.assertFalse(dsh_session_id('../unknown'))

    def test_catalog_only_projects_models_and_keeps_native_gateway_ids(self):
        profile = self.dsh / 'profiles/desktop/cordis.patch.yml'
        profile.parent.mkdir(parents=True)
        profile.write_text("""
- id: agent-default-model
  config: {provider: mock, model: x/mock-model, reasoningEffort: high}
- id: llm-pi-ai
  config:
    providers:
      mock:
        baseURL: https://fixture.invalid
        apiKey: test-secret
        models:
          - id: x/mock-model
            name: Mock Model
            reasoningEfforts: {"off": off, high: high}
            input: [text, image]
- id: unrelated
  config: !!js 'do not execute'
""", encoding='utf-8')
        with patch('runner.v2.dsh_runtime.dsh_executable', return_value='/opt/mock/dsh'):
            catalog = dsh_catalog(self.home)
        self.assertEqual((catalog['default_model'], catalog['default_effort']), ('mock/x/mock-model', 'high'))
        self.assertEqual(catalog['models'][0]['efforts'], ['off', 'high'])
        self.assertTrue(catalog['models'][0]['supports_images'])
        self.assertNotIn('test-secret', repr(catalog))
        self.assertNotIn('fixture.invalid', repr(catalog))

    @unittest.skipUnless(Path('/usr/bin/sandbox-exec').is_file(), '需要 macOS Seatbelt')
    def test_independent_profile_fences_workspace_and_native_sessions(self):
        runner = DshRunner(home=self.home)
        turn = replace(self.turn, independent=True, subagent_role='peer', sandbox='workspace_write')
        patch_file = runner._patch(turn, 'headless', self.root, {}, {}, [])
        rows = {row['id']: row for row in json.loads(patch_file.read_bytes())}
        self.assertEqual(rows['permission']['config']['defaultPreset'], 'read-only')
        self.assertEqual(rows['session-persistence-jsonl']['config']['root'], str(self.root / 'sessions'))
        self.assertTrue(rows['session-projection-cache']['disabled'])
        command = runner._private_command(turn, ['isolated-dsh'])
        self.assertEqual(command[0], '/usr/bin/sandbox-exec')
        self.assertIn(str(self.cwd), command[2])
        self.assertIn(str(self.dsh / 'sessions'), command[2])
        self.assertIn('deny file-read*', command[2])
        self.assertIn('deny file-write*', command[2])
