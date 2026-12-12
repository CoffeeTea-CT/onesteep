"""直接对话只读 Bot的权限、绑定与进程生命周期回归。"""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from runner.v2.adapters import CodexRunner, TurnResult
from runner.v2.direct_partners import run_direct_bot
from runner.v2.workspace_collaboration import SNAPSHOT_ENV
from runner.v2.role_library import library_settings, save_library
from runner.v2.workspace_registry import WorkspaceRegistry


class DirectPartnerTests(TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory(prefix='direct-readonly-partner-tests-'))
        self.base = Path(temp).resolve()
        home = self.base / 'home'
        home.mkdir()
        self.enterContext(patch.dict(os.environ, {
            'HOME': str(home), 'TMPDIR': str(self.base), 'CODEX_HOME': str(self.base / 'codex'),
            'PATH': '/usr/bin:/bin:/usr/sbin:/sbin',
        }, clear=True))
        self.root = self.base / 'tool-root'
        self.root.mkdir()
        self.cwd = self.base / 'project'
        self.cwd.mkdir()
        self.data = self.base / 'runner'
        self.store = SimpleNamespace(data_dir=self.data)
        self.registry = WorkspaceRegistry(self.root, self.data)
        self.entry = self.registry.bind(str(self.cwd))
        self.cancelled = Event()

    def target(self, kind='agent', identifier='codex', *, cwd=None, owner='dsh'):
        return run_direct_bot(self.store, self.registry, self.entry, cwd or self.cwd, owner,
                                  {'kind': kind, 'id': identifier}, '只分析本轮输入 synthetic-task', self.cancelled)

    def roles(self, kind='peer', agent='claude_code'):
        current = library_settings(self.registry)
        value = current['settings']
        value['partner_roles'] = {'audit': {'name': '核对', 'kind': kind}}
        value['role_defaults'] = {'audit': dict(agent=agent, model='fixture-model', effort='medium', fast_mode=False)}
        return save_library(self.registry, value, current['revision'])

    def test_named_role_reloads_current_binding_and_does_not_reuse_owner_context(self):
        self.roles()
        # 陈旧任务即使还在环境里，也不能改变本机对话的角色和模型。
        with (patch.dict(os.environ, {SNAPSHOT_ENV: 'invalid', 'STEEP_TASK_ID': 'other-task',
                                      'STEEP_NODE_ID': 'other-node'}),
              patch('runner.v2.direct_partners.agent_binary', return_value='/fixture/claude'),
              patch('runner.v2.direct_partners.ClaudeCodeRunner') as factory):
            runner = factory.return_value
            runner.new_session.return_value = str(uuid4())
            runner.run.return_value = TurnResult(text='真实返回值', session_id=runner.new_session.return_value,
                                                 model_confirmed=None, transcript_path='/fixture/private-session.jsonl')
            result = self.target('role', 'audit')
            turn = runner.run.call_args.args[0]
        self.assertEqual(result['text'], '真实返回值')
        self.assertIsNone(result['model_confirmed'])
        self.assertNotIn('private-session', json.dumps(result))
        self.assertEqual((turn.actor, turn.model, turn.effort), ('claude_code', 'fixture-model', 'medium'))
        self.assertEqual((turn.sandbox, turn.independent, turn.subagent_role), ('read_only', True, 'peer'))
        self.assertFalse(turn.resume)
        self.assertIsNone(turn.collaboration)
        self.assertEqual((turn.add_dirs, turn.image_paths), ((), ()))
        self.assertEqual((turn.cwd, turn.workspace_root, turn.data_dir), (self.cwd, self.cwd, self.data))
        self.assertTrue(turn.prompt.startswith('你是本轮独立只读 Bot。'))
        self.assertIn('synthetic-task', turn.prompt)
        runner.release_node.assert_called_once_with(turn.node_id)

    def test_named_role_inherits_target_and_sends_only_default_perspective_read_only(self):
        saved = self.roles(kind='execution', agent='codex')
        settings = saved['settings']
        settings['partner_roles']['audit'].update(purpose='比对记录', deliverable='逐条差异')
        save_library(self.registry, settings, saved['revision'])
        with (patch('runner.v2.direct_partners.agent_binary', return_value='/fixture/codex'),
              patch('runner.v2.direct_partners.CodexRunner') as factory):
            runner = factory.return_value
            runner.run.return_value = TurnResult(text='完成', session_id=str(uuid4()))
            self.assertEqual(self.target('role', 'audit', owner='claude_code')['exit_code'], 0)
            self.assertEqual(self.target('role', 'audit')['exit_code'], 0)
            turn = runner.run.call_args.args[0]
        self.assertEqual((turn.model, turn.sandbox, turn.independent), ('fixture-model', 'read_only', True))
        self.assertIn('比对记录', turn.prompt)
        self.assertIn('具体动作和交付由本轮任务', turn.prompt)
        self.assertNotIn('逐条差异', turn.prompt)

    def test_direct_agent_uses_native_model_and_existing_independent_permission_profile(self):
        with (patch('runner.v2.direct_partners.agent_binary', return_value='/fixture/codex'),
              patch('runner.v2.direct_partners.CodexRunner') as factory):
            runner = factory.return_value
            runner.run.return_value = TurnResult(text='本机答复', session_id=str(uuid4()))
            self.assertEqual(self.target()['exit_code'], 0)
            turn = runner.run.call_args.args[0]
        self.assertEqual((turn.model, turn.effort, turn.fast_mode), (None, None, False))
        self.assertEqual((turn.independent, turn.sandbox), (True, 'read_only'))
        command = CodexRunner('/fixture/codex').command(turn)
        self.assertNotIn('-m', command)
        self.assertNotIn('--dangerously-bypass-approvals-and-sandbox', command)
        self.assertTrue(any('permissions.steep_independent.filesystem=' in arg and
                            str(self.data / 'device.json') in arg and str(self.data / 'runner.db') in arg
                            for arg in command))
        self.assertIn('permissions.steep_independent.network={enabled=false}', command)

    def test_extra_parameters_disabled_roles_cross_scope_and_unavailable_fail_before_start(self):
        with patch('runner.v2.direct_partners.agent_binary') as binary:
            for target in ({'kind': 'agent', 'id': 'bash'}, {'kind': 'agent', 'id': 'codex', 'model': 'spoof'},
                           {'kind': 'role', 'id': 'owner'}, {'kind': 'agent', 'id': 'codex', 'sandbox': 'workspace_write'}):
                with self.subTest(target=target):
                    result = run_direct_bot(self.store, self.registry, self.entry, self.cwd, 'dsh',
                                                target, '测试', self.cancelled)
                    self.assertNotEqual(result['exit_code'], 0)
                    self.assertEqual(result['text'], '')
            saved = self.roles()
            blank = dict(saved['settings'], partner_roles={}, role_defaults={}, default_roles={})
            save_library(self.registry, blank, saved['revision'])
            self.assertIn('已移除', self.target('role', 'audit')['error'])
            self.assertIn('主 Agent', self.target(owner='untrusted')['error'])
            self.assertIn('工作区', self.target(cwd=self.base)['error'])
            binary.assert_not_called()
            binary.return_value = None
            self.assertIn('本机不可用', self.target()['error'])
            binary.return_value = str(self.cwd / 'fake-codex')
            self.assertIn('工作区内的可执行文件', self.target()['error'])

    def test_unbinding_during_turn_stops_native_runner_and_rejects_late_output(self):
        started, released = Event(), Event()
        with (patch('runner.v2.direct_partners.agent_binary', return_value='/fixture/codex'),
              patch('runner.v2.direct_partners.CodexRunner') as factory,
              patch('runner.v2.direct_partners._POLL_SECONDS', .01)):
            runner = factory.return_value

            def run(turn, observe):
                started.set()
                released.wait(2)
                return TurnResult(text='迟到的输出不能采信', session_id=str(uuid4()))

            runner.run.side_effect = run
            runner.stop_node.side_effect = lambda node: released.set()
            values = []
            worker = Thread(target=lambda: values.append(self.target()), daemon=True)
            worker.start()
            self.assertTrue(started.wait(1))
            self.registry.unbind(self.entry['id'])
            worker.join(2)
            self.assertFalse(worker.is_alive())
            runner.stop_node.assert_called_once()
            self.assertIn('工作区已解绑', values[0]['error'])
            self.assertEqual(values[0]['text'], '')

    def _fake_program(self):
        base = self.base
        pid_file = base / 'started-pid'
        script = base / 'isolated-process.py'
        script.write_text(f'import os,time\nopen({str(pid_file)!r}, "w").write(str(os.getpid()))\ntime.sleep(60)\n')
        return pid_file, script

    def test_cancelling_before_popen_prevents_a_late_spawn(self):
        pid_file, script = self._fake_program()
        building, may_launch, stop_recorded = Event(), Event(), Event()

        class DelayedCodex(CodexRunner):
            def command(self, turn):
                building.set()
                may_launch.wait(2)
                return [sys.executable, '-B', str(script)]

            def stop_node(self, identifier):
                super().stop_node(identifier)
                stop_recorded.set()

        runner = DelayedCodex('/fixture/codex')
        with (patch('runner.v2.direct_partners.agent_binary', return_value='/fixture/codex'),
              patch('runner.v2.direct_partners.CodexRunner', return_value=runner) as factory,
              patch('runner.v2.direct_partners._POLL_SECONDS', .01)):
            self.cancelled.set()
            self.assertEqual(self.target()['exit_code'], 130)
            factory.assert_not_called()
            self.cancelled.clear()
            values = []
            worker = Thread(target=lambda: values.append(self.target()), daemon=True)
            worker.start()
            try:
                self.assertTrue(building.wait(1))
                self.cancelled.set()
                self.assertTrue(stop_recorded.wait(1))
            finally:
                may_launch.set()
                worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(values[0]['exit_code'], 130)
            self.assertFalse(pid_file.exists())

    def test_timeout_ends_and_reaps_an_actual_child_process(self):
        pid_file, script = self._fake_program()

        class SyntheticCodex(CodexRunner):
            def command(self, turn):
                return [sys.executable, '-B', str(script)]

        runner = SyntheticCodex('/fixture/codex')
        with (patch('runner.v2.direct_partners.agent_binary', return_value='/fixture/codex'),
              patch('runner.v2.direct_partners.CodexRunner', return_value=runner),
              patch('runner.v2.direct_partners._TURN_SECONDS', .8),
              patch('runner.v2.direct_partners._POLL_SECONDS', .02)):
            result = self.target()
        self.assertTrue(pid_file.exists())
        self.assertEqual(result['exit_code'], 124)
        self.assertIn('超时', result['error'])
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)
        self.assertEqual(runner._processes, {})

    def test_antigravity_uses_fresh_trusted_broker_client_and_honors_cancel(self):
        self.roles(agent='antigravity')
        with (patch('runner.v2.direct_partners.agent_binary', return_value='/fixture/agy'),
              patch('runner.v2.direct_partners.CTClient') as client,
              patch('runner.v2.direct_partners.request_foreground') as request):
            def relay(factory, **fields):
                self.assertEqual(fields['cwd'], self.cwd)
                self.assertEqual(fields['workspace'], self.entry['id'])
                self.assertEqual((fields['role'], fields['role_id'], fields['sandbox']), ('peer', 'audit', 'read_only'))
                self.assertEqual((fields['model'], fields['effort']), ('fixture-model', 'medium'))
                self.assertNotIn('task_id', fields)
                self.assertNotIn('node_id', fields)
                self.assertIs(factory(), client.return_value)
                self.assertFalse(fields['abort']())
                self.cancelled.set()
                self.assertTrue(fields['abort']())
                return TurnResult(text='迟到结果', session_id=str(uuid4()), isolation='brief_only')

            request.side_effect = relay
            result = self.target('role', 'audit')
            client.assert_called_once_with(self.data, self.root)
        self.assertEqual(result['exit_code'], 130)
        self.assertEqual(result['text'], '')
        self.assertIsNone(result['session_id'])

    def test_missing_receipt_fields_and_adaptor_exceptions_are_explicit_failures(self):
        with (patch('runner.v2.direct_partners.agent_binary', return_value='/fixture/codex'),
              patch('runner.v2.direct_partners.CodexRunner') as factory):
            runner = factory.return_value
            runner.run.side_effect = [TurnResult(text='缺会话'), RuntimeError('native stack private')]
            first, second = self.target(), self.target()
        self.assertIn('会话 ID', first['error'])
        self.assertIn('无法完成只读执行', second['error'])
        self.assertNotIn('native stack', json.dumps(second))
        for result in (first, second):
            self.assertEqual(result['exit_code'], 2)
            self.assertEqual(result['text'], '')
