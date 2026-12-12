"""Exercise the local CLI against user bindings in isolated directories."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from runner.legacy_install import SUPPORT_DIRECTORY, legacy_data_dir
from runner.v2.legacy_roles import LEGACY_ROLE_LIBRARY
from runner.v2.legacy_workspaces import LEGACY_ROUTING_PATH
from runner.v2.role_library import library_settings, save_library
from runner.v2.workspace_registry import WorkspaceRegistry

FIXTURE_CODEX = """
import json, os, sys
from pathlib import Path

argv = sys.argv[1:]
model = argv[argv.index('-m') + 1]
with Path(os.environ['FIXTURE_OUTPUT']).open('a') as evidence:
    evidence.write(json.dumps(dict(cwd=str(Path.cwd()), model=model,
                                   role=os.environ['STEEP_SUBAGENT_ROLE'])) + chr(10))
print(json.dumps(dict(type='item.completed', item=dict(type='agent_message', text='核对完成'))))
"""


class SharedRolePortableE2ETests(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory(prefix='steep-role-e2e-'))).resolve()
        self.home = self.base / 'home'
        self.data = self.base / 'local'
        self.root = self.data / 'workspace'
        self.output = self.base / 'evidence.jsonl'
        self.registry = WorkspaceRegistry(self.root, self.data)
        self.projects = [self.registry.bind(str(self.base / name), create=True) for name in ('Alpha', 'Beta')]
        binary = self.home / '.local/bin/codex'
        binary.parent.mkdir(parents=True)
        interpreter = self.base / 'python'
        interpreter.symlink_to(sys.executable)
        binary.write_text(f'#!{interpreter}\n' + FIXTURE_CODEX)
        binary.chmod(0o700)
        for folder in ('codex', 'tmp'):
            (self.base / folder).mkdir()
        self.env = dict(HOME=str(self.home), CODEX_HOME=str(self.base / 'codex'), TMPDIR=str(self.base / 'tmp'),
                        FIXTURE_OUTPUT=str(self.output), PATH='/usr/bin:/bin',
                        PYTHONPATH=str(Path(__file__).resolve().parents[1]))

    def call(self, project, *arguments, **extra):
        return subprocess.run([sys.executable, '-B', '-m', 'runner.v2.ct_cli', '--data-dir', str(self.data),
                               *arguments], cwd=project['path'], env={**self.env, **extra}, text=True,
                              capture_output=True, timeout=15)

    def test_bindings_and_project_route_are_read_by_real_cli(self):
        state = library_settings(self.registry)
        state['settings']['partner_roles'] = {
            'review': dict(name='核对', kind='execution'),
            'audit': dict(name='审查', kind='execution'),
        }
        state['settings']['role_defaults'] = {
            'review': dict(agent='codex', model='review-model', fast_mode=False, trigger=''),
            'audit': dict(agent='codex', model='audit-model', fast_mode=False, trigger=''),
        }
        state['settings']['default_roles'] = {'execution': 'review'}
        save_library(self.registry, state['settings'], state['revision'])
        alpha, beta = self.projects
        alpha_roles = Path(alpha['path']) / '.steep/roles.json'
        alpha_roles.parent.mkdir()
        alpha_roles.write_text('{"version":1,"roles":{"review":{"name":"Alpha 项目核对"}}}')
        rules = Path(alpha['path']) / '.agent/rules/model-collaboration.md'
        rules.parent.mkdir(parents=True)
        rules.write_text('~~~steep-routing\n{"execution":{"*":"audit"}}\n~~~\n')
        for project, model, display in ((alpha, 'audit-model', 'Alpha 项目核对'), (beta, 'review-model', '核对')):
            agents = self.call(project, 'agents')
            self.assertEqual(agents.returncode, 0, agents.stderr)
            self.assertEqual(json.loads(agents.stdout)['partner_roles']['review']['name'], display)
            result = self.call(project, 'exec', '机械核对', '--json')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)['target']['model'], model)
        evidence = [json.loads(line) for line in self.output.read_text().splitlines()]
        self.assertEqual([(row['model'], row['cwd'], row['role']) for row in evidence],
                         [('audit-model', alpha['path'], 'execution'), ('review-model', beta['path'], 'execution')])

    def test_recursion_guard_and_retired_peer_plan(self):
        project = self.projects[0]
        retired = self.call(project, 'peer-plan')
        self.assertEqual(retired.returncode, 2)
        self.assertIn('invalid choice', retired.stderr)
        blocked = self.call(project, 'exec', '核对', STEEP_SUBAGENT_ROLE='execution')
        self.assertEqual(blocked.returncode, 2)
        self.assertIn('禁止递归', blocked.stderr)
        self.assertFalse(self.output.exists())

    def test_cli_first_upgrade_imports_workspaces_and_roles(self):
        source = legacy_data_dir(self.home)
        source.mkdir(parents=True)
        project = self.base / 'prior-workspace'
        roles = project / LEGACY_ROLE_LIBRARY
        roles.parent.mkdir(parents=True)
        roles.write_text(json.dumps({'version': 1, 'roles': {
            'execution': {'name': '历史核对', 'kind': 'execution', 'agent': 'codex', 'model': 'prior-model'},
        }}))
        routing = project / LEGACY_ROUTING_PATH
        routing.parent.mkdir(parents=True)
        routing.write_text('{"workspaces":{"core":{"directory":"."}}}')
        (source / 'managed-install.json').write_text(json.dumps({'workspace': str(project)}))
        data = self.home / SUPPORT_DIRECTORY / 'Runner'
        command = [sys.executable, '-B', '-m', 'runner.v2.ct_cli', 'agents']
        result = subprocess.run(command, cwd=project, env=self.env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        workspace = payload['workspace']['id']
        self.assertRegex(workspace, r'^ws-[a-f0-9-]{36}$')
        self.assertEqual(payload['collaboration']['role_defaults']['execution']['model'], 'prior-model')
        registry = WorkspaceRegistry(data / 'workspace', data)
        self.assertEqual(registry.legacy_ids, {'core': workspace})
        self.assertEqual(payload['collaboration']['default_roles'], {'execution': 'execution'})
        self.assertTrue((source / 'managed-install.json').is_file())
