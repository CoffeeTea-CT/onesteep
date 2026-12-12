from contextlib import redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from runner import RunnerError
from runner.v2.role_library import library_settings, save_library
from runner.v2.adapters import AgentTurn, ClaudeCodeRunner, CodexRunner, TurnResult
from runner.v2.ct_cli import main
from runner.v2.workspace_collaboration import (SNAPSHOT_ENV, agent_environment, collaboration_snapshot,
                                               load_collaboration, save_for, settings_for)
from runner.v2.workspace_registry import WorkspaceRegistry


class WorkspaceCollaborationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ct-native-collaboration-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / 'home'
        self.data = self.root / 'data'
        self.workspace = self.root / 'project'
        for directory in (self.home, self.data, self.workspace, self.root / 'tmp', self.home / '.codex'):
            directory.mkdir(parents=True)
        environment = patch.dict(os.environ, dict(HOME=str(self.home), TMPDIR=str(self.root / 'tmp'),
                                                  CODEX_HOME=str(self.home / '.codex'),
                                                  PATH='/usr/bin:/bin'), clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.registry = WorkspaceRegistry(self.root, self.data)
        self.registered = self.registry.bind(str(self.workspace))
        self.settings = dict(library_settings(self.registry)['settings'],
                             partner_roles={'execution': dict(name='检查', kind='execution')},
                             role_defaults={'execution': dict(agent='codex', model=None, effort=None, fast_mode=False)})

    def test_binding_and_read_leave_folder_blank_save_is_atomic_versioned_and_workspace_scoped(self):
        first = settings_for(self.registry, self.registered['id'])
        self.assertEqual(list(self.workspace.iterdir()), [])
        self.assertFalse(first['persisted'])
        self.assertIsNone(first['settings']['default_owner'])
        edited = dict(first['settings'], default_owner='dsh')
        saved = save_for(self.registry, self.registered['id'], edited, first['revision'])
        self.assertEqual(saved['settings'], edited)
        self.assertEqual(load_collaboration(self.registered, registry=self.registry), edited)
        self.assertEqual(Path(saved['source']), self.data.parent / 'roles.json')
        self.assertEqual(list(self.workspace.iterdir()), [])
        with self.assertRaisesRegex(RunnerError, '已更新'):
            save_for(self.registry, self.registered['id'], edited, first['revision'])
        other_path = self.root / 'second'
        other = self.registry.bind(str(other_path), create=True)
        self.assertIsNone(load_collaboration(other, registry=self.registry)['default_owner'])
        self.assertEqual(list(other_path.iterdir()), [])

    def test_settings_reject_symlink_target_without_writing_outside_workspace(self):
        external = self.root / 'outside'
        external.mkdir()
        config_dir = self.workspace / '.steep'
        config_dir.symlink_to(external, target_is_directory=True)
        with self.assertRaises(RunnerError):
            settings_for(self.registry, self.registered['id'])
        self.assertEqual(list(external.iterdir()), [])
        config_dir.unlink()
        config_dir.mkdir()
        target = external / 'target'
        target.write_text('external', encoding='utf-8')
        (config_dir / 'roles.json').symlink_to(target)
        with self.assertRaises(RunnerError):
            settings_for(self.registry, self.registered['id'])
        self.assertEqual(target.read_text(), 'external')

    def test_portable_ct_without_running_app_acquires_native_workspaces(self):
        args = ['agents', '--cwd', str(self.workspace)]
        env = dict(os.environ, **agent_environment(self.data, self.root, workspace_path=self.workspace))
        process = subprocess.run([str(self.data / 'ct'), *args], env=env, cwd=self.workspace,
                                 text=True, capture_output=True, timeout=10)
        self.assertEqual(process.returncode, 0, process.stderr)
        result = json.loads(process.stdout)
        self.assertEqual(result['workspace']['id'], self.registered['id'])
        self.assertEqual({row['id'] for row in result['agents']}, {'codex', 'claude_code', 'dsh', 'antigravity'})
        self.assertEqual(result['delegation']['default_access'], 'read_only')
        self.assertEqual(result['delegation']['default_access_by_agent'], {'codex': 'danger_full_access'})

    def test_portable_launcher_refreshes_moved_package_and_preserves_foreign_launcher(self):
        launcher = self.data / 'steep'
        launcher.write_text('#!/bin/sh\n# Steep portable CLI (generated)\nexec /moved/python\n')
        launcher.chmod(0o700)
        agent_environment(self.data, self.root)
        self.assertNotIn('/moved/python', launcher.read_text())
        self.assertIn('runner.v2.ct_cli', launcher.read_text())
        installed = '#!/bin/sh\nexec /another/installed/ct "$@"\n'
        launcher.write_text(installed)
        agent_environment(self.data, self.root)
        self.assertEqual(launcher.read_text(), installed)

    def test_explicit_delegate_launches_one_agent_without_matrix_or_daemon(self):
        output = io.StringIO()
        arguments = ['--data-dir', str(self.data), '--workspace-root', str(self.root), 'delegate',
                     '--cwd', str(self.workspace), '--agent', 'codex', '--prompt', '模拟核查']
        receipt = TurnResult(text='核查完成', session_id=str(uuid4()))
        with redirect_stdout(output), patch('runner.v2.workspace_collaboration.agent_binary', return_value='/fake/bin'), \
                patch('runner.v2.adapters.CodexRunner.run', return_value=receipt) as run:
            self.assertEqual(main(arguments), 0)
        self.assertEqual(run.call_count, 1)
        turn, _ = run.call_args.args
        self.assertEqual((turn.cwd, turn.sandbox, turn.actor), (self.workspace, 'danger_full_access', 'codex'))
        self.assertIsNone(turn.model)
        self.assertEqual(json.loads(output.getvalue())['text'], '核查完成')

        with redirect_stdout(io.StringIO()), \
             patch('runner.v2.workspace_collaboration.agent_binary', return_value='/fake/bin'), \
             patch('runner.v2.adapters.CodexRunner.run', return_value=receipt) as run:
            self.assertEqual(main([*arguments, '--read-only']), 0)
        self.assertEqual(run.call_args.args[0].sandbox, 'read_only')

    def test_portable_ct_starts_a_configured_native_agent_process(self):
        local = self.home / '.local/bin'
        local.mkdir(parents=True)
        interpreter = self.root / 'python'
        interpreter.symlink_to(sys.executable)
        executable = local / 'codex'
        executable.write_text(f'#!{interpreter}\n' + '''
import json, os, sys
from pathlib import Path
assert '--ignore-user-config' not in sys.argv and '-m' not in sys.argv
assert 'danger-full-access' in sys.argv and 'approval_policy="never"' in sys.argv
assert os.environ['STEEP_SUBAGENT_ROLE'] == 'execution'
assert Path.cwd().name == 'project'
marker = Path('fixture-run-count')
with marker.open('a') as runs:
    runs.write('run\\n')
print(json.dumps({'type': 'thread.started', 'thread_id': 'ad0400d9-7244-456c-9285-3d640a797b34'}))
print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'mock checked'}}))
''', encoding='utf-8')
        executable.chmod(0o700)
        # 假进程验证 argv/环境和执行次数，核对 Codex 启动时收到的权限。
        env = dict(os.environ, **agent_environment(self.data, self.root, workspace_path=self.workspace))
        process = subprocess.run([str(self.data / 'ct'), 'delegate', '--agent', 'codex', '--prompt', 'fixture'],
                                 env=env, cwd=self.workspace, text=True, capture_output=True, timeout=10)
        self.assertEqual(process.returncode, 0, process.stderr + process.stdout)
        self.assertEqual(json.loads(process.stdout)['text'], 'mock checked')
        self.assertEqual((self.workspace / 'fixture-run-count').read_text(), 'run\n')

    def test_configured_role_delegates_from_explicit_cli_only(self):
        save_library(self.registry, self.settings, library_settings(self.registry)['revision'])
        output = io.StringIO()
        common = ['--data-dir', str(self.data), '--workspace-root', str(self.root)]
        view = ['--workspace', self.registered['id']]
        with redirect_stdout(output), patch('runner.v2.workspace_collaboration.agent_binary', return_value='/fake/bin'), \
                patch('runner.v2.adapters.CodexRunner.run', return_value=TurnResult(text='完成')) as run:
            self.assertEqual(main([*common, 'agents', *view]), 0)
            self.assertFalse(run.called)
            self.assertEqual(main([*common, 'delegate', *view, '--role', 'execution', '--prompt', '复核']), 0)
            self.assertEqual(run.call_count, 1)

    def test_managed_owner_continues_using_the_saved_task_snapshot_after_workspace_edit(self):
        initial = save_library(self.registry, self.settings, library_settings(self.registry)['revision'])
        self.settings = initial['settings']
        snapshot = collaboration_snapshot(self.settings)
        changed = dict(self.settings, role_defaults={'execution': dict(agent='claude_code', model=None, effort=None, fast_mode=False)})
        save_library(self.registry, changed, initial['revision'])
        common = ['--data-dir', str(self.data), '--workspace-root', str(self.root)]
        where = ['--workspace', self.registered['id']]
        local_env = {'STEEP_TASK_ID': 'task', 'STEEP_NODE_ID': 'node', 'STEEP_TASK_OWNER': 'dsh',
                     'STEEP_BOUND_WORKSPACE': str(self.workspace), SNAPSHOT_ENV: snapshot}
        output = io.StringIO()
        with patch.dict(os.environ, local_env), redirect_stdout(output), \
                patch('runner.v2.workspace_collaboration.agent_binary', return_value='/fake/bin'), \
                patch('runner.v2.adapters.CodexRunner.run', return_value=TurnResult(text='frozen mate')) as run:
            self.assertEqual(main([*common, 'agents', *where]), 0)
            self.assertEqual(json.loads(output.getvalue())['collaboration_source'], 'task_snapshot')
            self.assertEqual(json.loads(output.getvalue())['collaboration'], self.settings)
            self.assertEqual(main([*common, 'delegate', *where, '--role', 'execution', '--prompt', '复核']), 0)
            self.assertEqual(run.call_count, 1)

    def test_background_owner_uses_confirmed_native_project_trust_and_keeps_unattended_approval(self):
        turn = AgentTurn('执行', self.workspace, 'task', 'node', 'codex', 'main', 'workspace_write',
                         {}, self.data, 'personal', native_workspace=True, fast_mode=False)
        codex = CodexRunner('/fake/bin')
        normal = codex.command(turn)
        self.assertNotIn('--ignore-user-config', normal)
        self.assertIn('approval_policy="never"', normal)
        self.assertIn('hooks', normal)
        (self.home / '.codex/config.toml').write_text(
            f'[projects.{json.dumps(str(self.workspace))}]\ntrust_level = "trusted"\n', encoding='utf-8')
        trusted = codex.command(turn)
        self.assertNotIn('hooks', trusted)
        self.assertNotIn('-m', trusted)
        self.assertTrue(any('ct agents' in arg for arg in trusted))
        Claude = ClaudeCodeRunner('/fake/claude')
        claude_turn = replace(turn, actor='claude_code', session_id=str(uuid4()))
        self.assertIn('--setting-sources', Claude.command(claude_turn))
        (self.home / '.claude.json').write_text(json.dumps({'projects': {
            str(self.workspace): {'hasTrustDialogAccepted': True},
        }}))
        native = Claude.command(claude_turn)
        self.assertNotIn('--setting-sources', native)
        self.assertIn('dontAsk', native)
        self.assertNotIn('--dangerously-skip-permissions', native)
        isolated = Claude.command(replace(claude_turn, subagent_role='peer', independent=True, sandbox='read_only'))
        self.assertIn('--setting-sources', isolated)
        self.assertIn('plan', isolated)
        for native_workspace in (False, True):
            existing = replace(turn, native_workspace=native_workspace, resume=True, session_id=str(uuid4()))
            self.assertIn('resume', codex.command(existing))
            self.assertTrue(any('ct agents' in arg for arg in codex.command(existing)))
            existing_claude = replace(claude_turn, native_workspace=native_workspace, resume=True)
            self.assertIn('--resume', Claude.command(existing_claude))
            self.assertTrue(any('ct agents' in arg for arg in Claude.command(existing_claude)))
