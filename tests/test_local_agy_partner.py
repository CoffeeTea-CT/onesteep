"""本地委派的隔离配置、ACP 回执和工作区读回。"""
import json
import os
from pathlib import Path
from queue import Queue
import subprocess
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from runner.v2.legacy_roles import LEGACY_CONFIG_DIRECTORY
from runner.v2.adapters import TurnResult
from runner.v2.agy_partner_access import AgyACP, run_local_agy_partner


class LocalAgyPartnerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.home, self.workspace = self.base / 'home', self.base / 'workspace'
        self.cwd = self.workspace / 'project'
        self.excluded = self.cwd / 'secondary-project'
        self.excluded.mkdir(parents=True)
        self.runtime = self.base / 'temporary'
        self.runtime.mkdir()
        self.binary = self.home / '.gemini/bin/agy'
        self.binary.parent.mkdir(parents=True)
        self.binary.write_text('#!/usr/bin/false\n', encoding='utf-8')
        self.binary.chmod(0o700)
        for mocked in (
            patch.object(tempfile, 'tempdir', str(self.runtime)),
            patch.dict(os.environ, {'HOME': str(self.home), 'TMPDIR': str(self.runtime),
                                    'CODEX_HOME': str(self.base / 'codex'), 'GEMINI_API_KEY': 'fixture-only'}, clear=True),
            patch.object(AgyACP, '_spawn', side_effect=self.spawn),
            patch.object(AgyACP, '_write', side_effect=self.write),
            patch.object(AgyACP, '_terminate'),
        ):
            mocked.start()
            self.addCleanup(mocked.stop)
        self.stream = Queue()
        self.process = Mock()
        self.process.poll.return_value = None
        self.cancelled = Event()
        self.calls = []
        self.session = str(uuid4())
        self.marker = '本地夹具 ' + uuid4().hex
        self.mode = 'success'

    def start(self, **kwargs):
        arguments = dict(workspace_root=self.workspace, cwd=self.cwd, home=self.home, role='peer',
                         prompt='冻结 Brief', nested_boundaries=(self.excluded,), cancelled=self.cancelled)
        arguments.update(kwargs)
        return run_local_agy_partner(**arguments)

    def spawn(self, job, command):
        self.job = job
        self.assertEqual(command[:2], ['/usr/bin/sandbox-exec', '-p'])
        self.assertEqual(command[3:6], [str(self.binary), 'acp', '--sandbox'])
        self.assertNotIn('--dangerously-skip-permissions', command)
        self.assertIn('--disable-telemetry', command)
        self.assertIn('--include-default-customizations=false', command)
        self.assertIn('(deny file-write*', command[2])
        self.assertIn('(deny process-exec)', command[2])
        self.assertNotIn('(literal "/usr/bin/security")', command[2])
        self.assertEqual(job['cwd'].name, 'empty-workspace')
        self.assertEqual(list(job['cwd'].iterdir()), [job['cwd'] / '.agents'])
        self.assertEqual(job['env']['HOME'], str(self.home))
        self.assertNotIn('GEMINI_API_KEY', job['env'])
        name = command[command.index('--agent') + 1]
        role = 'peer' if name == 'steep-brief-review' else 'execution'
        self.assertEqual(job['env']['STEEP_SUBAGENT_ROLE'], role)
        self.assertEqual(job['env'].get('STEEP_INDEPENDENT_PHASE'), 'peer_plan' if role == 'peer' else None)
        agent = (job['cwd'] / '.agents/agents' / (name + '.md')).read_text(encoding='utf-8')
        self.assertIn('excludeDefaultComponents: true', agent)
        self.assertIn('commandExecutionPolicy: off', agent)
        settings = Path(job['env']['TMPDIR']) / 'gemini/steep-foreground/settings.json'
        self.assertIn('unsandboxed(*)', json.loads(settings.read_text())['permissions']['deny'])
        if self.mode == 'execution':
            self.assertIn(f'(subpath {json.dumps(str(self.excluded))})', command[2])
        job['process'] = self.process
        return self.process, self.stream

    def write(self, _process, message):
        method = message.get('method')
        self.calls.append(method)
        params = message.get('params') or {}
        if method == 'initialize' and self.mode == 'early_exit':
            self.process.poll.return_value = 71
            self.stream.put(None)
            return
        if method == 'initialize' and self.mode == 'timeout':
            return
        if method == 'session/new':
            self.assertEqual(params['cwd'], str(self.job['cwd']))
            self.servers = params['mcpServers']
            if self.mode == 'login':
                self.stream.put(json.dumps(dict(id=message['id'], error=dict(code=-32000, message='合成认证拒绝'))))
                return
            result = dict(sessionId=self.session, models=dict(currentModelId='gemini-4-neon-medium',
                availableModels=[dict(modelId='gemini-4-neon-medium'), dict(modelId='gemini-4-neon-high')]))
        elif method == 'session/set_model':
            self.assertEqual(params, dict(sessionId=self.session, modelId='gemini-4-neon-high'))
            result = {}
        elif method == 'session/prompt':
            if self.mode == 'cancel':
                self.cancelled.set()
                return
            if self.mode == 'execution':
                server, = self.servers
                args = server['args']
                self.assertEqual(args[3], str(self.cwd))
                self.assertEqual(args[6:], ['--exclude', str(self.excluded), '--portable-boundaries'])
                calls = [dict(id=i, jsonrpc='2.0', method='resources/read', params=dict(uri=f'ctworkspace://read/{path}'))
                         for i, path in enumerate(('marker.txt', 'secondary-project/hidden.txt', 'nested/hidden.txt'))]
                reader = subprocess.run([server['command'], *args], env=self.job['env'], cwd=self.job['cwd'],
                                        input='\n'.join(map(json.dumps, calls)) + '\n',
                                        text=True, capture_output=True, check=True, timeout=5)
                allowed, *denied = map(json.loads, reader.stdout.splitlines())
                document = json.loads(allowed['result']['contents'][0]['text'])
                self.assertEqual(document['text'], self.marker)
                self.assertEqual([reply['error']['code'] for reply in denied], [-32002, -32002])
            else:
                self.assertEqual(self.servers, [])
                self.assertTrue(params['prompt'][0]['text'].endswith('\n\n冻结 Brief'))
            chunks = ['access_', 'token: ', 'SYNTHETIC_AUTH'] if self.mode == 'split-credential' else [self.marker]
            for chunk in chunks:
                self.stream.put(json.dumps(dict(method='session/update', params=dict(sessionId=self.session,
                    update=dict(sessionUpdate='agent_message_chunk', content=dict(text=chunk))))))
            result = dict(stopReason='end_turn')
        elif method == 'session/cancel':
            return
        else:
            result = {}
        self.stream.put(json.dumps(dict(id=message['id'], result=result)))

    @unittest.skipUnless(Path('/usr/bin/sandbox-exec').is_file(), '需要 macOS sandbox-exec')
    def test_peer_runs_with_only_brief_then_reports_model_selection(self):
        result = self.start(model='gemini-4-neon', effort='high')
        self.assertIsInstance(result, TurnResult)
        self.assertEqual((result.exit_code, result.error, result.text), (0, None, self.marker))
        self.assertEqual((result.session_id, result.isolation), (self.session, 'brief_only'))
        self.assertEqual((result.model_confirmed, result.effort_confirmed), ('gemini-4-neon', 'high'))
        self.assertEqual(self.calls, ['initialize', 'session/new', 'session/set_model', 'session/prompt', 'session/close'])
        self.assertFalse(self.job['cwd'].exists())

    @unittest.skipUnless(Path('/usr/bin/sandbox-exec').is_file(), '需要 macOS sandbox-exec')
    def test_execution_reader_records_only_files_it_can_read(self):
        self.mode = 'execution'
        (self.cwd / 'marker.txt').write_text(self.marker)
        (self.excluded / 'hidden.txt').write_text('嵌套工作区哨兵')
        (self.cwd / f'nested/{LEGACY_CONFIG_DIRECTORY}').mkdir(parents=True)
        (self.cwd / f'nested/{LEGACY_CONFIG_DIRECTORY}/collaboration.json').write_text('{}')
        (self.cwd / 'nested/hidden.txt').write_text('便携嵌套工作区哨兵')
        result = self.start(role='execution')
        self.assertEqual((result.exit_code, result.error, result.text), (0, None, self.marker))
        self.assertEqual(result.read_files, [str(self.cwd / 'marker.txt')])
        self.assertIsNone(result.isolation)

    @unittest.skipUnless(Path('/usr/bin/sandbox-exec').is_file(), '需要 macOS sandbox-exec')
    def test_login_failure_never_starts_interactive_authentication(self):
        self.mode = 'login'
        result = self.start()
        self.assertEqual(result.exit_code, 2)
        self.assertIn('请在官方 agy 中检查登录状态', result.error)
        self.assertEqual(self.calls, ['initialize', 'session/new'])

    @unittest.skipUnless(Path('/usr/bin/sandbox-exec').is_file(), '需要 macOS sandbox-exec')
    def test_active_cancel_sends_acp_notification_and_discards_reply(self):
        self.mode = 'cancel'
        result = self.start()
        self.assertEqual(result.exit_code, 130)
        self.assertFalse(result.text)
        self.assertEqual(self.calls[-2:], ['session/prompt', 'session/cancel'])
        self.assertFalse(self.job['cwd'].exists())

    @unittest.skipUnless(Path('/usr/bin/sandbox-exec').is_file(), '需要 macOS sandbox-exec')
    def test_refuses_to_retry_with_weaker_permissions_after_sandbox_process_exits(self):
        self.mode = 'early_exit'
        result = self.start()
        self.assertEqual(result.exit_code, 2)
        self.assertIn('退出码 71', result.error)
        self.assertEqual(self.calls, ['initialize'])

    @unittest.skipUnless(Path('/usr/bin/sandbox-exec').is_file(), '需要 macOS sandbox-exec')
    def test_timeout_reports_rpc_failure_and_cleans_temporary_state(self):
        self.mode = 'timeout'
        with patch('runner.v2.agy_partner_access.monotonic', side_effect=(0, 1, 22)):
            result = self.start()
        self.assertEqual(result.exit_code, 2)
        self.assertIn('initialize 响应超时', result.error)
        self.assertFalse(self.job['cwd'].exists())

    @unittest.skipUnless(Path('/usr/bin/sandbox-exec').is_file(), '需要 macOS sandbox-exec')
    def test_response_redacts_credentials_split_across_acp_chunks(self):
        self.mode = 'split-credential'
        result = self.start()
        self.assertEqual((result.exit_code, result.text), (0, 'access_token: [已隐藏]'))

    def test_recursion_and_nested_cwd_fail_before_acp(self):
        with patch.dict(os.environ, {'STEEP_SUBAGENT_ROLE': 'execution'}):
            self.assertIn('不能递归', self.start().error)
        nested = self.cwd / 'nested'
        (nested / f'{LEGACY_CONFIG_DIRECTORY}').mkdir(parents=True)
        (nested / f'{LEGACY_CONFIG_DIRECTORY}/collaboration.json').write_text('{}')
        (nested / 'deeper').mkdir()
        self.assertIn('另一个工作区', self.start(cwd=nested / 'deeper').error)
        self.assertEqual(self.calls, [])

    def test_outside_symlink_nested_boundary_and_missing_cli_fail_before_acp(self):
        sibling = self.base / 'outside'
        sibling.mkdir()
        alias = self.cwd / 'alias'
        alias.symlink_to(sibling, target_is_directory=True)
        for directory in (sibling, alias, self.excluded):
            with self.subTest(directory=directory):
                result = self.start(cwd=directory)
                self.assertEqual(result.exit_code, 2)
                self.assertIn('工作区' if directory == self.excluded else '绑定范围', result.error)
        self.assertIn('官方渠道安装 agy', self.start(home=self.base / 'empty-home').error)
        self.assertEqual(self.calls, [])


if __name__ == '__main__':
    unittest.main()
