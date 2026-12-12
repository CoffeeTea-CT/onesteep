import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from runner.store import Store
from runner.util import RunnerError, digest


class StoreTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.make_store('primary')

    def make_store(self, name):
        store = Store(self.root / name, {'id': 'A', 'name': 'A'})
        self.addCleanup(store.db.close)
        return store

    def test_snapshot_preserves_history_and_prior_request_records(self):
        data = {
            'tasks': [{'id': 'old', 'title': '历史任务', 'status': 'waiting_user',
                       'updated_at': '2026-11-23', 'question': {'id': 'prior-question'}}],
            'actions': [{'id': 'old-action', 'state': 'verified'}],
            'requests': [['prior-request', '{}', '{"id":"old"}']],
            'paused': True,
        }
        with self.store.tx():
            self.store.load_snapshot(data)
        saved = self.store.snapshot()
        restored = self.make_store('restored')
        with restored.tx():
            restored.load_snapshot(saved)

        self.assertEqual(restored.snapshot(), saved)
        self.assertEqual(restored.task('old')['question']['id'], 'prior-question')

    def test_historical_artifact_reads_verify_inline_and_stored_bodies(self):
        content = '历史报告'
        artifact = {'id': 'report', 'sha256': digest(content.encode()), 'content': content}
        self.assertEqual(self.store.artifact_content(artifact), content)
        with self.assertRaisesRegex(RunnerError, '校验失败'):
            self.store.artifact_content(dict(artifact, content='内容不一致'))
        with self.store.tx():
            metadata = self.store.artifact_meta(artifact)
            self.store.db.execute('INSERT INTO tasks VALUES (?,?)',
                                  ('old', json.dumps({'id': 'old', 'artifacts': [metadata]})))
        self.assertEqual(self.store.artifact_content(self.store.task('old')['artifacts'][0]), content)
        self.assertNotIn('content', metadata)


if __name__ == '__main__':
    unittest.main()
