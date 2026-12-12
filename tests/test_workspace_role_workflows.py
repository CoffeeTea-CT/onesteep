"""隔离验证设置页、原生 CLI 与角色配置使用同一份工作区流程。"""
from contextlib import redirect_stdout
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode
from uuid import uuid4

from runner import RunnerError
from runner.server import App
from runner.store import Store
from runner.sync import device_identity
from runner.v2.legacy_roles import LEGACY_CONFIG_DIRECTORY
from runner.v2.adapters import TurnResult
from runner.v2.ct_cli import main
from runner.v2.role_library import library_settings, save_library
from runner.v2.workspace_collaboration import settings_for
from runner.v2.workspace_registry import WorkspaceRegistry
from runner.v2.workspace_role_workflows import CATALOG_DIR, read_for, write_for


WK_ACCEPTANCE = os.environ.get('CT_ROLE_WORKFLOW_WK_BIN')
WK_OUTPUT = os.environ.get('CT_ROLE_WORKFLOW_WK_OUTPUT')


class WorkspaceRoleWorkflowTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='ct-role-workflows-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.data = self.base / 'data'
        self.root = self.base / 'workspaces'
        self.project = self.root / 'project'
        self.home = self.base / 'home'
        for directory in (self.project, self.data, self.home / '.codex', self.base / 'tmp'):
            directory.mkdir(parents=True)
        environment = patch.dict(os.environ, dict(HOME=str(self.home), TMPDIR=str(self.base / 'tmp'),
                                                 CODEX_HOME=str(self.home / '.codex'), PATH='/usr/bin:/bin'), clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.registry = WorkspaceRegistry(self.root, self.data)
        self.workspace = self.registry.bind(str(self.project))['id']

    def roles(self):
        settings = dict(version=1, default_owner=None, partner_roles={'review': dict(name='评审', kind='execution')},
                        role_defaults={'review': dict(agent='codex', trigger='')}, owners={})
        return save_library(self.registry, settings, library_settings(self.registry)['revision'])

    def edit(self, action, snapshot, identifier='release', **fields):
        return write_for(self.registry, dict(workspace=self.workspace, action=action, id=identifier,
                                            revision=snapshot['revision'], **fields))

    def cli_arguments(self, *args):
        return ['--data-dir', str(self.data), '--workspace-root', str(self.root), 'workflows', *args]

    def native(self, *args, cwd=None):
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        return subprocess.run([sys.executable, '-B', '-m', 'runner.v2.ct_cli', *self.cli_arguments(*args)],
                              env=env, cwd=cwd or self.project, capture_output=True, text=True, timeout=10)

    def test_registration_uses_the_original_markdown_and_does_not_create_configuration_on_read(self):
        available = read_for(self.registry, self.workspace)
        self.assertEqual(available['workflows'], [])
        self.assertEqual(list(self.project.iterdir()), [])
        self.assertEqual(self.native('list').returncode, 0)
        self.assertFalse((self.data / CATALOG_DIR).exists())
        self.roles()
        document = self.project / '发布核对.md'
        original = '---\r\nlayout: compact\r\n---\r\n\r\n# 发布\r\n\r\n请用@role:review核对。\r\n'
        document.write_bytes(original.encode())
        registered = self.edit('register', available, title='发布核对', path=document.name)
        self.assertEqual(registered['document']['role_ids'], ['review'])
        self.assertEqual(document.read_bytes(), original.encode())
        self.assertEqual(set(registered['roles']), {'review'})
        self.assertEqual(len(list((self.data / CATALOG_DIR).glob(f'{self.workspace}-*.json'))), 1)
        self.assertFalse((self.project / f'{LEGACY_CONFIG_DIRECTORY}/workflows.json').exists())

        # 不经过运行中的 App，从项目子目录可发现并获取同一份原文件。
        child = self.project / 'src'
        child.mkdir()
        listing = self.native('list', cwd=child)
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertEqual(json.loads(listing.stdout)['workflows'][0]['path'], document.name)
        shown = self.native('show', 'release', cwd=child)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertEqual(shown.stdout, original.replace('\r\n', '\n'))

        saved = self.edit('save', registered, document_revision=registered['document']['revision'],
                          content=original.replace('\r\n', '\n') + '\n## 交付物\n结果清单\n')
        self.assertIn('结果清单\r\n'.encode(), document.read_bytes())
        removed = self.edit('unregister', saved)
        self.assertEqual(removed['workflows'], [])
        self.assertTrue(document.is_file())
        self.assertNotEqual(self.native('show', 'release').returncode, 0)

    def test_legacy_index_imports_once_without_writing_to_the_project(self):
        legacy = self.project / f'{LEGACY_CONFIG_DIRECTORY}/workflows.json'
        legacy.parent.mkdir()
        source = self.project / '发布.md'
        source.write_text('# 原流程\n', encoding='utf-8')
        original = '{ "version": 1, "workflows": [ { "id": "release", "title": "Deploy", "path": "发布.md" } ] }\n'.encode()
        legacy.write_bytes(original)

        listing = self.native('list')
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertEqual(json.loads(listing.stdout)['workflows'][0]['id'], 'release')
        [local] = (self.data / CATALOG_DIR).glob(f'{self.workspace}-*.json')
        self.assertEqual(local.read_bytes(), original)
        self.assertEqual(legacy.read_bytes(), original)
        self.assertEqual(source.read_text(), '# 原流程\n')
        self.assertEqual(sorted(path.name for path in legacy.parent.iterdir()), ['workflows.json'])

        reopened = WorkspaceRegistry(self.root, self.data)
        state = read_for(reopened, self.workspace, 'release')
        self.assertEqual(state['document']['path'], source.name)
        legacy.unlink()
        self.assertEqual(read_for(reopened, self.workspace, 'release')['document']['path'], source.name)
        legacy.write_bytes(original)
        self.edit('unregister', state)
        self.assertEqual(read_for(reopened, self.workspace)['workflows'], [])
        self.assertEqual(json.loads(self.native('list').stdout)['workflows'], [])
        self.assertEqual(legacy.read_bytes(), original)

    def test_create_supports_an_existing_subdirectory_and_refuses_missing_or_existing_targets(self):
        folder = self.project / '项目流程'
        folder.mkdir()
        existing = folder / '样例.md'
        existing.write_text('# 原流程', encoding='utf-8')
        state = read_for(self.registry, self.workspace)
        with self.assertRaisesRegex(RunnerError, '已有目录'):
            self.edit('create', state, title='发布', path='不存在/发布.md', content='# 新流程')
        self.assertFalse((self.project / '不存在').exists())
        with self.assertRaisesRegex(RunnerError, '已存在'):
            self.edit('create', state, title='发布', path='项目流程/样例.md', content='# 新流程')
        self.assertEqual(existing.read_text(), '# 原流程')
        outside = self.root / 'outside'
        outside.mkdir()
        (self.project / '链接').symlink_to(outside, target_is_directory=True)
        with self.assertRaises(RunnerError):
            self.edit('create', state, title='发布', path='链接/发布.md', content='# 新流程')
        self.assertEqual(list(outside.iterdir()), [])
        published = self.edit('create', state, title='发布', path='项目流程/发布.md', content='# 新流程')
        self.assertEqual(published['document']['path'], '项目流程/发布.md')
        self.assertEqual((folder / '发布.md').read_text(), '# 新流程')
        self.assertFalse((self.project / f'{LEGACY_CONFIG_DIRECTORY}').exists())

    def test_create_edit_and_role_removal_preserve_versions_and_the_role_catalog(self):
        role_settings = self.roles()
        current = read_for(self.registry, self.workspace)
        with self.assertRaisesRegex(RunnerError, '未配置角色'):
            self.edit('create', current, title='发布', content='@role:unknown')
        self.assertFalse((self.project / f'{LEGACY_CONFIG_DIRECTORY}/workflows.json').exists())
        first = self.edit('create', current, title='发布', content='# 发布\n\n@role:review')
        self.assertEqual(first['document']['path'], 'release.md')
        self.assertFalse((self.project / f'{LEGACY_CONFIG_DIRECTORY}/workflows').exists())
        with self.assertRaisesRegex(RunnerError, '登记已更新'):
            self.edit('create', current, 'stale', title='过期', content='')
        document = self.project / first['document']['path']
        document.write_text('# 外部已修改\n\n@role:review', encoding='utf-8')
        with self.assertRaisesRegex(RunnerError, '正文已在磁盘更新'):
            self.edit('save', first, document_revision=first['document']['revision'], content='# 旧草稿')
        updated = read_for(self.registry, self.workspace, 'release')
        self.assertIn('外部已修改', updated['document']['content'])
        with self.assertRaisesRegex(RunnerError, '流程「发布」仍引用 @role:review'):
            save_library(self.registry, dict(role_settings['settings'], partner_roles={}, role_defaults={}),
                     role_settings['revision'])
        with self.assertRaisesRegex(RunnerError, '未配置角色'):
            self.edit('save', updated, document_revision=updated['document']['revision'], content='@role:归档')
        self.assertEqual(document.read_text(), updated['document']['content'])
        saved = self.edit('save', updated, document_revision=updated['document']['revision'], content='# 主 Agent 自检')
        self.assertEqual(saved['document']['role_ids'], [])
        persisted = save_library(self.registry, dict(role_settings['settings'], partner_roles={}, role_defaults={}),
                             role_settings['revision'])
        self.assertEqual(persisted['settings']['partner_roles'], {})

    def test_files_from_unbound_nested_or_linked_paths_remain_outside_the_catalog(self):
        child = self.project / 'nested'
        child.mkdir()
        target = child / 'source.md'
        target.write_text('source', encoding='utf-8')
        nested = self.registry.bind(str(child))
        view = read_for(self.registry, self.workspace)
        for _ in range(2):
            with self.assertRaisesRegex(RunnerError, '其他工作区'):
                self.edit('register', view, title='其他区内容', path='nested/source.md')
            self.assertNotEqual(self.native('list', '--workspace', self.workspace, '--cwd', str(child)).returncode, 0)
            self.registry.unbind(nested['id'])
        (self.project / 'absolute-link.md').symlink_to(target)
        local = self.project / 'safe.md'
        local.write_text('safe', encoding='utf-8')
        (self.project / 'relative-link.md').symlink_to(local.name)
        os.link(local, self.project / 'hard-link.md')
        for path in ('../source.md', str(local), '.git/notes.md', 'absolute-link.md', 'relative-link.md', 'hard-link.md'):
            with self.subTest(path=path), self.assertRaises(RunnerError):
                self.edit('register', view, title='绕过测试', path=path)
        self.assertFalse((self.project / f'{LEGACY_CONFIG_DIRECTORY}').exists())
        self.registry.unbind(self.workspace)
        with self.assertRaisesRegex(RunnerError, '已解绑'):
            self.edit('create', view, title='过期目录', content='')
        self.assertEqual(target.read_text(), 'source')

    def test_reading_a_workflow_only_returns_text_and_explicit_delegate_runs_once(self):
        self.roles()
        original = '# 发布\n\n命中校验步骤时，调用 `@role:review`。\n'
        state = read_for(self.registry, self.workspace)
        self.edit('create', state, title='发布', content=original)
        receipt = TurnResult(text='核对完成', session_id=str(uuid4()))
        output = io.StringIO()
        args = ['--data-dir', str(self.data), '--workspace-root', str(self.root), 'delegate',
                '--role', 'review', '--cwd', str(self.project), '--prompt', '核对结果']
        with redirect_stdout(output), patch('runner.v2.workspace_collaboration.agent_binary', return_value='/fake/bin'), \
                patch('runner.v2.adapters.CodexRunner.run', return_value=receipt) as run:
            self.assertEqual(main(self.cli_arguments('show', 'release', '--cwd', str(self.project))), 0)
            run.assert_not_called()
            self.assertEqual(output.getvalue(), original)
            self.assertEqual(main(args), 0)
            run.assert_called_once()

    def test_rebinding_a_replaced_folder_rejects_its_old_editor_revision(self):
        previous = self.edit('create', read_for(self.registry, self.workspace), title='旧目录', content='# 旧目录')
        original = self.root / 'old-project'
        self.project.rename(original)
        self.project.mkdir()
        with self.assertRaisesRegex(RunnerError, '不可用'):
            read_for(self.registry, self.workspace)
        self.assertEqual(self.registry.bind(str(self.project))['id'], self.workspace)
        self.assertEqual(read_for(self.registry, self.workspace)['workflows'], [])
        with self.assertRaisesRegex(RunnerError, '登记已更新'):
            self.edit('create', previous, title='旧目录', content='# 旧目录')
        self.assertEqual(list(self.project.iterdir()), [])
        self.project.rmdir()
        original.rename(self.project)
        self.assertEqual(self.registry.bind(str(self.project))['id'], self.workspace)
        self.assertEqual(read_for(self.registry, self.workspace, 'release')['document']['content'], '# 旧目录')

    def test_http_settings_mutates_only_on_post_and_serves_the_ui(self):
        self.roles()
        store = Store(self.data, device_identity(self.data, 'role-workflows'), self.root)
        self.addCleanup(store.db.close)
        ui = Path(__file__).resolve().parents[1] / 'ui'
        app = App(store, Mock(), Mock(executable=None), ui)
        app.background = lambda execute: None
        thread = Thread(target=app.serve, kwargs={'port': 0}, daemon=True)
        thread.start()
        deadline = monotonic() + 5
        while app.http_server is None and thread.is_alive() and monotonic() < deadline:
            sleep(0.01)
        self.assertIsNotNone(app.http_server)
        self.addCleanup(thread.join, 5)
        self.addCleanup(app.http_server.shutdown)
        token = app.auth.exchange(app.auth.ticket())

        def request(path, payload=None):
            headers = {'Authorization': f'Bearer {token}'}
            if payload is not None:
                headers.update({'Content-Type': 'application/json', 'X-Runner-CSRF': app.csrf})
            connection = HTTPConnection('127.0.0.1', app.http_server.server_port, timeout=5)
            try:
                connection.request('GET' if payload is None else 'POST', path,
                                   None if payload is None else json.dumps(payload), headers)
                response = connection.getresponse()
                data = response.read()
                if response.getheader('Content-Type', '').startswith('application/json'):
                    data = json.loads(data)
                return response.status, data
            finally:
                connection.close()

        endpoint = '/api/v2/role-workflows'
        params = '?' + urlencode({'workspace': self.workspace})
        status, state = request(endpoint + params)
        self.assertEqual(status, 200)
        self.assertEqual(state['workflows'], [])
        body = dict(action='create', id='release', title='发布核对', workspace=self.workspace,
                    revision=state['revision'], content='命中时请 @role:review 核对。\n')
        status, saved = request(endpoint, body)
        self.assertEqual(status, 200, saved)
        self.assertEqual(request(endpoint + params + '&id=release')[1]['document'], saved['document'])
        self.assertEqual(request(endpoint, body)[0], 409)
        for path in ('/role-workflows.js', '/role-workflows.css'):
            self.assertEqual(request(path)[0], 200)
        if WK_ACCEPTANCE:
            (self.project / '流程').mkdir()
            role_rules = self.project / '.agent/rules/model-collaboration.md'
            fixture = dict(url=f'http://127.0.0.1:{app.http_server.server_port}', ticket=app.auth.ticket(),
                           workspace=self.workspace, rulePath=str(role_rules), output=WK_OUTPUT or str(self.base))
            webkit = subprocess.run([WK_ACCEPTANCE], input=json.dumps(fixture), text=True, capture_output=True,
                                    cwd=self.project, timeout=45)
            self.assertEqual(webkit.returncode, 0, webkit.stderr or webkit.stdout)
            self.assertIn('复核回执', (self.project / '流程/webkit-release.md').read_text())
            self.assertEqual(role_rules.read_bytes(),
                             '# 发布分工\n\n当需要复核时，请使用 @role:review。\n\n磁盘独立更新。\n'.encode())
            self.assertFalse((self.project / f'{LEGACY_CONFIG_DIRECTORY}/workflows').exists())
            self.assertEqual(settings_for(app.direct.registry, self.workspace)['settings']['default_owner'], 'claude_code')
            self.assertFalse(app.direct.jobs)


if __name__ == '__main__':
    unittest.main()
