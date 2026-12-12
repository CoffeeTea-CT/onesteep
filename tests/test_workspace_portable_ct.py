"""Cross-process checks for the one-shot CLI and its scope boundaries."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


APP_ROOT = Path(__file__).resolve().parents[1]
SESSION_ID = 'ad0400d9-7244-456c-9285-3d640a797b34'
FIXTURE_RESPONSE = '实际子进程返回机械验收证据'
FIXTURE_CODEX = r'''
import json
import os
from pathlib import Path
import sys

argv = sys.argv[1:]
model = argv[argv.index('-m') + 1] if '-m' in argv else None
effort = next((json.loads(item.partition('=')[2]) for item in argv
               if item.startswith('model_reasoning_effort=')), None)
with Path(os.environ['CT_PORTABLE_FIXTURE_CAPTURE']).open('a', encoding='utf-8') as evidence:
    evidence.write(json.dumps(dict(
        argv=argv, cwd=str(Path.cwd()), role=os.environ.get('STEEP_SUBAGENT_ROLE'),
        phase=os.environ.get('STEEP_INDEPENDENT_PHASE'), model=model, effort=effort,
        home=os.environ['HOME'], codex_home=os.environ['CODEX_HOME'], tmpdir=os.environ['TMPDIR'],
    )) + '\n')
response = Path('fixture.txt').read_text(encoding='utf-8') if Path('fixture.txt').exists() else '独立材料回执'
for item in (
    dict(type='thread.started', thread_id='ad0400d9-7244-456c-9285-3d640a797b34'),
    dict(type='thread_settings_applied', settings=dict(model=model, reasoning_effort=effort)),
    dict(type='item.completed', item=dict(type='agent_message', text=response)),
):
    print(json.dumps(item))
'''


def codex_target(model, effort='medium'):
    return dict(agent='codex', model=model, effort=effort, fast_mode=False)


def role(name, kind, purpose, model, effort='medium'):
    return dict(name=name, kind=kind, purpose=purpose, **codex_target(model, effort))


class WorkspacePortableCTTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='ct-workspace-portable-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home, self.tmp, self.codex_home, self.bin = (
            self.root / name for name in ('home', 'tmp', 'codex-home', 'bin')
        )
        self.workspace = self.root / '同步目录' / '工作区'
        self.pm = self.workspace / 'projects' / '验收 项目'
        self.media = self.workspace / 'content'
        self.other = self.workspace / 'other'
        self.outside = self.root / '外部目录'
        app_copy = self.workspace / 'steep'
        self.launcher = app_copy / 'runner/v2/portable_ct.py'
        self.runner_dir = self.home / 'Library/Application Support/Steep/Runner'
        self.roles = self.runner_dir.parent / 'roles.json'
        for path in (self.home, self.tmp, self.codex_home, self.bin, self.pm, self.media, self.other, self.outside,
                     self.roles.parent):
            path.mkdir(parents=True)
        shutil.copytree(APP_ROOT / 'runner', app_copy / 'runner',
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        shutil.copy2(APP_ROOT / 'VERSION', app_copy / 'VERSION')
        roles = dict(execution=role('执行搭档', 'execution', '执行已定范围的核查。', 'gpt-fixture-execution'),
                     peer=role('方案搭档', 'peer', '只基于冻结材料独立分析。', 'gpt-fixture-peer', 'high'),
                     audit=role('数据验收搭档', 'execution', '核对每一条样本。', 'gpt-fixture-audit'))
        self.roles.write_text(json.dumps(dict(version=1, roles=roles, default_roles={'execution': 'execution'})),
                              encoding='utf-8')
        for directory in (self.pm.parent, self.media, self.other):
            self.mark(directory)
        (self.pm / 'fixture.txt').write_text(FIXTURE_RESPONSE, encoding='utf-8')

        python = self.bin / 'python3'
        python.symlink_to(sys.executable)
        binary = self.home / '.local/bin/codex'
        binary.parent.mkdir(parents=True)
        binary.write_text(f'#!{python}\n' + FIXTURE_CODEX, encoding='utf-8')
        binary.chmod(0o700)
        self.capture = self.root / 'invocations.jsonl'
        self.env = dict(HOME=str(self.home), TMPDIR=str(self.tmp), CODEX_HOME=str(self.codex_home),
                        PATH=f'{self.bin}:/usr/bin:/bin', PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1',
                        CT_PORTABLE_FIXTURE_CAPTURE=str(self.capture), STEEP_WORKSPACE_ROOT=str(self.workspace))
        self.assertIsNone(shutil.which('ct', path=self.env['PATH']))
        self.addCleanup(self.assert_no_runner_state)

    def assert_no_runner_state(self):
        self.assertFalse((self.runner_dir / 'ct').exists())
        self.assertFalse((self.runner_dir / 'steep').exists())
        for name in ('registered-workspaces.json', 'runner.db', 'device.json'):
            self.assertEqual(list(self.root.rglob(name)), [])

    @staticmethod
    def mark(directory, route='execution'):
        file = directory / '.agent/rules/model-collaboration.md'
        file.parent.mkdir(parents=True)
        file.write_text('```steep-routing\n' + json.dumps({'execution': {'*': route}}) + '\n```\n')

    def ct(self, *args, cwd=None, extra_env=None, stdin=None):
        cwd = cwd or self.pm
        return subprocess.run([sys.executable, '-I', '-B', str(self.launcher), *map(str, args)],
                              cwd=cwd, env={**self.env, **(extra_env or {})}, input=stdin,
                              capture_output=True, text=True, encoding='utf-8', timeout=12)

    def result_json(self, result):
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return json.loads(result.stdout)

    def invocations(self):
        if not self.capture.exists():
            return []
        return [json.loads(line) for line in self.capture.read_text(encoding='utf-8').splitlines()]

    def assert_refused(self, result):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertTrue((result.stderr + result.stdout).strip())
        self.assertNotIn('Traceback', result.stderr)
        self.assertEqual(self.invocations(), [])

    def test_agents_and_matrix_use_user_bindings(self):
        catalog = self.result_json(self.ct('agents', extra_env={'STEEP_TASK_OWNER': 'codex'}))
        self.assertEqual(catalog['caller'], 'codex')
        self.assertEqual(catalog['workspace']['id'], 'projects')
        self.assertEqual(Path(catalog['workspace']['path']), self.pm.parent)
        self.assertEqual(catalog['cwd'], str(self.pm))
        mentions = {(row['kind'], row['id']): row for row in catalog['mention_targets']}
        self.assertEqual(mentions['role', 'audit'], dict(kind='role', id='audit', label='数据验收搭档',
                                                       available=True, agent='codex', purpose='核对每一条样本。'))
        self.assertFalse(mentions['agent', 'claude_code']['available'])
        selected = self.result_json(self.ct('matrix', '--workspace', 'projects', extra_env={'CLAUDECODE': '1'}))
        self.assertEqual((selected['workspace'], selected['caller']), ('projects', 'claude_code'))
        self.assertEqual({key: selected['audit'][key] for key in ('agent', 'model', 'effort', 'fast_mode')},
                         codex_target('gpt-fixture-audit'))

    def test_ordinary_sibling_uses_user_binding_and_cannot_invoke_removed_peer_plan(self):
        catalog = self.result_json(self.ct('agents', cwd=self.media))
        self.assertEqual(catalog['workspace']['id'], 'content')
        self.assertEqual(set(catalog['partner_roles']), {'execution', 'audit', 'peer'})
        self.assert_refused(self.ct('peer-plan', '模拟任务', cwd=self.media))
        receipt = self.result_json(self.ct('exec', '--json', '核对内容样本', cwd=self.media))
        self.assertEqual(receipt['target'], codex_target('gpt-fixture-execution'))
        [turn] = self.invocations()
        self.assertEqual(turn['cwd'], str(self.media))

    def test_unmarked_root_uses_user_default_without_special_workspace_name(self):
        catalog = self.result_json(self.ct('agents', cwd=self.workspace))
        self.assertEqual(catalog['workspace']['id'], '.')
        receipt = self.result_json(self.ct('exec', '--json', '核对当前目录材料', cwd=self.workspace))
        self.assertEqual(receipt['target'], codex_target('gpt-fixture-execution'))
        [turn] = self.invocations()
        self.assertEqual(turn['cwd'], str(self.workspace))

    def test_nested_configuration_controls_its_own_scope(self):
        nested = self.pm / '子工作区'
        material = nested / '资料'
        material.mkdir(parents=True)
        self.mark(nested, route='audit')
        settings = nested / '.steep/roles.json'
        settings.parent.mkdir()
        settings.write_text(json.dumps(dict(
            version=1, roles=dict(audit=dict(name='子项目核对', kind='execution', purpose='按子项目定义复核。')),
        ), ensure_ascii=False), encoding='utf-8')
        self.assert_refused(self.ct('agents', '--cwd', self.pm, cwd=nested))
        self.assert_refused(self.ct('agents', '--cwd', nested, cwd=self.pm))
        catalog = self.result_json(self.ct('agents', '--cwd', material, cwd=nested))
        self.assertEqual(catalog['workspace']['path'], str(nested))
        self.assertEqual(catalog['partner_roles']['audit']['name'], '子项目核对')
        receipt = self.result_json(self.ct('exec', '--json', '核对子项目。', cwd=material))
        self.assertEqual(receipt['target']['model'], 'gpt-fixture-audit')
        [turn] = self.invocations()
        self.assertEqual(turn['cwd'], str(material))
        self.assertIn('按子项目定义复核。', turn['argv'][-1])

    def test_uncertain_nested_markdown_marker_never_falls_back_to_parent(self):
        for relative in ('.agent', '.agent/rules', '.agent/rules/model-collaboration.md'):
            with self.subTest(marker=relative):
                nested = self.pm / relative.split('/')[-1].lstrip('.')
                marker = nested / relative
                marker.parent.mkdir(parents=True)
                marker.symlink_to(self.root / 'missing')
                self.assert_refused(self.ct('agents', cwd=nested))
                self.assert_refused(self.ct('agents', '--cwd', nested))

    def test_delegate_role_composes_default_prompt_and_returns_real_receipt(self):
        receipt = self.result_json(self.ct('delegate', '--role', 'audit', '--mode', 'workspace-read', '--prompt',
                                           '请核对本轮数据。'))
        self.assertEqual((receipt['role'], receipt['role_kind'], receipt['role_name']),
                         ('audit', 'execution', '数据验收搭档'))
        self.assertEqual((receipt['text'], receipt['session_id']), (FIXTURE_RESPONSE, SESSION_ID))
        self.assertEqual((receipt['model_confirmed'], receipt['effort_confirmed']), ('gpt-fixture-audit', 'medium'))
        [turn] = self.invocations()
        self.assertEqual((turn['role'], turn['phase'], turn['cwd']), ('execution', None, str(self.pm)))
        self.assertEqual((turn['home'], turn['codex_home'], turn['tmpdir']),
                         (str(self.home), str(self.codex_home), str(self.tmp)))
        self.assertIn('read-only', turn['argv'])
        prompt = turn['argv'][-1]
        self.assertIn('核对每一条样本。', prompt)
        self.assertTrue(prompt.endswith('请核对本轮数据。'))

    def test_exec_reads_project_file_and_uses_default_execution_role(self):
        request = self.pm / '验收 任务书.md'
        request.write_text('逐行核对 fixture.txt。', encoding='utf-8')
        receipt = self.result_json(self.ct('exec', '--json', '--prompt-file', request.name,
                                           '--mechanical-acceptance', '返回样本文本'))
        self.assertEqual((receipt['output'], receipt['session_id']), (FIXTURE_RESPONSE, SESSION_ID))
        self.assertEqual((receipt['target'], receipt['sandbox']),
                         (codex_target('gpt-fixture-execution'), 'danger_full_access'))
        [turn] = self.invocations()
        self.assertEqual(turn['cwd'], str(self.pm))
        self.assertIn('执行已定范围的核查。', turn['argv'][-1])
        self.assertIn('逐行核对 fixture.txt。', turn['argv'][-1])
        self.assertIn('返回样本文本', turn['argv'][-1])

    def test_frozen_brief_is_delivered_in_an_isolated_read_only_session(self):
        result = self.result_json(self.ct('delegate', '--role', 'peer', '--mode', 'brief', '--prompt', '-',
                                          stdin='本轮冻结 Brief。\n'))
        self.assertEqual((result['session_id'], result['sandbox'], result['isolation']),
                         (SESSION_ID, 'read_only', 'brief_only'))
        self.assertTrue(result['text'].strip())
        [turn] = self.invocations()
        self.assertNotEqual(turn['cwd'], str(self.pm))
        self.assertTrue(Path(turn['cwd']).is_relative_to(self.tmp))
        self.assertEqual((turn['role'], turn['phase'], turn['model']), ('peer', 'peer_plan', 'gpt-fixture-peer'))
        self.assertIn('default_permissions="steep_independent"', turn['argv'])
        self.assertIn('只基于冻结材料独立分析。', turn['argv'][-1])
        self.assertIn('本轮冻结 Brief。', turn['argv'][-1])

    def test_missing_agent_is_reported_without_starting_a_subprocess(self):
        missing = self.ct('delegate', '--agent', 'claude_code', '--prompt', '模拟任务')
        self.assert_refused(missing)
        self.assertIn('claude_code', missing.stderr + missing.stdout)

    def test_workspace_arguments_cannot_escape_the_current_scope(self):
        linked = self.pm / '链接'
        linked.symlink_to(self.outside, target_is_directory=True)
        from_sibling = self.media / '指回 PM 的链接'
        from_sibling.symlink_to(self.pm, target_is_directory=True)
        for command in (('agents',), ('matrix',), ('delegate', '--role', 'audit', '--prompt', '模拟任务'),
                        ('exec', '模拟任务'), ('delegate', '--role', 'peer', '--mode', 'brief', '--prompt', '模拟任务')):
            with self.subTest(command=command[0]):
                self.assert_refused(self.ct(*command, '--cwd', linked))
                self.assert_refused(self.ct(*command, '--cwd', from_sibling))
                self.assert_refused(self.ct(*command, '--cwd', self.media))
                self.assert_refused(self.ct(*command, '--workspace', 'projects', '--cwd', self.media))
                self.assert_refused(self.ct(*command, '--cwd', self.pm, cwd=self.outside))

    def test_file_arguments_cannot_cross_workspace_boundaries_or_enter_protected_paths(self):
        nested = self.pm / '子工作区'
        self.mark(nested)
        private = self.pm / '.agent/private'
        private.mkdir(parents=True)
        link = self.pm / '链接至临时目录'
        link.symlink_to(self.outside, target_is_directory=True)
        from_sibling = self.media / '指回 PM 的链接'
        from_sibling.symlink_to(self.pm, target_is_directory=True)
        (self.outside / '样本.md').write_text('范围外样本', encoding='utf-8')
        for directory in (self.outside, self.media, nested, private, link, from_sibling):
            source = directory / '样本.md'
            if not source.exists():
                source.write_text('范围外样本', encoding='utf-8')
            with self.subTest(directory=directory):
                self.assert_refused(self.ct('delegate', '--role', 'audit', '--prompt-file', source))
                self.assert_refused(self.ct('exec', '--prompt-file', source))
                self.assert_refused(self.ct('delegate', '--role', 'peer', '--mode', 'brief', '--prompt-file', source))

    def test_peer_file_arguments_accept_current_tmpdir(self):
        brief = self.tmp / '冻结 Brief.md'
        brief.write_text('临时目录中的冻结材料。', encoding='utf-8')
        result = self.result_json(self.ct('delegate', '--role', 'peer', '--mode', 'brief', '--prompt-file', brief))
        self.assertEqual(result['isolation'], 'brief_only')
        [turn] = self.invocations()
        self.assertIn('临时目录中的冻结材料。', turn['argv'][-1])

    def test_existing_subagent_guards_block_recursive_calls(self):
        for marker in ('STEEP_INDEPENDENT_PHASE', 'STEEP_SUBAGENT_ROLE'):
            for command in (('delegate', '--agent', 'codex', '--prompt', '递归调用'),
                            ('exec', '递归调用'), ('delegate', '--role', 'peer', '--mode', 'brief', '--prompt', '递归调用')):
                with self.subTest(marker=marker, command=command[0]):
                    result = self.ct(*command, extra_env={marker: 'fixture'})
                    self.assert_refused(result)
                    self.assertIn('禁止', result.stderr + result.stdout)

    def test_managed_invocation_requires_installed_runner(self):
        tier = self.ct('delegate', '--tier', 'execution', '--title', '受管任务', '--prompt', '模拟任务')
        self.assert_refused(tier)
        for command in (('agents',), ('matrix',), ('delegate', '--agent', 'codex', '--prompt', '受管任务'),
                        ('exec', '受管任务'), ('delegate', '--role', 'peer', '--mode', 'brief', '--prompt', '受管任务')):
            for marker in ('STEEP_TASK_ID', 'STEEP_NODE_ID', 'RUNNER_TASK_ID',
                           'STEEP_COLLABORATION_SNAPSHOT'):
                with self.subTest(command=command[0], marker=marker):
                    self.assert_refused(self.ct(*command, extra_env={marker: 'fixture'}))

    def test_installed_launcher_is_required_once_it_exists(self):
        installed = self.runner_dir / 'steep'
        installed.parent.mkdir(parents=True)
        installed.write_text('#!/bin/bash\nexit 73\n', encoding='utf-8')
        installed.chmod(0o700)
        self.addCleanup(installed.unlink)
        self.assert_refused(self.ct('exec', '模拟任务'))

    def test_existing_registration_requires_installed_launcher(self):
        registration = self.runner_dir / 'registered-workspaces.json'
        registration.parent.mkdir(parents=True)
        stamp = self.pm.parent.stat()
        state = json.dumps(dict(version=2, workspaces=[dict(id='pm', path=str(self.pm.parent), legacy=True,
                                                            active=False, device=stamp.st_dev, inode=stamp.st_ino)]))
        registration.write_text(state, encoding='utf-8')
        self.addCleanup(registration.unlink)
        self.assert_refused(self.ct('agents'))
        self.assert_refused(self.ct('exec', '本地登记仍生效'))
        self.assertEqual(registration.read_text(encoding='utf-8'), state)
