"""Validate isolated Steep role storage, project overrides and migration."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from runner import RunnerError
from runner.collaboration_matrix import SNAPSHOT_ENV, partner_bindings
from runner.legacy_install import INSTALL_MIGRATION_RECEIPT, SUPPORT_DIRECTORY
from runner.v2.legacy_roles import LEGACY_ROLE_LIBRARY, migrate_legacy_roles
from runner.v2.role_library import PROJECT_PATH, library_settings, load_library, save_library, user_roles_file
from runner.v2.workspace_collaboration import collaboration_snapshot, effective_collaboration, save_for, settings_for
from runner.v2.workspace_registry import WorkspaceRegistry


class RoleLibraryTests(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory(prefix='steep-role-library-'))).resolve()
        self.home = self.base / 'home'
        self.data = self.home / SUPPORT_DIRECTORY / 'Runner'
        self.root = self.data / 'workspace'
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.home), 'TMPDIR': str(self.base),
                                                 'CODEX_HOME': str(self.home / '.codex')}, clear=True))
        self.registry = WorkspaceRegistry(self.root, self.data)
        self.project = self.registry.bind(str(self.base / 'Alpha'), create=True)
        self.project_path = Path(self.project['path'])

    def set_role(self, role='review', agent='codex', model='review-model'):
        original = library_settings(self.registry)
        settings = original['settings']
        settings['partner_roles'][role] = dict(name='核对', kind='execution', purpose='核对原始记录')
        settings['role_defaults'][role] = dict(agent=agent, model=model, effort='medium', fast_mode=False, trigger='')
        settings['default_roles']['execution'] = role
        return save_library(self.registry, settings, original['revision'])

    def project_roles(self, roles):
        path = self.project_path / PROJECT_PATH
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(dict(version=1, roles=roles), ensure_ascii=False))
        return path

    def test_roles_persist_by_user_and_leave_native_config_and_projects_untouched(self):
        role_file = user_roles_file(self.data)
        self.assertEqual(role_file, self.home / SUPPORT_DIRECTORY / 'roles.json')
        self.assertFalse(role_file.exists())
        native = {self.home / '.claude/CLAUDE.md': b'claude', self.home / '.codex/agents/luna-worker.toml': b'codex'}
        for path, content in native.items():
            path.parent.mkdir(parents=True)
            path.write_bytes(content)
        before = library_settings(self.registry)
        state = self.set_role()
        self.assertEqual(role_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(role_file.read_text())['default_roles'], {'execution': 'review'})
        self.assertEqual(load_library(self.data)['roles']['review']['model'], 'review-model')
        self.assertEqual(list(self.project_path.iterdir()), [])
        self.assertEqual({path: path.read_bytes() for path in native}, native)
        self.assertEqual(library_settings(self.registry), state)
        with self.assertRaisesRegex(RunnerError, '已更新'):
            save_library(self.registry, before['settings'], before['revision'])

    def test_project_only_overrides_semantics_and_can_define_an_unbound_role(self):
        self.set_role()
        config = self.project_roles({'review': {'id': 'review', 'name': '项目核对', 'deliverable': '差异清单'},
                                     'new': {'name': '本项目规则', 'kind': 'execution'}})
        before = config.read_bytes()
        settings, _ = effective_collaboration(self.project, self.project_path, env={}, registry=self.registry)
        self.assertEqual(settings['partner_roles']['review'],
                         {'name': '项目核对', 'kind': 'execution', 'purpose': '核对原始记录', 'deliverable': '差异清单'})
        self.assertEqual(partner_bindings(settings, None)['review']['model'], 'review-model')
        self.assertNotIn('new', partner_bindings(settings, None))
        self.assertEqual(load_library(self.data)['roles']['review']['name'], '核对')
        self.assertEqual(config.read_bytes(), before)
        self.project_roles({'review': {'name': '这个项目', 'model': 'override'}})
        with self.assertRaisesRegex(RunnerError, '仅可提供角色语义'):
            effective_collaboration(self.project, self.project_path, env={}, registry=self.registry)

    def test_user_default_and_workspace_owner_are_validated(self):
        state = self.set_role()
        state['settings']['default_roles'] = {'peer': 'review'}
        with self.assertRaisesRegex(RunnerError, '同类且已绑定'):
            save_library(self.registry, state['settings'], state['revision'])
        location = settings_for(self.registry, self.project['id'])
        saved = save_for(self.registry, self.project['id'], dict(location['settings'], default_owner='dsh'),
                         location['revision'])
        self.assertEqual(saved['settings']['default_owner'], 'dsh')
        self.assertEqual(load_library(self.data)['workspace_owners'], {self.project['id']: 'dsh'})
        self.assertEqual(list(self.project_path.iterdir()), [])

    def test_current_task_keeps_its_snapshot_when_the_user_edits_bindings(self):
        self.set_role()
        frozen, _ = effective_collaboration(self.project, self.project_path, env={}, registry=self.registry)
        env = {SNAPSHOT_ENV: collaboration_snapshot(frozen), 'STEEP_TASK_ID': 'task', 'STEEP_NODE_ID': 'node',
               'STEEP_BOUND_WORKSPACE': str(self.project_path)}
        self.set_role(model='new-model')
        settings, source = effective_collaboration(self.project, self.project_path, env=env, registry=self.registry)
        self.assertEqual(source, 'task_snapshot')
        self.assertEqual(partner_bindings(settings, None)['review']['model'], 'review-model')
        with self.assertRaisesRegex(RunnerError, '当前任务的工作区'):
            effective_collaboration(self.project, self.base, env=env, registry=self.registry)

    def create_legacy(self, root, roles):
        source = root / LEGACY_ROLE_LIBRARY
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(json.dumps(dict(version=1, roles=roles, legacy_bindings={}, migrated_sources=[])))
        return source

    def test_one_time_import_keeps_old_file_and_never_reintroduces_deleted_roles(self):
        legacy = self.base / 'legacy-workspace'
        source = self.create_legacy(legacy, {'execution': dict(name='历史执行', kind='execution', agent='codex',
                                                               model='old-model', fast_mode=True)})
        before = source.read_bytes()
        migrate_legacy_roles(self.registry, legacy)
        imported = library_settings(self.registry)
        self.assertEqual(imported['settings']['default_roles'], {'execution': 'execution'})
        self.assertEqual(source.read_bytes(), before)
        cleared = dict(imported['settings'], partner_roles={}, role_defaults={}, default_roles={})
        save_library(self.registry, cleared, imported['revision'])
        migrate_legacy_roles(self.registry, legacy)
        self.assertFalse(load_library(self.data)['roles'])
        self.assertEqual(source.read_bytes(), before)

    def test_old_standalone_uses_the_copy_only_after_install_migration(self):
        self.create_legacy(self.root, {'execution': dict(name='历史执行', kind='execution', agent='codex',
                                                        model='old-model', fast_mode=True)})
        migrate_legacy_roles(self.registry, None)
        self.assertFalse(load_library(self.data)['roles'])
        (self.data / INSTALL_MIGRATION_RECEIPT).write_text('{"workspace":null}')
        migrate_legacy_roles(self.registry, None)
        self.assertEqual(load_library(self.data)['roles']['execution']['model'], 'old-model')

    def test_import_conflict_leaves_both_sources_and_remains_retryable(self):
        saved = self.set_role()
        legacy = self.base / 'legacy-workspace'
        source = self.create_legacy(legacy, {'review': dict(name='不一致', kind='execution', agent='codex')})
        with self.assertRaisesRegex(RunnerError, '冲突'):
            migrate_legacy_roles(self.registry, legacy)
        self.assertFalse((self.data / 'roles-migration.json').exists())
        self.assertEqual(library_settings(self.registry), saved)
        self.assertTrue(source.is_file())
        self.create_legacy(legacy, {'review': load_library(self.data)['roles']['review']})
        migrate_legacy_roles(self.registry, legacy)
        self.assertTrue((self.data / 'roles-migration.json').is_file())
