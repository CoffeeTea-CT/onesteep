from legacy_task_fixtures import historical_task
import tempfile
import unittest
from pathlib import Path

from runner.backup import create_backup, restore_backup
from runner.store import Store
from runner.sync import device_identity
from runner.util import RunnerError, digest


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.s = Store(self.root / 'A', device_identity(self.root / 'A', 'A'))
        with self.s.tx():
            self.s.setmeta('ownership', {'owner': self.s.device['id'], 'epoch': 3})
        self.task = historical_task(self.s, '报告', status='succeeded', content='REPORT')
        self.path = self.root / 'backup.ctbackup'
        self.password = 'test-password-only-123'

    def tearDown(self):
        self.s.db.close()
        self.temp.cleanup()

    def test_restore_keeps_tasks_objects_and_dedup_but_not_execution_identity(self):
        create_backup(self.s, self.path, self.password)
        result = restore_backup(self.path, self.root / 'B', self.password, 'B')
        self.assertFalse(result['can_execute'])
        b = Store(self.root / 'B', device_identity(self.root / 'B', 'B'))
        try:
            self.assertNotEqual(b.device['id'], self.s.device['id'])
            self.assertNotEqual(b.device['private'], self.s.device['private'])
            self.assertTrue(b.meta('paused'))
            with self.assertRaises(RunnerError): b.guard()
            t = b.task(self.task['id'])
            self.assertEqual(b.artifact_content(t['artifacts'][0]), 'REPORT')
            self.assertEqual(b.db.execute('SELECT count(*) FROM requests').fetchone()[0], 1)
        finally: b.db.close()

    def test_bad_password_or_tamper_does_not_create_destination(self):
        create_backup(self.s, self.path, self.password)
        with self.assertRaises(RunnerError): restore_backup(self.path, self.root / 'bad', 'wrong-password-123', 'B')
        self.assertFalse((self.root / 'bad').exists())
        raw = bytearray(self.path.read_bytes()); raw[-1] ^= 1; self.path.write_bytes(raw)
        with self.assertRaises(RunnerError): restore_backup(self.path, self.root / 'bad', self.password, 'B')
        self.assertFalse((self.root / 'bad').exists())

    def test_backup_and_restore_do_not_overwrite(self):
        create_backup(self.s, self.path, self.password)
        with self.assertRaises(FileExistsError): create_backup(self.s, self.path, self.password)
        with self.assertRaises(RunnerError): restore_backup(self.path, self.s.directory, self.password, 'B')

    def test_interrupted_run_is_reconciliation_not_queued(self):
        t = historical_task(self.s, '运行中', status='running')
        create_backup(self.s, self.path, self.password)
        restore_backup(self.path, self.root / 'B', self.password, 'B')
        b = Store(self.root / 'B', device_identity(self.root / 'B', 'B'))
        try: self.assertEqual(b.task(t['id'])['status'], 'needs_reconcile')
        finally: b.db.close()
