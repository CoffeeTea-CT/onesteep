"""前台协作协议、配置和后台交接的隔离回归。"""
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from dataclasses import asdict
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
import sys
from uuid import uuid4
import unittest
from unittest.mock import Mock, patch

from runner import RunnerError
from runner.v2.adapters import AgentTurn, ClaudeCodeRunner, CodexRunner, TurnResult
from runner.v2.collab_cli import FOREGROUND_PATH, request_foreground
from runner.v2.ct_cli import main
from runner.v2.workflow_engine import WorkflowEngine
from runner.v2.workflows import validate_role_configs
from runner.v2.role_library import library_settings, save_library
from runner.v2.workspace_collaboration import discover_agents, load_collaboration
from runner.v2.workspace_registry import WorkspaceRegistry

MODEL = 'gemini-4-carbon'
AG = dict(agent='antigravity', model=MODEL, effort='medium', fast_mode=False)


class ForegroundCollaborationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='ct-front-cli-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.data = self.root / 'data'
        self.cwd = self.root / 'ordinary'
        self.cwd.mkdir()
        isolation = patch.dict(os.environ, dict(HOME=str(self.home), TMPDIR=str(self.root),
                                                CODEX_HOME=str(self.root / 'codex')), clear=True)
        isolation.start()
        self.addCleanup(isolation.stop)
        self.registry = WorkspaceRegistry(self.root, self.data)
        self.entry = self.registry.bind(str(self.cwd))
        self.prefix = ['--data-dir', str(self.data), '--workspace-root', str(self.root)]

    def cli(self, *args):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            code = main([*self.prefix, *args])
        return code, output.getvalue(), error.getvalue()

    def publish_roles(self, execution=AG, peer=AG):
        roles = dict(execution=dict(kind='execution', name='执行搭档'), peer=dict(kind='peer', name='方案搭档'))
        settings = dict(version=1, default_owner=None, owners={}, partner_roles=roles,
                        role_defaults=dict(execution=execution, peer=peer), default_roles={'execution': 'execution'})
        return save_library(self.registry, settings, library_settings(self.registry)['revision'])

    def test_user_role_binding_supports_antigravity_as_read_only_partner(self):
        saved = self.publish_roles()
        settings = load_collaboration(self.entry, registry=self.registry)
        self.assertEqual(settings['role_defaults']['execution'], {**AG, 'trigger': ''})
        self.assertEqual(settings['default_roles'], {'execution': 'execution'})
        self.assertTrue(Path(saved['source']).is_file())
        with self.assertRaises(RunnerError):
            validate_role_configs({'owner': AG}, partial=True)
        self.assertEqual(validate_role_configs({'peer': AG}, partial=True), {'peer': AG})
        discovered = next(a for a in discover_agents(self.home) if a['id'] == 'antigravity')
        self.assertFalse(discovered['background'])
        self.assertFalse(discovered['delegation_requires_confirmation'])
        self.assertEqual(discovered['delegation_access'], ['read_only'])

    def test_generic_delegate_and_exec_return_only_the_acp_receipt(self):
        self.publish_roles()
        result = TurnResult(text='本机委派输出', session_id=str(uuid4()), model_confirmed=MODEL)
        with patch.dict(os.environ, STEEP_TASK_ID='task-without-parent'), \
                patch('runner.v2.workspace_collaboration.agent_binary', return_value='/synthetic/agy'), \
                patch('runner.v2.collab_cli.request_foreground', return_value=result) as request:
            code, output, error = self.cli('delegate', '--workspace', self.entry['id'], '--agent',
                                           'antigravity', '--prompt', '检查', '--model', MODEL, '--effort', 'medium')
            self.assertEqual((code, error), (0, ''))
            self.assertEqual(json.loads(output)['session_id'], result.session_id)
            self.assertEqual(request.call_args.kwargs['model'], MODEL)
            code, output, error = self.cli('exec', '--caller', 'codex', '--cwd', str(self.cwd), '--sandbox', 'read_only',
                                           '--json', '检查')
            self.assertEqual((code, error), (0, ''))
            self.assertEqual(json.loads(output)['output'], result.text)
            self.assertEqual(request.call_count, 2)
            self.assertEqual(request.call_args.kwargs['role'], 'execution')
            self.assertEqual(request.call_args.kwargs['sandbox'], 'read_only')
            self.assertEqual(request.call_args.kwargs['workspace'], self.entry['id'])
            for call in request.call_args_list:
                self.assertIsNone(call.kwargs['task_id'])
                self.assertIsNone(call.kwargs['node_id'])

    def test_brief_delegation_requires_verified_isolation_and_refuses_write(self):
        self.publish_roles()
        request_id = uuid4().hex
        raw = dict(text='# 模拟独立方案', session_id=str(uuid4()), model_confirmed=MODEL, effort_confirmed='medium')
        with patch('runner.v2.workspace_collaboration.agent_binary', return_value='/synthetic/agy'), \
                patch('runner.v2.client.CTClient') as client:
            client.return_value.headers = {}
            args = ('delegate', '--role', 'peer', '--mode', 'brief',
                    '--cwd', str(self.cwd), '--prompt', '独立方案')
            client.return_value._http.side_effect = [
                dict(id=request_id, receipt_token='receipt'), dict(status='succeeded', result=raw), {}]
            code, output, error = self.cli(*args)
            self.assertNotEqual(code, 0)
            self.assertIn('盲写', json.loads(output)['error'])
            client.return_value._http.side_effect = [dict(id=request_id, receipt_token='receipt'),
                dict(status='succeeded', result={**raw, 'isolation': 'brief_only'})]
            code, output, error = self.cli(*args)
            self.assertEqual(code, 0)
            self.assertIn('已提交', error)
            self.assertEqual(json.loads(output)['text'], raw['text'])
            self.assertEqual(json.loads(output)['isolation'], 'brief_only')
            body = json.loads(client.return_value._http.call_args_list[-2].args[1])
            self.assertEqual(body['role'], 'peer')
            self.assertNotIn('.agent/workspace-entry.md', body['prompt'])
            client.reset_mock()
            code, output, error = self.cli('exec', '--caller', 'codex', '--cwd', str(self.cwd), '--write', '写入')
            self.assertNotEqual(code, 0)
            self.assertIn('只读', error)
            client.assert_not_called()

    def test_generic_peer_persists_optional_native_selection_and_requires_isolation(self):
        self.publish_roles()
        result = TurnResult(text='只读答案', session_id=str(uuid4()), isolation='brief_only')
        with patch('runner.v2.workspace_collaboration.agent_binary', return_value='/synthetic/agy'), \
                patch('runner.v2.collab_cli.request_foreground', return_value=result) as request:
            code, output, error = self.cli('delegate', '--workspace', self.entry['id'], '--role', 'peer',
                                           '--prompt', '检查 Brief')
            self.assertEqual((code, error), (0, ''))
            self.assertEqual(json.loads(output)['isolation'], 'brief_only')
            self.assertEqual(request.call_args.kwargs['model'], MODEL)

    def test_broker_waits_for_terminal_acp_result_and_uses_private_receipt_header(self):
        request_id = uuid4().hex
        client = Mock(headers={'Authorization': 'Bearer fake-local'})
        client._http.side_effect = [dict(id=request_id, status='pending', receipt_token='secret-receipt'),
                                    dict(status='pending'), dict(status='running'),
                                    dict(status='succeeded', result=dict(text='原生结果', session_id=str(uuid4()),
                                             model_confirmed=MODEL, effort_confirmed='medium', exit_code=0,
                                             read_files=[str(self.cwd / 'fixture.md')]))]
        notice = Mock()
        with patch('time.sleep'):
            result = request_foreground(lambda: client, cwd=self.cwd, prompt='检查', title='任务',
                                        role='execution', sandbox='read_only', model='follow_client',
                                        on_wait=notice)
        notice.assert_called_once()
        api_calls = client._http.call_args_list
        self.assertEqual(api_calls[0].args[0], FOREGROUND_PATH)
        body = json.loads(api_calls[0].args[1])
        self.assertNotIn('model', body)
        self.assertEqual(body['sandbox'], 'read_only')
        self.assertEqual(len(api_calls), 4)
        self.assertEqual({call.args[0] for call in api_calls[1:]}, {f'{FOREGROUND_PATH}/{request_id}'})
        self.assertEqual(client.headers['X-Runner-Delegation'], 'secret-receipt')
        self.assertNotIn('secret-receipt', json.dumps(asdict(result)))
        self.assertEqual((result.text, result.model_confirmed), ('原生结果', MODEL))
        self.assertEqual(result.read_files, [str(self.cwd / 'fixture.md')])

    def test_abort_cancels_without_transcript_and_offline_has_no_local_fallback(self):
        request_id = uuid4().hex
        client = Mock(headers={})
        client._http.side_effect = [dict(id=request_id, status='pending', receipt_token='receipt'), {}]
        fields = dict(cwd=self.cwd, prompt='任务', title='任务', role='execution', sandbox='read_only')
        result = request_foreground(lambda: client, **fields, abort=lambda: True)
        self.assertEqual(result.exit_code, 130)
        self.assertIsNone(result.session_id)
        self.assertEqual(client._http.call_args.args, (f'{FOREGROUND_PATH}/{request_id}/cancel', b'{}'))
        client.reset_mock()
        client._http.side_effect = ConnectionRefusedError
        with self.assertRaisesRegex(RunnerError, '启动本机 App'):
            request_foreground(lambda: client, **fields)
        client._local.assert_not_called()

    def test_background_execution_queues_waits_and_can_cancel_without_runner(self):
        store = Mock(workspace=self.root, data_dir=self.data, lock=RLock())
        store._tx.side_effect = nullcontext
        task = dict(workspace=self.entry['id'], status='running')
        store._task.return_value = task
        store._node.return_value = dict(status='running', title='只读工作')
        engine = WorkflowEngine(store, runners={})
        result = TurnResult(text='通过 ACP 返回')
        turn = AgentTurn('只读工作', self.cwd, 'task', 'agy-node', 'antigravity', 'execution',
                         'read_only', {}, self.data, 'work', model=MODEL, effort='medium')

        def wait(_client_factory, **options):
            self.assertEqual((options['workspace'], options['task_id'], options['node_id']),
                             (self.entry['id'], 'task', 'agy-node'))
            self.assertFalse(options['abort']())
            options['on_wait']()
            task['status'] = 'cancelled'
            self.assertTrue(options['abort']())
            return result

        with patch('runner.v2.collab_cli.request_foreground', side_effect=wait) as requested:
            self.assertIs(engine._execute(turn), result)
        requested.assert_called_once()
        self.assertIn('等待本机执行', store.update_node.call_args.kwargs['text'])

    def test_peer_only_receives_frozen_brief_and_blocks_unsupported_image_first(self):
        store = Mock(workspace=self.root, data_dir=self.data, lock=RLock())
        engine = WorkflowEngine(store, runners={})
        ctx = dict(role_configs={'peer': AG}, frozen_brief='只给 Peer 的输入',
                   material={'items': []}, routing={'chat_mode': 'requirements'})
        engine._check_independent_peer(ctx, True)
        peer = engine._prompt(ctx, 'plan_peer', {}, False)
        owner = engine._prompt(ctx, 'plan_owner', {}, False)
        self.assertTrue(peer.endswith(ctx['frozen_brief']))
        self.assertNotIn('.agent/workflows/', peer)
        self.assertIn('阅读工作区入口', owner)
        claims = [(dict(role='independent_plan', node_key=key), False) for key in ('plan_owner', 'plan_peer')]
        with patch.object(engine, '_next', side_effect=[(ctx, {}, claims), None]), \
                patch.object(engine, '_turn', side_effect=lambda ctx, node, prompt, resume: prompt), \
                patch.object(engine, '_execute', return_value=TurnResult(text='模拟方案')) as execute, \
                patch.object(engine, '_finish_plans'):
            engine.run_task('fixture')
        self.assertEqual({call.args[0] for call in execute.call_args_list}, {peer, owner})
        ctx['material']['items'].append({'kind': 'image'})
        with self.assertRaisesRegex(RunnerError, '无法安全传递图片'):
            engine._check_independent_peer(ctx, True)

    def test_follow_client_binding_saves_without_touching_global_worker(self):
        worker = self.home / '.codex/agents/luna-worker.toml'
        worker.parent.mkdir(parents=True)
        worker.write_text('name = "fixture"\n')
        original = worker.read_bytes()
        target = dict(agent='codex', model='follow_client', effort=None, fast_mode=False)
        self.publish_roles(execution=target)
        settings = load_collaboration(self.entry, registry=self.registry)
        self.assertEqual(settings['role_defaults']['execution'], {**target, 'trigger': ''})
        self.assertEqual(worker.read_bytes(), original)

    def test_follow_client_argv_keeps_native_defaults_and_read_only_isolation(self):
        from dataclasses import replace

        role = {'agent': 'codex', 'model': 'follow_client', 'effort': None, 'fast_mode': False}
        owner = validate_role_configs({'owner': role}, partial=True)['owner']
        self.assertEqual(owner, role)
        turn = AgentTurn('检查', self.cwd, 'task', 'node', 'codex', 'main',
                         'read_only', {'main': owner}, self.data, 'work', model=owner['model'], fast_mode=False)
        commands = [
            CodexRunner('/fake-codex').command(turn),
            CodexRunner('/fake-codex').command(replace(turn, independent=True, subagent_role='peer')),
            ClaudeCodeRunner('/fake-claude').command(replace(turn, actor='claude_code', session_id=str(uuid4()))),
        ]
        for command in commands:
            self.assertNotIn('follow_client', command)
            self.assertNotIn('-m', command)
            self.assertNotIn('--model', command)
            self.assertNotIn('--ignore-user-config', command)
            self.assertFalse(any('model_reasoning_effort=' in arg or 'service_tier=' in arg for arg in command))
        self.assertTrue(any('permissions.steep_independent' in arg for arg in commands[1]))

    def test_ct_exec_follow_client_starts_the_selected_native_cli_without_model_override(self):
        self.publish_roles(execution=dict(agent='codex', model='follow_client', effort=None, fast_mode=False))
        python = self.root / 'python'
        python.symlink_to(sys.executable)
        binary = self.home / '.local/bin/codex'
        binary.parent.mkdir(parents=True)
        binary.write_text(f'#!{python}\n' + '''
import json
import sys
assert 'follow_client' not in sys.argv and '-m' not in sys.argv
assert '--ignore-user-config' not in sys.argv and 'danger-full-access' in sys.argv
assert not any('model_reasoning_effort=' in arg or 'service_tier=' in arg for arg in sys.argv)
print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'fixture response'}}))
''')
        binary.chmod(0o700)
        code, output, error = self.cli('exec', '--caller', 'codex', '--cwd', str(self.cwd), '读任务书')
        self.assertEqual((code, output.strip(), error), (0, 'fixture response', ''))
