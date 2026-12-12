"""延迟图片只经过原生历史的同一窗口和授权。"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from urllib.parse import urlparse
from uuid import uuid4

from runner.sync import device_identity
from runner.util import RunnerError
from runner.v2.api import api_get
from runner.v2.direct_chat import DirectChat
from runner.v2.direct_media import assign_message_images
from runner.v2.native_history import turn_signatures
from runner.v2.store_v2 import V2Store


class NativeMediaTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.data = self.home / 'data'
        root = self.data / 'workspace'
        root.mkdir(parents=True)
        self.project = self.home / '项目'
        self.project.mkdir()
        native = self.home / '.codex'
        native.mkdir()
        self.sid = str(uuid4())
        self.scope = str(uuid4())
        self.log = native / f'{self.sid}.jsonl'
        self.local_file = self.project / '原图.png'
        self.local_file.write_bytes(b'original image bytes')
        self.data_uri = 'data:image/png;base64,aW1hZ2U='
        self.write_turn('第一轮', [self.data_uri, str(self.local_file), self.data_uri])
        with closing(sqlite3.connect(native / 'state_5.sqlite')) as db, db:
            db.execute('CREATE TABLE threads(id, cwd, rollout_path, title, archived, source, updated_at_ms)')
            db.execute("INSERT INTO threads VALUES (?, ?, ?, ?, 0, 'vscode', 1)",
                       (self.sid, str(self.project), str(self.log), '隔离样本'))
        self.store = V2Store(self.data, device_identity(self.data, 'test'), root)
        self.addCleanup(self.store.db.close)
        self.store.migrate_legacy_tasks()
        self.direct = DirectChat(self.store, home=self.home)
        self.addCleanup(self.direct.close)
        self.binding = self.direct.registry.bind(str(self.project))['id']

    def write_turn(self, text, urls):
        content = [dict(type='input_text', text=text)]
        content += [dict(type='input_image', image_url=url) for url in urls]
        records = [dict(type='event_msg', payload=dict(type='task_started')),
                   dict(type='response_item', payload=dict(type='message', role='user', content=content)),
                   dict(type='event_msg', payload=dict(type='task_complete', last_agent_message='回答'))]
        with self.log.open('a', encoding='utf-8') as file:
            file.writelines(json.dumps(record) + '\n' for record in records)

    def detail(self, scope=None):
        return self.direct.detail('codex', self.sid, media_scope=scope)

    def test_unavailable_image_and_repeated_image_keep_message_ownership(self):
        for url in (self.data_uri, '/v2/direct/media/scoped-token'):
            turn = {'timeline': [{'kind': 'progress', 'text': '公开进度'},
                                 {'kind': 'supplement', 'index': 0, 'images': [2, 3, 4]}]}
            assign_message_images(turn, [None, url, url, None, url])
            self.assertEqual(turn['images'], [url, url])
            self.assertEqual(turn['timeline'][1]['images'], [1])

    def test_compatible_payload_and_current_scope_with_inline_and_local_images(self):
        before = self.detail()
        lazy = self.detail(self.scope)
        invalid_scope = self.detail('invalid')
        self.assertEqual(before, invalid_scope)
        old_images = before['turns'][0]['images']
        refs = lazy['turns'][0]['images']
        self.assertEqual(len(refs), 2)
        self.assertTrue(all(ref.startswith('/v2/direct/media/') for ref in refs))
        self.assertEqual(refs, self.detail(self.scope)['turns'][0]['images'])
        fixed = []
        for ref in refs:
            token = ref.rsplit('/', 1)[1]
            app = SimpleNamespace(v2=self.store, direct=self.direct)
            fixed.append(api_get(app, urlparse('/api' + ref), self.scope)['data'])
            with self.assertRaises(RunnerError):
                self.direct.read_media(token, str(uuid4()))
        self.assertEqual(old_images, fixed)
        lazy['turns'][0]['images'] = fixed
        self.assertEqual(before, lazy)

    def test_known_revision_requires_the_same_window_and_complete_media_mapping(self):
        self.direct.media.max_groups = 1
        before = self.detail(self.scope)
        revision = before['history_revision']
        retrieval = self.direct.detail('codex', self.sid, media_scope=self.scope, known_revision=revision)
        self.assertEqual(retrieval, dict(unchanged=True, id=self.sid, agent='codex', workspace=self.binding,
                                         history_revision=revision))
        other = str(uuid4())
        second = self.direct.detail('codex', self.sid, media_scope=other, known_revision=revision)
        self.assertNotIn('unchanged', second)
        self.assertNotEqual(second['turns'][0]['images'], before['turns'][0]['images'])
        self.assertNotIn('unchanged', self.direct.detail('codex', self.sid, media_scope=self.scope,
                                                        known_revision=revision))
        self.direct.media.max_bytes = 1
        limited = self.detail(self.scope)
        self.assertEqual(self.detail()['turns'], limited['turns'])
        self.assertNotIn('unchanged', self.direct.detail('codex', self.sid, media_scope=self.scope,
                                                        known_revision=revision))

    def test_larger_rewrite_cannot_keep_an_old_image_link(self):
        before = self.detail(self.scope)
        token = before['turns'][0]['images'][0].rsplit('/', 1)[1]
        native = self.log.stat()
        self.log.write_bytes(b'')
        self.write_turn('这是替换内容' * 300, ['data:image/png;base64,bmV3'])
        self.assertEqual(self.log.stat().st_ino, native.st_ino)
        self.assertGreater(self.log.stat().st_size, native.st_size)
        with self.assertRaisesRegex(RunnerError, '失效'):
            self.direct.read_media(token, self.scope)

    def test_incremental_append_preserves_old_image_and_rejects_unbind(self):
        initial = self.detail(self.scope)
        token = initial['turns'][0]['images'][0].rsplit('/', 1)[1]
        self.write_turn('第二轮', ['data:image/png;base64,bmV3'])
        delta = self.direct.history_changes('codex', self.sid, initial['history_revision'], timeout=1,
                                            media_scope=self.scope)
        self.assertEqual(delta['replace_from'], 1)
        self.assertTrue(delta['thread']['turns'][0]['images'][0].startswith('/v2/direct/media/'))
        self.assertEqual(self.direct.read_media(token, self.scope)['data'], self.data_uri)
        self.direct.registry.unbind(self.binding)
        with self.assertRaisesRegex(RunnerError, '无权访问'):
            self.direct.read_media(token, self.scope)

    def test_local_image_symlink_switch_and_native_file_replacement_are_denied(self):
        initial = self.detail(self.scope)
        inline, local = [url.rsplit('/', 1)[1] for url in initial['turns'][0]['images']]
        other_workspace = self.home / '另一个已绑定项目'
        other_workspace.mkdir()
        self.direct.registry.bind(str(other_workspace))
        outside = other_workspace / '外部.png'
        outside.write_bytes(b'private')
        self.local_file.unlink()
        self.local_file.symlink_to(outside)
        with self.assertRaisesRegex(RunnerError, '无权访问'):
            self.direct.read_media(local, self.scope)
        self.log.rename(self.log.with_suffix('.bak'))
        self.write_turn('不是原内容', [])
        with self.assertRaisesRegex(RunnerError, '失效'):
            self.direct.read_media(inline, self.scope)

    def test_turn_fingerprint_detects_changed_inline_media(self):
        raw = 'data:image/png;base64,' + 'a' * 40_000
        turn = [{'text': '留存的原文', 'images': [raw]}]
        changed = [{'text': '留存的原文', 'images': [raw[:-1] + 'b']}]
        self.assertEqual(turn_signatures(turn), turn_signatures(turn))
        self.assertNotEqual(turn_signatures(turn), turn_signatures(changed))
