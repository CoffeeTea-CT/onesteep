"""直接对话使用原生权限，升级凭据和目录授权按本轮核验。"""
from contextlib import nullcontext
from dataclasses import replace
import json
import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from runner.codex_appserver import CodexAppServer, CodexAppServerProtocolError
from runner.util import RunnerError
from runner.v2.adapters import AgentTurn, ClaudeCodeRunner, CodexRunner
from runner.v2.collab_cli import _delegation_write_dirs
from runner.v2.direct_chat import DirectChat
from runner.v2.dsh_runtime import DshRunner


class DirectPermissionsTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home, self.root, self.cwd = (self.base / name for name in ('home', 'root', 'project'))
        for folder in (self.home, self.root, self.cwd):
            folder.mkdir()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), CODEX_HOME=str(self.home / '.codex'),
                                     TMPDIR=str(self.base), PATH='/usr/bin:/bin:/usr/sbin:/sbin'))
        store = SimpleNamespace(workspace=self.root, data_dir=self.base / 'data', lock=RLock())
        self.direct = DirectChat(store, codex='/fixture/codex', claude='/fixture/claude', home=self.home)
        self.direct.agy = '/fixture/agy'
        self.entry = self.direct.registry.bind(str(self.cwd))
        self.scope = str(uuid4())

    def job(self, mode, *, thread_id=None):
        folder = str(self.base / 'explicit-folder')
        return dict(id='run', cwd=self.cwd, workspace=self.entry['id'], workspace_root=self.cwd, thread_id=thread_id,
                    directories=[folder], permission_mode=mode, text='合成文本', model='follow_client',
                    effort=None, files=[], cancel=Event(), fast_mode=False)

    def test_full_access_requires_native_window_and_unsupported_mode_rejected_before_launch(self):
        for agent in ('codex', 'claude_code', 'dsh', 'antigravity'):
            body = dict(agent=agent, workspace=self.entry['id'], permission_mode='full_access', text='合成文本')
            with patch('runner.v2.direct_chat.local_models') as catalog:
                with self.assertRaisesRegex(RunnerError, '本机对话窗口'):
                    self.direct.send(body, self.scope)
                with self.assertRaisesRegex(RunnerError, '本机对话窗口'):
                    self.direct.send(body, 'invalid-window', window_handoff=True)
                catalog.assert_not_called()
        with self.assertRaisesRegex(RunnerError, '本机对话窗口'):
            self.direct.send(dict(agent='claude_code', permission_mode='workspace_write'), self.scope)
        for agent, mode in (('antigravity', 'workspace_write'), ('antigravity', 'read_only'), ('codex', [])):
            with self.assertRaisesRegex(RunnerError, '不支持'):
                self.direct.send(dict(agent=agent, permission_mode=mode), self.scope, window_handoff=True)

    def test_codex_follows_current_native_desktop_policy_on_new_and_resumed_turns(self):
        codex = self.home / '.codex'
        codex.mkdir(exist_ok=True)
        db = sqlite3.connect(codex / '.codex-global-state.sqlite')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE settings (scope TEXT, key TEXT, value TEXT, PRIMARY KEY (scope,key))')
        owner = 'a' * 64
        db.execute('INSERT INTO settings VALUES (?,?,?)',
                   ('global', 'electron-renderer-content-owner', json.dumps(owner)))
        native_scope = 'electron-owner-atoms:' + owner
        body = dict(agent='codex', permission_mode='follow_native', text='合成测试')
        with self.assertRaisesRegex(RunnerError, '本机对话窗口'):
            self.direct.send(body, self.scope)

        for mode, sandbox, reviewer in (
            ('guardian-approvals', 'workspace-write', 'auto_review'),
            ('auto', 'workspace-write', 'user'),
            ('full-access', 'danger-full-access', 'user'),
        ):
            db.execute('INSERT OR REPLACE INTO settings VALUES (?,?,?)',
                       (native_scope, 'permission-selection-by-host-id:local',
                        json.dumps(dict(kind='agent-mode', agentMode=mode))))
            db.commit()
            for thread in (None, str(uuid4())):
                with self.subTest(mode=mode, thread=thread), patch('runner.v2.direct_chat.CodexAppServer') as factory:
                    factory.return_value.run_turn.return_value = dict(status='completed', text='')
                    self.direct._run_codex(self.job('follow_native', thread_id=thread))
                    args = factory.return_value.run_turn.call_args.kwargs
                    self.assertEqual((args['sandbox'], args['approvals_reviewer'], args['thread_id']),
                                     (sandbox, reviewer, thread))
                    self.assertEqual(args['approval_policy'], 'never' if mode == 'full-access' else 'on-request')
                    self.assertIsNone(args['verify_writable_roots'])

    def test_dsh_original_full_permission_never_resumes_without_a_matching_explicit_choice(self):
        sid = str(uuid4())
        history = dict(sandbox_mode='danger-full-access', approval_policy='never')
        thread = dict(workspace=self.entry['id'], cwd=str(self.cwd), _history=history)
        body = dict(agent='dsh', workspace=self.entry['id'], thread_id=sid, text='合成文本')
        catalog = {'dsh': dict(default_model='follow_client', default_effort=None, fast_mode=False,
                               available=True, models=[])}
        with patch.object(self.direct, '_get', return_value=thread), \
             patch('runner.v2.direct_chat.local_models', return_value=catalog) as models, \
             patch('runner.v2.direct_chat.Thread'):
            for mode in ('default', 'read_only', 'workspace_write'):
                with self.assertRaisesRegex(RunnerError, '原会话使用完全权限'):
                    self.direct.send(dict(body, permission_mode=mode), self.scope, window_handoff=True)
            with self.assertRaisesRegex(RunnerError, '本机对话窗口'):
                self.direct.send(dict(body, permission_mode='full_access'), self.scope)
            history['approval_policy'] = 'ask'
            with self.assertRaisesRegex(RunnerError, '原会话未使用完全权限'):
                self.direct.send(dict(body, permission_mode='full_access'), self.scope, window_handoff=True)
            models.assert_not_called()
            history['approval_policy'] = 'never'
            receipt = self.direct.send(dict(body, permission_mode='full_access'), self.scope, window_handoff=True)
            job = self.direct.jobs.pop(receipt['run_id'])
            self.assertEqual((job['permission_mode'], job['thread_id']), ('full_access', sid))

    def test_dsh_default_checks_restored_permission_again_before_prompt(self):
        sid = str(uuid4())
        turn = AgentTurn(prompt='合成文本', cwd=self.cwd, task_id='', node_id='run', actor='dsh', tier='owner',
                         sandbox='workspace_write', model_policy={}, data_dir=self.base / 'data', tool_account='local',
                         session_id=sid, resume=True)
        runner = DshRunner(home=self.home)
        with patch.object(runner, '_process', return_value=nullcontext(Mock())), \
             patch('runner.v2.dsh_runtime.dsh_history', side_effect=[
                 dict(cwd=str(self.cwd), sandbox_mode='workspace-write'),
                 dict(cwd=str(self.cwd), sandbox_mode='danger-full-access', approval_policy='never'),
             ]), patch('runner.v2.dsh_runtime._Acp') as acp:
            rpc = acp.return_value.request
            rpc.return_value = {}
            with self.assertRaisesRegex(RunnerError, '未确认本轮所选权限'):
                runner._run_acp([], turn, Mock(), dict(DSH_PERMISSION_MODE='workspace-write'), {})
            self.assertEqual([call.args[0] for call in rpc.call_args_list], ['initialize', 'session/resume'])

    def test_explicit_codex_directory_grants_do_not_include_ancestors_of_individual_files(self):
        loose = self.base / 'loose'
        folder = self.base / 'explicit-folder'
        loose.mkdir()
        folder.mkdir()
        attached_file = loose / 'item.md'
        attached_file.touch()
        paths = [(attached_file, 'file'), (folder, 'dir')]
        self.direct.files.authorize(self.scope, [str(attached_file), str(folder)])
        catalog = {'codex': dict(default_model='follow_client', default_effort=None, fast_mode=False,
                                 available=True, models=[])}
        body = dict(agent='codex', workspace=self.entry['id'], text='合成文本',
                    context_paths=[dict(path=str(path), kind=kind) for path, kind in paths])
        with patch('runner.v2.direct_chat.local_models', return_value=catalog), \
             patch('runner.v2.direct_chat.Thread'):
            for mode, expected in (('default', [str(loose), str(folder)]), ('workspace_write', [str(folder)]),
                                   ('full_access', [str(folder)])):
                receipt = self.direct.send(dict(body, permission_mode=mode), self.scope, window_handoff=True)
                job = self.direct.jobs.pop(receipt['run_id'])
                self.assertEqual(job['directories'], expected)
                self.assertEqual(job['permission_mode'], mode)
                self.assertIn(str(attached_file), job['text'])

    def test_scoped_write_uses_bound_root_for_nested_conversation_and_delegation(self):
        nested = self.cwd / 'subproject'
        nested.mkdir()
        work = nested / 'module'
        work.mkdir()
        catalog = {'codex': dict(default_model='follow_client', default_effort=None, fast_mode=False,
                                 available=True, models=[])}
        thread = dict(workspace=self.entry['id'], cwd=str(work))
        body = dict(agent='codex', workspace=self.entry['id'], thread_id=str(uuid4()), text='合成文本')
        with patch.object(self.direct, '_get', return_value=thread), \
             patch('runner.v2.direct_chat.local_models', return_value=catalog), \
             patch('runner.v2.direct_chat.Thread'):
            for mode, expected in (('default', [str(self.cwd)]), ('workspace_write', [str(self.cwd)]),
                                   ('read_only', [])):
                receipt = self.direct.send(dict(body, permission_mode=mode), self.scope)
                self.assertEqual(self.direct.jobs.pop(receipt['run_id'])['directories'], expected)

        with patch.dict(os.environ, STEEP_BOUND_WORKSPACE=str(nested)):
            self.assertEqual(_delegation_write_dirs('read_only', self.entry, work), ())
            extra = _delegation_write_dirs('workspace_write', self.entry, work)
        self.assertEqual(extra, (str(nested),))
        turn = AgentTurn('合成文本', work, 'task', 'run', 'codex', 'execution', 'workspace_write',
                         {}, self.base / 'data', 'local', add_dirs=extra)
        codex = CodexRunner('/fixture/codex').command(turn)
        self.assertIn('sandbox_workspace_write.writable_roots=' + json.dumps(extra), codex)
        claude = ClaudeCodeRunner('/fixture/claude').command(replace(turn, actor='claude_code', session_id=str(uuid4())))
        self.assertEqual(claude[claude.index('--add-dir') + 1], str(nested))

    def test_codex_permission_parameter_and_roots_on_new_or_resumed_conversation(self):
        sid = str(uuid4())
        for mode, sandbox in (('default', 'workspace-write'), ('read_only', 'read-only'),
                              ('workspace_write', 'workspace-write'), ('full_access', 'danger-full-access')):
            for resume in (None, sid):
                with self.subTest(mode=mode, resume=resume), patch('runner.v2.direct_chat.CodexAppServer') as factory:
                    job = self.job(mode, thread_id=resume)
                    factory.return_value.run_turn.return_value = dict(status='completed', text='')
                    self.direct._run_codex(job)
                    kwargs = factory.return_value.run_turn.call_args.kwargs
                    self.assertEqual((kwargs['sandbox'], kwargs['approval_policy'], kwargs['thread_id']),
                                     (sandbox, 'never', resume))
                    self.assertTrue(kwargs['verify_sandbox'])
                    self.assertEqual(kwargs['verify_writable_roots'], job['directories'])
                    reported = factory.call_args.kwargs['flags']
                    self.assertEqual(any(flag.startswith('sandbox_workspace_write.writable_roots=') for flag in reported),
                                     sandbox == 'workspace-write')

    def test_explicit_codex_permission_is_verified_before_turn(self):
        sid = str(uuid4())
        response = dict(thread=dict(id=sid), sandbox=dict(type='workspaceWrite', writableRoots=[str(self.cwd)]),
                        approvalPolicy='never')
        server = CodexAppServer('/fixture/codex', self.cwd, None)
        server.process = Mock()
        for sandbox, roots in (('read-only', [str(self.cwd)]), ('workspace-write', []),
                              ('danger-full-access', [str(self.cwd)])):
            with patch.object(server, 'request', return_value=response) as request:
                with self.assertRaises(CodexAppServerProtocolError):
                    server.run_turn('合成文本', None, None, thread_id=sid, sandbox=sandbox,
                                    approval_policy='never', verify_writable_roots=roots)
                request.assert_called_once()
                self.assertEqual(request.call_args.args[0], 'thread/resume')

    def test_claude_uses_native_modes_tools_and_directories_with_existing_session(self):
        sid = str(uuid4())
        for mode, native in (('default', 'dontAsk'), ('read_only', 'plan'),
                             ('workspace_write', 'acceptEdits'), ('full_access', 'bypassPermissions')):
            with self.subTest(mode=mode), patch.object(self.direct, '_spawn', return_value=(Mock(), Mock())) as spawn, \
                 patch.object(self.direct, '_receive', return_value=dict(type='result', result=None)):
                job = self.job(mode, thread_id=sid)
                self.direct._run_claude(job)
                command = spawn.call_args.args[1]
                self.assertEqual(command[command.index('--permission-mode') + 1], native)
                self.assertEqual(command[command.index('--resume') + 1], sid)
                self.assertEqual(command[command.index('--add-dir') + 1], job['directories'][0])
                restricted = mode in ('read_only', 'workspace_write')
                self.assertEqual('--restricted' in command, restricted)
                self.assertEqual('--strict-mcp-config' in command, restricted)
                if restricted:
                    tools = command[command.index('--tools') + 1].split(',')
                    self.assertEqual('Write' in tools, mode == 'workspace_write')
                    self.assertNotIn('Bash', tools)

    def test_antigravity_default_and_read_history_do_not_skip_permissions(self):
        for mode in ('default', 'full_access'):
            for interactive in (False, True):
                with patch.object(self.direct, '_spawn', return_value=(Mock(), Mock())) as spawn, \
                     patch.object(self.direct, '_agy_rpc'):
                    job = self.job(mode)
                    self.direct._agy_start(job, interactive=interactive)
                    command = spawn.call_args.args[1]
                    self.assertEqual('--dangerously-skip-permissions' in command, interactive and mode == 'full_access')
                    self.assertEqual('--sandbox=false' in command, interactive and mode == 'full_access')
                    self.assertEqual('--add-dir' in command, interactive)
