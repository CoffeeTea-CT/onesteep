"""Offline migration of the old workspace channel into the App catalog."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from runner.sync import device_identity
from runner.util import RunnerError, atomic, canonical
from runner.v2.feishu_channels import FILE_NAME, FeishuChannels
from runner.v2.legacy_channel import LEGACY_CHANNEL_PATH, LEGACY_PERSONAL_FILE, migrate_feishu_channels
from runner.v2.legacy_workspaces import LEGACY_ROUTING_PATH
from runner.v2.store_v2 import V2Store
from runner.v2.workspace_registry import WorkspaceRegistry

APP = 'cli_example1234'
OWNER = 'ou_example1234'
CHAT = 'oc_example1234'
SECRET = 'fixture-secret'
START = '2026-01-01T00:00:00+00:00'


class FeishuMigrationTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.legacy = self.base / 'old-projects'
        self.data = self.base / 'runner'
        project = self.legacy / 'Project'
        project.mkdir(parents=True)
        self.path(LEGACY_ROUTING_PATH).write_text('accounts: {work: pm}\nworkspaces: {pm: {directory: Project}}\n')
        self.registry = WorkspaceRegistry(self.data / 'workspace', self.data, legacy_root=self.legacy)
        self.store = V2Store(self.data, device_identity(self.data, 'channel-migration'), self.registry.root)
        self.addCleanup(self.store.db.close)
        self.source = self.path(LEGACY_CHANNEL_PATH)
        self.original = dict(account='work', application='runner', expected_app_id=APP,
                             owner_open_id=OWNER, chat_id=CHAT, start_at=START, display_name='旧通道',
                             enabled=True, exclusive_chat_confirmed=True, auto_send_enabled=False)
        self.source.write_text(json.dumps(self.original))
        self.path('.agent/integrations/feishu-cli/runner/accounts.json').write_text(
            json.dumps(dict(accounts=dict(work=dict(appId=APP)))))
        self.credentials = self.path('.agent/private/feishu-cli/runner/work.app-secret')
        atomic(self.credentials, SECRET.encode())

    def path(self, relative):
        path = self.legacy / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def migrate(self):
        return migrate_feishu_channels(self.store, self.registry, legacy_root=self.legacy)

    def manager(self):
        manager = FeishuChannels(self.store, registry=lambda: self.registry, ready=lambda: True,
                                 can_run=lambda: False, wake=lambda: None)
        self.addCleanup(manager.close)
        return manager

    def test_one_import_preserves_preferences_identity_watermark_and_source(self):
        legacy_id = 'managed-' + hashlib.sha256(canonical(['work', 'runner', APP, OWNER, CHAT]).encode()).hexdigest()[:24]
        file = self.data / FILE_NAME
        atomic(file, canonical(dict(version=1, channels={}, managed={
            legacy_id: dict(name='已重命名', enabled=False, workspace='pm'),
        })).encode())
        binding = dict(account='work', application='runner', expected_app_id=APP, chat_id=CHAT, owner_open_id=OWNER)
        watermark = '2026-01-02T00:00:00+00:00'
        self.store.s.setmeta(f'v2_feishu:work:{CHAT}', dict(binding=binding, watermark=watermark))
        original = self.source.read_bytes()
        self.assertTrue(self.migrate())
        self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        record, = json.loads(file.read_bytes())['channels'].values()
        self.assertEqual(record['app_secret'], SECRET)
        self.assertFalse(record['auto_send_enabled'])
        view, = self.manager().state()['channels']
        self.assertEqual((view['name'], view['account'], view['workspace'], view['watermark'], view['enabled']),
                         ('已重命名', 'work', self.registry.legacy_ids['pm'], watermark, False))
        self.assertNotIn(SECRET, json.dumps(view))
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(self.credentials.read_bytes(), SECRET.encode())
        self.source.write_text('damaged intentionally after migration')
        self.assertFalse(self.migrate())
        self.assertEqual(record, next(iter(json.loads(file.read_bytes())['channels'].values())))

    def test_retry_after_credentials_error_or_atomic_write_failure(self):
        file = self.data / FILE_NAME
        self.credentials.chmod(0o644)
        with self.assertRaisesRegex(RunnerError, '无法迁移'):
            self.migrate()
        self.assertFalse(file.exists())
        self.credentials.chmod(0o600)
        with patch('runner.v2.legacy_channel.atomic', side_effect=OSError):
            with self.assertRaisesRegex(RunnerError, '无法迁移'):
                self.migrate()
        self.assertFalse(file.exists())
        self.assertTrue(self.migrate())
        view, = self.manager().state()['channels']
        self.assertEqual(view['workspace'], self.registry.legacy_ids['pm'])

    def test_prior_personal_binding_uses_the_single_catalog(self):
        personal = dict(app_id='cli_personal123', owner_open_id='ou_personal123', chat_id='oc_personal123',
                        workspace='pm', app_secret='personal-secret', bot_open_id='ou_bot1234',
                        bot_name='原有机器人', enabled=True, start_at=START)
        old_file = self.data / LEGACY_PERSONAL_FILE
        atomic(old_file, canonical(personal).encode())
        self.assertTrue(self.migrate())
        manager = self.manager()
        view = next(row for row in manager.state()['channels'] if row['app_id'] == personal['app_id'])
        manager.configure(dict(action='pause', id=view['id']))
        view = next(row for row in manager.state()['channels'] if row['id'] == view['id'])
        self.assertFalse(view['enabled'])
        self.assertEqual(view['workspace'], self.registry.legacy_ids['pm'])
        self.assertEqual(json.loads(old_file.read_bytes()), personal)
