"""独立 App 的安全目录登记、文档访问和原生历史归属。"""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from runner.sync import device_identity, set_sync_directory
from runner.util import RunnerError
from runner.v2.direct_chat import DirectChat
from runner.v2.legacy_workspaces import (LEGACY_COLLABORATION_DIR, LEGACY_CREATIVE_WORKSPACE_ID,
                                         LEGACY_ROUTING_PATH, migrate_workspace_references)
from runner.v2.store_v2 import V2Store
from runner.v2.workspace_api import workspace_bind, workspace_list, workspace_unbind
from runner.v2.workspace_registry import WorkspaceRegistry
from runner.v2.workspace_scope_markers import has_workspace_marker


def write_legacy_routing(root, *, include_other=True):
    path = root / LEGACY_ROUTING_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    optional = '  other: {directory: Third}\n' if include_other else ''
    routing = ('accounts: {work: pm, personal: {creative}}\nworkspaces:\n'
                    '  pm: {directory: First}\n  {creative}: {directory: Second}\n'
                    '  core: {directory: .}\n')
    path.write_text(routing.replace('{creative}', LEGACY_CREATIVE_WORKSPACE_ID) + optional, encoding='utf-8')
    return path


class WorkspaceRegistryTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.data = self.home / 'app-data'
        self.root = self.data / 'workspace'
        self.root.mkdir(parents=True)
        self.project = self.home / '普通项目'
        self.store = V2Store(self.data, device_identity(self.data, 'workspace-fixture'), self.root)
        self.addCleanup(self.store.db.close)
        self.store.migrate_legacy_tasks()
        self.direct = self.open_direct()
        self.app = SimpleNamespace(direct=self.direct, v2=self.store)

    def open_direct(self):
        direct = DirectChat(self.store, home=self.home)
        self.addCleanup(direct.close)
        return direct

    def test_create_bind_reopen_and_read_only_registry_side_effect(self):
        (self.root / 'First').mkdir()
        write_legacy_routing(self.root)
        self.assertEqual(workspace_list(self.app), {'workspaces': [], 'workspace_id_map': {}})
        created = workspace_bind(self.app, {'path': str(self.project), 'create': True})['workspaces'][0]
        self.assertEqual(list(self.project.iterdir()), [])
        self.assertRegex(created['id'], r'^ws-[a-f0-9-]{36}$')
        rules = self.project / 'AGENTS.md'
        rules.write_text('规则由原目录维护', encoding='utf-8')
        state_before = rules.stat().st_mtime_ns
        results = workspace_bind(self.app, {'path': str(self.project)})
        self.assertEqual(results['workspaces'], [created])
        self.assertEqual(rules.stat().st_mtime_ns, state_before)
        relaunched = self.open_direct()
        self.assertEqual(relaunched.registry.get(created['id']), created)
        self.assertEqual(relaunched.files.read('AGENTS.md', cwd=str(self.project))['content'], '规则由原目录维护')
        self.assertEqual(relaunched.files.read(str(rules))['relative_path'], 'AGENTS.md')

    def test_no_widening_on_unbind_or_path_replacement(self):
        self.project.mkdir()
        private = self.home / '未登记文档.md'
        private.write_text('没有授权', encoding='utf-8')
        with self.assertRaisesRegex(RunnerError, 'Finder'):
            self.direct.files.read(str(private))
        with self.assertRaisesRegex(RunnerError, '受保护'):
            self.direct.registry.bind(str(self.data))
        self.assertEqual(self.direct.threads(), [])
        scope = str(uuid4())
        self.direct.files.authorize(scope, [str(self.project)])
        original = self.direct.registry.bind(str(self.project))
        binding = workspace_list(self.app, include_binding=True)['draft_bindings'][original['id']]
        file = self.project / 'note.md'
        file.write_text('仍在磁盘', encoding='utf-8')
        task = self.store.open_or_get_task(title='进行中', workspace=original['id'])
        with self.assertRaisesRegex(RunnerError, '未结束'):
            workspace_unbind(self.app, {'id': original['id']})
        with self.store._tx():
            self.store._update('v2_tasks', 'id', task['id'], dict(status='cancelled'))
        self.assertEqual(workspace_unbind(self.app, {'id': original['id']})['workspaces'], [])
        self.assertEqual(file.read_text(), '仍在磁盘')
        with self.assertRaisesRegex(RunnerError, 'Finder'):
            self.direct.files.read(str(file), scope)
        reopened = self.open_direct()
        self.assertEqual(reopened.registry.list(), [])
        self.assertEqual(reopened.registry.bind(str(self.project)), original)
        self.assertEqual(reopened.registry.list(include_binding=True)[0]['binding'], binding)
        self.project.rename(self.home / '改名后的旧目录')
        self.project.mkdir()
        file.write_text('同路径另一目录', encoding='utf-8')
        restarted = self.open_direct()
        self.assertEqual(restarted.registry.list(), [])
        with self.assertRaisesRegex(RunnerError, 'Finder'):
            restarted.files.read(str(file))
        self.assertEqual(restarted.registry.bind(str(self.project)), original)
        self.assertNotEqual(restarted.registry.list(include_binding=True)[0]['binding'], binding)
        self.assertEqual(restarted.files.read(str(file))['content'], '同路径另一目录')

    def test_project_role_catalog_and_previous_marker_bound_portable_access(self):
        for name in ('.steep/roles.json', f'{LEGACY_COLLABORATION_DIR}/collaboration.json'):
            with self.subTest(name=name):
                marker = self.project / name
                marker.parent.mkdir(parents=True)
                fd = os.open(self.project, os.O_RDONLY | os.O_DIRECTORY)
                self.addCleanup(os.close, fd)
                self.assertFalse(has_workspace_marker(fd))
                marker.write_text('{}')
                self.assertTrue(has_workspace_marker(fd))
                marker.unlink()
                marker.parent.rmdir()

    def test_configured_sync_directory_is_private_inside_a_bound_project(self):
        sync = self.project / '同步副本'
        sync.mkdir(parents=True)
        self.direct.registry.bind(str(self.project))
        set_sync_directory(self.data, str(sync))
        reopened = self.open_direct()
        record = sync / 'history.md'
        record.write_text('应用的同步数据')
        self.assertEqual(reopened.registry.for_path(self.project)['path'], str(self.project))
        self.assertIsNone(reopened.registry.for_path(sync))
        with self.assertRaisesRegex(RunnerError, '受保护'):
            reopened.registry.bind(str(sync))
        with self.assertRaisesRegex(RunnerError, '受保护'):
            reopened.files.read(str(record))
        with self.assertRaisesRegex(RunnerError, '无法授权'):
            reopened.files.authorize(str(uuid4()), [str(record)])
        self.assertEqual(reopened.files.search_project(self.project, self.project, 'history'), [])

    def test_nested_native_session_preserves_original_cwd_on_resume(self):
        nested = self.project / '子项目'
        nested.mkdir(parents=True)
        workspace = self.direct.registry.bind(str(self.project))
        codex = self.home / '.codex'
        codex.mkdir()
        sid = str(uuid4())
        rollout = codex / 'session.jsonl'
        rollout.write_text('', encoding='utf-8')
        outside = self.home / '别人项目'
        outside.mkdir()
        with closing(sqlite3.connect(codex / 'state_5.sqlite')) as db, db:
            db.execute('CREATE TABLE threads (id TEXT, cwd TEXT, rollout_path TEXT, title TEXT, '
                       'archived INTEGER, source TEXT, updated_at_ms INTEGER)')
            db.executemany('INSERT INTO threads VALUES (?, ?, ?, ?, 0, ?, ?)', [
                (sid, str(nested), str(rollout), '原始子项目上下文', 'vscode', 1),
                (str(uuid4()), str(outside), str(rollout), '未授权项目', 'vscode', 2),
            ])
        claude_folder = re.sub(r'[^A-Za-z0-9-]', '-', str(nested))
        claude = self.home / '.claude' / 'projects' / claude_folder
        claude.mkdir(parents=True)
        claude_id = str(uuid4())
        (claude / f'{claude_id}.jsonl').write_text(json.dumps(
            dict(type='user', cwd=str(nested), message=dict(content='子目录会话'))))
        rows = self.direct.threads('all')
        self.assertEqual({row['id'] for row in rows}, {sid, claude_id})
        self.assertTrue(all(row['workspace'] == workspace['id'] and row['cwd'] == str(nested) for row in rows))
        self.assertEqual({row['id'] for row in self.open_direct().threads(workspace['id'])}, {sid, claude_id})

        models = {'codex': {'available': True, 'default_model': None, 'default_effort': None,
                            'fast_mode': False, 'models': []}}
        adapter = Mock()
        adapter.run_turn.return_value = dict(status='completed', text='保持原目录')
        with (patch('runner.v2.direct_chat.local_models', return_value=models),
              patch('runner.v2.direct_chat.CodexAppServer', return_value=adapter) as opened):
            run = self.direct.send(dict(agent='codex', workspace=workspace['id'], thread_id=sid,
                                        text='继续', model='follow_client'))['run_id']
            deadline = monotonic() + 3
            while monotonic() < deadline and not any(event['run_id'] == run and event['kind'] == 'done'
                                                    for event in self.direct.events_since(0)):
                sleep(.01)
        self.assertEqual(opened.call_args.args[1], nested)
        self.assertIsNone(adapter.run_turn.call_args.args[1])
        self.assertEqual(adapter.run_turn.call_args.kwargs['thread_id'], sid)
        self.assertIn('steep delegate', adapter.run_turn.call_args.kwargs['developer_instructions'])
        self.assertEqual(opened.call_args.kwargs['env']['STEEP_BOUND_WORKSPACE'], str(nested))

    def test_claude_native_default_keeps_local_settings_and_tool_instructions(self):
        self.project.mkdir()
        workspace = self.direct.registry.bind(str(self.project))
        models = {'claude_code': {'available': True, 'default_model': None, 'default_effort': None,
                                  'fast_mode': False, 'models': []}}
        with (patch('runner.v2.direct_chat.local_models', return_value=models),
              patch.object(self.direct, '_spawn', return_value=(Mock(), Mock())) as spawn,
              patch.object(self.direct, '_receive', return_value={'type': 'result', 'result': '完成'}),
              patch.object(self.direct, '_terminate')):
            run = self.direct.send(dict(agent='claude_code', workspace=workspace['id'], text='按目录原规则处理'))['run_id']
            deadline = monotonic() + 3
            while monotonic() < deadline and not any(event['run_id'] == run and event['kind'] == 'done'
                                                    for event in self.direct.events_since(0)):
                sleep(.01)
            job, command = spawn.call_args.args
        self.assertEqual(job['cwd'], self.project)
        self.assertNotIn('--model', command)
        self.assertNotIn('--setting-sources', command)
        self.assertIn('steep delegate', command[command.index('--append-system-prompt') + 1])

    def legacy_workspace(self):
        legacy = self.home / 'legacy-workspace'
        for name in ('First', 'Second', 'Third'):
            (legacy / name).mkdir(parents=True)
        write_legacy_routing(legacy)
        return legacy, self.home / 'legacy-app-data'

    def test_legacy_and_nested_workspace_unbind_reopen_and_restore(self):
        legacy, data = self.legacy_workspace()
        pm = legacy / 'First'
        nested = pm / '项目'
        nested.mkdir()
        shared = legacy / '公共项目'
        shared.mkdir()
        (pm / '跳往核心').symlink_to(shared, target_is_directory=True)
        (legacy / '跳往PM').symlink_to(pm, target_is_directory=True)
        registry = WorkspaceRegistry(legacy, data)
        self.assertEqual(data.stat().st_mode & 0o777, 0o700)
        ids = registry.legacy_ids
        self.assertEqual(set(ids), {'core', 'pm', LEGACY_CREATIVE_WORKSPACE_ID, 'other'})
        presets = {old: registry.get(current) for old, current in ids.items()}
        self.assertEqual(registry.for_path(nested)['id'], ids['pm'])
        adopted = registry.bind(str(nested))
        same_file = WorkspaceRegistry(legacy, data)
        self.assertEqual(same_file.get(ids['pm']), presets['pm'])
        self.assertEqual(registry.unbind(ids['pm']), presets['pm'])
        self.assertIsNone(same_file.get(ids['pm']))
        self.assertIsNone(same_file.for_path(pm))
        self.assertIsNone(same_file.for_path(pm / '跳往核心' / 'note.md'))
        self.assertIsNone(same_file.for_path(legacy / '跳往PM' / 'note.md'))
        self.assertEqual(same_file.for_path(nested), adopted)
        self.assertEqual(same_file.for_path(shared), presets['core'])

        self.assertEqual(registry.unbind(ids['core']), presets['core'])
        self.assertIsNone(registry.for_path(shared))
        self.assertEqual(registry.for_path(presets[LEGACY_CREATIVE_WORKSPACE_ID]['path']), presets[LEGACY_CREATIVE_WORKSPACE_ID])
        for name in (LEGACY_CREATIVE_WORKSPACE_ID, 'other'):
            self.assertEqual(registry.unbind(ids[name]), presets[name])
        creative = Path(presets[LEGACY_CREATIVE_WORKSPACE_ID]['path'])
        moved = creative.rename(legacy / 'Creative-暂时移走')
        restarted = WorkspaceRegistry(legacy, data)
        self.assertEqual(restarted.legacy_ids, ids)
        self.assertEqual(restarted.list(), [adopted])
        self.assertIsNone(restarted.for_path(shared))
        moved.rename(creative)
        self.assertIsNone(restarted.get(ids[LEGACY_CREATIVE_WORKSPACE_ID]))
        for name in ('pm', LEGACY_CREATIVE_WORKSPACE_ID, 'other', 'core'):
            self.assertEqual(restarted.bind(presets[name]['path']), presets[name])
        self.assertEqual(set(row['id'] for row in registry.list()), {*ids.values(), adopted['id']})
        self.assertEqual(registry.for_path(nested), adopted)

    def test_upgrade_imports_presets_once_and_preserves_ordinary_id(self):
        legacy, data = self.legacy_workspace()
        (legacy / 'Third').rename(legacy / '不在预设清单')
        routing = write_legacy_routing(legacy, include_other=False)
        self.project.mkdir()
        metadata = self.project.stat()
        ordinary = f'ws-{uuid4()}'
        unverified = self.home / '旧记录没有目录指纹'
        unverified.mkdir()
        unverified_id = f'ws-{uuid4()}'
        old_format = [{'id': ordinary, 'path': str(self.project), 'device': metadata.st_dev,
                       'inode': metadata.st_ino, 'active': True},
                      {'id': unverified_id, 'path': str(unverified)}]
        data.mkdir()
        state = data / 'registered-workspaces.json'
        state.write_text(json.dumps(old_format))
        migrated = WorkspaceRegistry(data / 'workspace', data, legacy_root=legacy)
        self.assertEqual(set(migrated.legacy_ids), {'core', 'pm', LEGACY_CREATIVE_WORKSPACE_ID})
        self.assertEqual({row['id'] for row in migrated.list()}, {ordinary, *migrated.legacy_ids.values()})
        self.assertEqual(json.loads(state.read_text())['version'], 3)
        self.assertEqual(migrated.root, data / 'workspace')
        routing.unlink()

        (legacy / 'Third').mkdir()
        write_legacy_routing(legacy)
        reopened = WorkspaceRegistry(data / 'workspace', data, legacy_root=legacy)
        self.assertEqual(reopened.legacy_ids, migrated.legacy_ids)
        self.assertNotIn('other', reopened.legacy_ids)
        self.assertEqual({row['id'] for row in reopened.list()}, {ordinary, *migrated.legacy_ids.values()})
        added = reopened.bind(str(legacy / 'Third'))
        self.assertRegex(added['id'], r'^ws-')
        self.assertIsNone(reopened.get(unverified_id))
        self.assertEqual(reopened.bind(str(unverified))['id'], unverified_id)
        self.assertEqual(reopened.unbind(ordinary)['id'], ordinary)
        self.assertEqual(reopened.bind(str(self.project))['id'], ordinary)

    def test_old_registration_keeps_nested_tombstones_and_does_not_consume_yaml_again(self):
        legacy, data = self.legacy_workspace()
        data.mkdir()
        root, nested = legacy, legacy / 'First'
        rows = [dict(id=key, path=str(path), active=active, legacy=True,
                     device=path.stat().st_dev, inode=path.stat().st_ino)
                for key, path, active in (('core', root, True), ('pm', nested, False))]
        state = data / 'registered-workspaces.json'
        state.write_text(json.dumps(dict(version=2, workspaces=rows)))
        registry = WorkspaceRegistry(data / 'workspace', data, legacy_root=legacy)
        self.assertEqual(set(registry.legacy_ids), {'core', 'pm'})
        self.assertEqual(registry.for_path(root)['id'], registry.legacy_ids['core'])
        self.assertIsNone(registry.for_path(nested))
        self.assertEqual(registry.bind(str(nested))['id'], registry.legacy_ids['pm'])

    def test_failed_registration_import_leaves_source_available_for_retry(self):
        legacy, data = self.legacy_workspace()
        with (patch('runner.v2.workspace_registry.atomic', side_effect=OSError('fixture write error')),
              self.assertRaisesRegex(RunnerError, '无法保存')):
            WorkspaceRegistry(legacy, data)
        self.assertFalse((data / 'registered-workspaces.json').exists())
        self.assertTrue((legacy / LEGACY_ROUTING_PATH).is_file())
        registry = WorkspaceRegistry(legacy, data)
        self.assertEqual(len(registry.legacy_ids), 4)

    def test_failed_binding_change_keeps_prior_registration_for_all_instances(self):
        legacy, data = self.legacy_workspace()
        registry = WorkspaceRegistry(legacy, data)
        other = WorkspaceRegistry(legacy, data)
        workspace = registry.legacy_ids['pm']
        pm = registry.get(workspace)
        current_file = registry.file.read_bytes()
        with (patch('runner.v2.workspace_registry.atomic', side_effect=OSError('fixture write error')),
              self.assertRaisesRegex(RunnerError, '无法保存')):
            registry.unbind(workspace)
        self.assertEqual(registry.file.read_bytes(), current_file)
        self.assertEqual(registry.get(workspace), pm)
        self.assertEqual(other.get(workspace), pm)
        registry.unbind(workspace)
        with (patch('runner.v2.workspace_registry.atomic', side_effect=OSError('fixture write error')),
              self.assertRaisesRegex(RunnerError, '无法保存')):
            other.bind(pm['path'])
        self.assertIsNone(registry.get(workspace))
        self.assertIsNone(other.get(workspace))

    def test_legacy_detach_hides_native_history_and_documents_without_changing_source(self):
        legacy, data = self.legacy_workspace()
        pm = legacy / 'First'
        source = pm / 'AGENTS.md'
        source.write_text('预设项目原有规则', encoding='utf-8')
        prior_source = source.stat().st_mtime_ns
        store = V2Store(data, device_identity(data, 'legacy-registry-fixture'), legacy)
        self.addCleanup(store.db.close)
        store.migrate_legacy_tasks()
        direct = DirectChat(store, home=self.home)
        self.addCleanup(direct.close)
        app = SimpleNamespace(direct=direct, v2=store)
        workspace = direct.registry.legacy_ids['pm']
        root_workspace = direct.registry.legacy_ids['core']
        task = store.open_or_get_task(title='历史任务', workspace='pm')
        frozen = dict(workflow_path='old-specialized.yaml', workflow_yaml='frozen content', routing={'workspace': 'pm'})
        with store._tx():
            store._update('v2_tasks', 'id', task['id'], {
                'status': 'cancelled', 'routing_json': json.dumps(dict(workspace='pm', account_default='core')),
                'config_snapshot_json': json.dumps(frozen),
            })
            store.db.execute(
                "INSERT INTO v2_messages (message_id,raw_json,received_at,link_rule,link_reason) "
                "VALUES ('om_pending','{}','2026-01-01','workspace_pending','pm')")
        migrate_workspace_references(store, direct.registry)
        first = store.get_task_detail(task['id'])
        self.assertEqual(store._row("SELECT link_reason FROM v2_messages WHERE message_id='om_pending'")['link_reason'],
                         workspace)
        migrate_workspace_references(store, direct.registry)
        self.assertEqual(store.get_task_detail(task['id']), first)
        self.assertEqual(json.loads(first['routing_json']), dict(workspace=workspace, account_default=root_workspace))
        self.assertEqual(json.loads(first['config_snapshot_json']),
                         dict(frozen, routing={'workspace': workspace}))
        late = store.open_or_get_task(title='同步补到的历史任务', workspace='pm')
        migrate_workspace_references(store, direct.registry)
        self.assertEqual(store.get_task_detail(late['id'])['workspace'], workspace)
        with store._tx():
            store._update('v2_tasks', 'id', late['id'], {'status': 'cancelled'})

        codex = self.home / '.codex'
        codex.mkdir()
        sid = str(uuid4())
        rollout = codex / 'session.jsonl'
        rollout.write_text('', encoding='utf-8')
        with closing(sqlite3.connect(codex / 'state_5.sqlite')) as db, db:
            db.execute('CREATE TABLE threads (id TEXT, cwd TEXT, rollout_path TEXT, title TEXT, archived INTEGER, source TEXT)')
            db.execute('INSERT INTO threads VALUES (?, ?, ?, ?, 0, ?)', (sid, str(pm), str(rollout), '原生历史', 'vscode'))
        self.assertEqual([row['id'] for row in direct.threads(workspace)], [sid])
        self.assertEqual(direct.files.read(str(source))['content'], '预设项目原有规则')

        workspace_unbind(app, {'id': workspace})
        self.assertEqual(direct.threads('all'), [])
        self.assertEqual(direct.threads(root_workspace), [])
        with self.assertRaisesRegex(RunnerError, 'Finder'):
            direct.files.read(str(source))
        self.assertEqual(source.stat().st_mtime_ns, prior_source)
        self.assertEqual(store.get_task_detail(task['id'])['workspace'], workspace)

        workspace_bind(app, {'path': str(pm)})
        self.assertEqual([row['id'] for row in direct.threads(workspace)], [sid])
        self.assertEqual(direct.files.read(str(source))['content'], '预设项目原有规则')
