"""便携 ct 读取工作区角色并按角色类型启动实际进程。"""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from runner.v2.role_library import library_settings, save_library, set_workspace_owner
from runner.v2.workspace_collaboration import agent_environment
from runner.v2.workspace_registry import WorkspaceRegistry


class CustomPartnerCLITests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix='ct-custom-cli-'))).resolve()
        self.home, self.data, self.project = (self.root / name for name in ('home', 'data', 'project'))
        tmp = self.root / 'tmp'
        for directory in (self.home, self.data, self.project, tmp):
            directory.mkdir()
        env = dict(HOME=str(self.home), TMPDIR=str(tmp), CODEX_HOME=str(self.root / 'codex'), PATH='/usr/bin:/bin',
                   STEEP_TASK_OWNER='dsh')
        env.update(agent_environment(self.data, self.root, workspace_path=self.project, path=env['PATH']))
        self.env = env
        self.registry = WorkspaceRegistry(self.root, self.data)
        self.workspace = self.registry.bind(str(self.project))
        revision = library_settings(self.registry)['revision']
        self.revision = set_workspace_owner(self.registry, self.workspace['id'], 'dsh', revision)['revision']
        self.launcher = self.data / 'steep'
        self.capture = self.root / 'invocations.jsonl'
        self.env['CT_CLI_FIXTURE_CAPTURE'] = str(self.capture)
        binary = self.home / '.local/bin/codex'
        binary.parent.mkdir(parents=True)
        interpreter = self.root / 'isolated-python'
        interpreter.symlink_to(sys.executable)
        binary.write_text(f'#!{interpreter}\n' + '''
import json, os, sys
from pathlib import Path

argv = sys.argv[1:]
model = argv[argv.index('-m') + 1]
effort = next((json.loads(item.partition('=')[2]) for item in argv if item.startswith('model_reasoning_effort=')), None)
row = dict(role=os.environ['STEEP_SUBAGENT_ROLE'], phase=os.environ.get('STEEP_INDEPENDENT_PHASE'),
           directory=str(Path.cwd()), sandbox=argv[argv.index('-s') + 1] if '-s' in argv else None,
           independent='default_permissions="steep_independent"' in argv,
           fast_mode='fast_mode' in argv, model=model, effort=effort)
with Path(os.environ['CT_CLI_FIXTURE_CAPTURE']).open('a') as evidence:
    evidence.write(json.dumps(row) + '\\n')
for item in (
    dict(type='thread.started', thread_id='ad0400d9-7244-456c-9285-3d640a797b34'),
    dict(type='thread_settings_applied', settings=dict(model=model, reasoning_effort=effort)),
    dict(type='item.completed', item=dict(type='agent_message', text=Path('fixture.txt').read_text())),
):
    print(json.dumps(item))
''', encoding='utf-8')
        binary.chmod(0o700)
        (self.project / 'fixture.txt').write_text('实际子进程返回本轮证据', encoding='utf-8')

    def ct(self, *args):
        return subprocess.run([str(self.launcher), *args], cwd=self.project, env=self.env,
                              capture_output=True, text=True, timeout=12)

    def configure(self, roles, bindings, revision=None):
        targets = {role: {k: v for k, v in binding.items() if k != 'trigger'}
                   for role, binding in bindings.items()}
        settings = dict(version=1, default_owner=None, partner_roles=roles, owners={}, role_defaults=targets)
        return save_library(self.registry, settings, revision or self.revision)

    def delegate(self, *args):
        return self.ct('delegate', *args, '--prompt', '读取本轮指定的材料并给出回执')

    def invocations(self):
        return [json.loads(line) for line in self.capture.read_text().splitlines()] if self.capture.is_file() else []

    def test_role_catalog_delegate_and_remove_are_consistent_across_processes(self):
        roles = {'ui': {'name': '前端界面搭档', 'kind': 'execution'}}
        saved = self.configure(roles, {'ui': dict(agent='codex', model='gpt-ui-fixture', effort='medium',
                                                 fast_mode=True, trigger='有界面变更时调用')})
        listed = self.ct('agents')
        self.assertEqual(listed.returncode, 0, listed.stderr)
        catalog = json.loads(listed.stdout)
        self.assertEqual(catalog['partner_roles'], roles)
        self.assertEqual(catalog['caller'], 'dsh')
        mentions = {(row['kind'], row['id']): row for row in catalog['mention_targets']}
        self.assertEqual(mentions['agent', 'claude_code']['label'], 'Claude Code')
        self.assertEqual(mentions['role', 'ui'], dict(kind='role', id='ui', label='前端界面搭档', available=True,
                                                    agent='codex'))
        self.env.pop('STEEP_TASK_OWNER')
        default_catalog = json.loads(self.ct('agents').stdout)
        self.assertEqual(default_catalog['caller'], 'dsh')
        self.assertEqual(default_catalog['mention_targets'], catalog['mention_targets'])

        called = self.delegate('--role', 'ui')
        self.assertEqual(called.returncode, 0, called.stderr + called.stdout)
        receipt = json.loads(called.stdout)
        self.assertEqual((receipt['role'], receipt['role_kind'], receipt['role_name']),
                         ('ui', 'execution', '前端界面搭档'))
        self.assertEqual((receipt['model_confirmed'], receipt['effort_confirmed']), ('gpt-ui-fixture', 'medium'))
        self.assertEqual(receipt['text'], '实际子进程返回本轮证据')
        self.assertEqual(self.invocations(), [dict(role='execution', phase=None, directory=str(self.project),
                                                  sandbox='danger-full-access', independent=False, fast_mode=True,
                                                  model='gpt-ui-fixture', effort='medium')])

        conflict = self.delegate('--role', 'ui', '--agent', 'dsh')
        self.assertEqual(conflict.returncode, 2)
        self.assertIn('绑定不一致', conflict.stderr)
        invalid = self.delegate('--role', 'Invalid', '--agent', 'codex')
        self.assertEqual(invalid.returncode, 2)
        self.assertEqual(len(self.invocations()), 1)

        self.configure({}, {}, saved['revision'])
        removed = json.loads(self.ct('agents').stdout)
        self.assertEqual(removed['partner_roles'], {})
        self.assertNotIn(('role', 'ui'), {(row['kind'], row['id']) for row in removed['mention_targets']})
        for supplied in ([], ['--agent', 'codex']):
            missing = self.delegate('--role', 'ui', *supplied)
            self.assertEqual(missing.returncode, 2)
            self.assertIn('不存在 Bot 角色 ui', missing.stderr)
        self.assertEqual(len(self.invocations()), 1)

        explicit = self.delegate('--agent', 'codex', '--model', 'gpt-ui-fixture', '--effort', 'medium')
        self.assertEqual(explicit.returncode, 0, explicit.stderr + explicit.stdout)
        self.assertEqual(json.loads(explicit.stdout)['role'], 'execution')
        self.assertEqual(len(self.invocations()), 2)

    def test_custom_peer_uses_independent_kind_and_rejects_write(self):
        roles = {'plan-review': {'name': '方案取舍搭档', 'kind': 'peer'}}
        self.configure(roles, {'plan-review': dict(agent='codex', model='gpt-plan-fixture', effort='high', trigger='方案比选')})
        refused = self.delegate('--role', 'plan-review', '--agent', 'codex', '--write')
        self.assertEqual(refused.returncode, 2)
        self.assertIn('只读', refused.stderr)
        self.assertEqual(self.invocations(), [])
        called = self.delegate('--role', 'plan-review', '--agent', 'codex')
        self.assertEqual(called.returncode, 0, called.stderr + called.stdout)
        receipt = json.loads(called.stdout)
        self.assertEqual((receipt['role'], receipt['role_kind'], receipt['sandbox']), ('plan-review', 'peer', 'read_only'))
        [turn] = self.invocations()
        self.assertEqual((turn['role'], turn['phase'], turn['independent']), ('peer', 'peer_plan', True))
        self.assertEqual(turn['model'], 'gpt-plan-fixture')

    def test_unbound_directory_has_no_mention_targets(self):
        directory = self.root / 'unbound'
        directory.mkdir()
        self.env.pop('STEEP_BOUND_WORKSPACE')
        found = self.ct('agents', '--cwd', str(directory))
        self.assertEqual(found.returncode, 0, found.stderr)
        catalog = json.loads(found.stdout)
        self.assertIsNone(catalog['workspace'])
        self.assertEqual(catalog['mention_targets'], [])
        self.assertIn('codex', {row['id'] for row in catalog['agents']})
