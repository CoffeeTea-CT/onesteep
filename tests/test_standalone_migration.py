"""Cross-component migration and first-run regressions with generated inputs."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from runner import RunnerError
from runner.deployment import install_launchers
from runner.engine import Engine
from runner.legacy_install import default_data_dir, legacy_data_dir, migrate_legacy_install
from runner.server import App
from runner.store import Store
from runner.sync import Sync, device_identity, get_sync_directory, initialize_local, sync_directory
from runner.v2.api import api_get, api_post
from runner.v2.legacy_roles import LEGACY_ROLE_LIBRARY, migrate_legacy_roles
from runner.v2.legacy_workspaces import LEGACY_ROUTING_PATH
from runner.v2.store_v2 import V2Store

APP = Path(__file__).resolve().parents[1]
ROLE = dict(name='Reviewer', kind='peer', agent='codex', model='follow_client', effort=None, fast_mode=False)


class StandaloneMigrationTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(self.stack.enter_context(TemporaryDirectory())).resolve()
        self.home = self.base / 'home'
        self.home.mkdir()
        self.stack.enter_context(patch.dict(os.environ, {
            'HOME': str(self.home), 'TMPDIR': str(self.base), 'CODEX_HOME': str(self.home / '.codex'),
            'STEEP_RUNNER_NO_FEISHU': '1', 'PATH': '/usr/bin:/bin',
        }))
        self.data = default_data_dir()
        self.project = self.base / 'project'
        self.project.mkdir()

    def app(self, root=None):
        initialize_local(self.data, 'Test device')
        workspace = self.data / 'workspace'
        workspace.mkdir(exist_ok=True)
        store = Store(self.data, device_identity(self.data, 'Test device'), workspace)
        self.stack.callback(store.db.close)
        sync = Sync(store, sync_directory(self.data))
        app = App(store, sync, Engine(store, sync, workspace), APP / 'ui', legacy_root=root)
        self.stack.callback(app.direct.close)
        app.migrate_history()
        migrate_legacy_roles(app.direct.registry, root)
        return app

    def test_fresh_home_bind_both_cli_names_and_save_user_roles(self):
        app = self.app()
        self.assertEqual(api_get(app, urlsplit('/api/v2/workspaces'))['workspaces'], [])
        bound = api_post(app, '/api/v2/workspaces/bind', {'path': str(self.project)})
        workspace = bound['workspaces'][0]['id']
        self.assertTrue(workspace.startswith('ws-'))
        entry = self.base / 'entry'
        entry.write_text('#!/bin/sh\nexec ' + shlex.quote(sys.executable) + ' -B ' +
                         shlex.quote(str(APP / 'standalone.py')) + ' "$@"\n')
        entry.chmod(0o700)
        install_launchers(self.data, entry, self.home)
        for name in ('steep', 'ct'):
            process = subprocess.run([str(self.home / '.local/bin' / name), 'agents'], cwd=self.project,
                                     capture_output=True, text=True, timeout=10, check=True)
            result = json.loads(process.stdout)
            self.assertEqual(result['workspace']['id'], workspace)
            self.assertEqual({row['id'] for row in result['agents']}, {'codex','claude_code','dsh','antigravity'})
        current = api_get(app, urlsplit('/api/v2/roles'))
        settings = current['settings']
        settings['partner_roles']['review'] = dict(name='Reviewer', kind='peer')
        settings['role_defaults']['review'] = {key: ROLE[key] for key in ('agent','model','effort','fast_mode')}
        settings['default_roles'] = {'peer':'review'}
        api_post(app, '/api/v2/roles', dict(settings=settings, revision=current['revision']))
        saved = json.loads((self.data.parent / 'roles.json').read_bytes())
        self.assertEqual(saved['roles']['review']['agent'], 'codex')
        self.assertEqual(saved['default_roles'], {'peer':'review'})
        for directory in ('.claude','.codex','.gemini'):
            self.assertFalse((self.home / directory).exists())
        self.assertEqual(list(self.project.iterdir()), [])

    def test_managed_fixture_with_history_bindings_and_atomic_restart(self):
        old = legacy_data_dir(self.home)
        old.mkdir(parents=True)
        shared = self.base / 'shared'
        project = self.project / 'sample'
        project.mkdir()
        device = device_identity(old, 'Migrated device')
        store = Store(old, device, self.project)
        sync = Sync(store, shared)
        sync.initialize()
        v2 = V2Store(store)
        v2.migrate_legacy_tasks()
        retired = v2.open_or_get_task(title='Frozen', workspace='pm', workflow_id='pm.feishu')
        raw = json.dumps(dict(id='old-1', title='User note', scope='pm', status='running', artifacts=[]))
        store.db.execute('INSERT INTO tasks VALUES (?,?)', ('old-1', raw))
        store.db.close()
        (old / 'managed-install.json').write_text(json.dumps(
            dict(data_dir=str(old), workspace=str(self.project), shared_dir=str(shared))))
        marker = old / 'original.bin'
        marker.write_bytes(b'fixture sentinel')
        routing = self.project / LEGACY_ROUTING_PATH
        routing.parent.mkdir(parents=True)
        routing.write_text('accounts: {work: pm}\nworkspaces:\n  pm: {directory: sample}\n')
        roles = self.project / LEGACY_ROLE_LIBRARY
        roles.parent.mkdir(parents=True)
        roles.write_text(json.dumps(dict(version=1, roles={'review':ROLE})))
        previous = {p: p.read_bytes() for p in (old / 'runner.db', old / 'device.json', marker, routing, roles)}
        source = migrate_legacy_install(self.data)
        self.assertEqual(source, self.project)
        app = self.app(source)
        self.assertEqual(app.s.device['id'], device['id'])
        self.assertEqual(get_sync_directory(self.data), str(shared))
        self.assertEqual((self.data / marker.name).read_bytes(), marker.read_bytes())
        self.assertFalse((self.data / 'managed-install.json').exists())
        self.assertEqual(json.loads((self.data.parent / 'roles.json').read_bytes())['roles']['review'], ROLE)
        entry = app.direct.registry.for_path(project)
        self.assertTrue(entry['id'].startswith('ws-'))
        for identifier in ('old-1', retired['id']):
            detail = app.v2.get_task_detail(identifier)
            self.assertEqual(detail['workspace'], entry['id'])
            self.assertTrue(detail['legacy_readonly'])
            with self.assertRaisesRegex(RunnerError, '只读'):
                app.v2.touch_task(identifier, 'forbidden')
        self.assertEqual(json.loads(app.v2._task('old-1')['legacy_body_json']), json.loads(raw))
        self.assertEqual(migrate_legacy_install(self.data), self.project)
        app.migrate_history()
        self.assertEqual(app.direct.registry.for_path(project), entry)
        self.assertEqual({p: p.read_bytes() for p in previous}, previous)
