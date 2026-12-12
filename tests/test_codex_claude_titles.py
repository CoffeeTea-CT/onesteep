from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from runner.util import RunnerError
from runner.v2.claude_session_index import projected_summary, source_stamp
from runner.v2.codex_claude_titles import rename_claude, rename_codex


SESSION_ID = '550e8400-e29b-41d4-a716-446655440000'
OTHER_ID = '550e8400-e29b-41d4-a716-446655440001'


class NativeTitleTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix='steep-native-title-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.home = self.root / 'home'
        self.cwd = self.root / 'workspace'
        self.cwd.mkdir()
        self.projects = self.home / '.claude/projects/-workspace'
        self.projects.mkdir(parents=True)
        self.path = self.projects / (SESSION_ID + '.jsonl')
        line = dict(type='user', sessionId=SESSION_ID, cwd=str(self.cwd), message=dict(content='历史正文'))
        self.history = (json.dumps(line, ensure_ascii=False) + '\n').encode('utf-8')
        self.path.write_bytes(self.history)
        self.thread = dict(agent='claude_code', id=SESSION_ID, cwd=str(self.cwd), path=self.path,
                           _source_stamp=source_stamp(self.path.stat()))

    def test_claude_appends_native_metadata_to_the_same_session(self):
        other = self.projects / (OTHER_ID + '.jsonl')
        other.write_bytes(self.history)
        for title in ('同步到 Claude Code 🪴', '再次修改「名称」'):
            self.assertEqual(rename_claude(SESSION_ID, title, self.thread, home=self.home), title)
        content = self.path.read_bytes()
        self.assertTrue(content.startswith(self.history))
        self.assertEqual(other.read_bytes(), self.history)
        self.assertEqual(projected_summary(self.path, '', lambda message: message['content'])[:3],
                         ('历史正文', '再次修改「名称」', str(self.cwd)))
        metadata = [json.loads(line) for line in content[len(self.history):].splitlines()]
        self.assertEqual(metadata, [
            dict(type='custom-title', customTitle='同步到 Claude Code 🪴', sessionId=SESSION_ID),
            dict(type='custom-title', customTitle='再次修改「名称」', sessionId=SESSION_ID),
        ])

    def test_claude_concurrent_writes_keep_whole_entries(self):
        titles = [f'并行会话标题 {number}' for number in range(20)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda title: rename_claude(SESSION_ID, title, self.thread, home=self.home), titles))
        self.assertEqual(results, titles)
        content = self.path.read_bytes()
        self.assertTrue(content.startswith(self.history))
        self.assertCountEqual([json.loads(line)['customTitle'] for line in content[len(self.history):].splitlines()], titles)

    def test_claude_retry_preserves_title_and_does_not_append_again(self):
        title = '同步到 Claude Code'
        rename_claude(SESSION_ID, title, self.thread, home=self.home)
        # 后续日志不一定是标题元数据，重试仍应找到它之前的有效记录。
        with self.path.open('ab') as output:
            output.write(self.history)
        before = self.path.read_bytes()
        self.assertEqual(rename_claude(SESSION_ID, title, self.thread, home=self.home), title)
        self.assertEqual(self.path.read_bytes(), before)

    def test_claude_refuses_missing_incomplete_and_redirected_source(self):
        other = self.root / 'another-native-record.jsonl'
        self.path.write_bytes(self.history + b'{"partial"')
        with self.assertRaisesRegex(RunnerError, '写入未结束'):
            rename_claude(SESSION_ID, '新名字', self.thread, home=self.home)
        self.path.unlink()
        with self.assertRaises(RunnerError):
            rename_claude(SESSION_ID, '新名字', self.thread, home=self.home)
        self.assertFalse(self.path.exists())
        other.write_bytes(self.history)
        self.path.symlink_to(other)
        with self.assertRaises(RunnerError):
            rename_claude(SESSION_ID, '新名字', self.thread, home=self.home)
        self.assertEqual(other.read_bytes(), self.history)

    def test_claude_refuses_atomic_replacement_with_same_name(self):
        moved = self.path.with_suffix('.original')
        self.path.rename(moved)
        self.path.write_bytes(self.history)
        with self.assertRaisesRegex(RunnerError, '会话记录已变化'):
            rename_claude(SESSION_ID, '新名字', self.thread, home=self.home)
        self.assertEqual(self.path.read_bytes(), self.history)
        self.assertEqual(moved.read_bytes(), self.history)

    def codex_rename(self, prior, after):
        thread = dict(self.thread, agent='codex')
        api = MagicMock()
        api.request.side_effect = ({'thread': prior}, {}, {'thread': after})
        with patch('runner.v2.codex_claude_titles.CodexGoals') as adapter:
            adapter.return_value._server.return_value.__enter__.return_value = api
            try:
                return rename_codex(SESSION_ID, '同步到 Codex', thread, executable='fixture-codex', home=self.home)
            finally:
                self.rpc = api.request.call_args_list

    def test_codex_reads_same_session_takes_native_write_and_checks_receipt(self):
        prior = dict(id=SESSION_ID, cwd=str(self.cwd), path=str(self.path), name='原名')
        updated = dict(prior, name='同步到 Codex')
        self.assertEqual(self.codex_rename(prior, updated), '同步到 Codex')
        self.assertEqual([call.args for call in self.rpc], [
            ('thread/read', {'threadId': SESSION_ID, 'includeTurns': False}),
            ('thread/name/set', {'threadId': SESSION_ID, 'name': '同步到 Codex'}),
            ('thread/read', {'threadId': SESSION_ID, 'includeTurns': False}),
        ])
        self.assertEqual(self.codex_rename(updated, updated), '同步到 Codex')
        self.assertEqual(len(self.rpc), 1)

    def test_codex_rejects_mismatched_identity_and_false_success(self):
        prior = dict(id=SESSION_ID, cwd=str(self.cwd), path=str(self.path), name='原名')
        for bad in (dict(prior, id=OTHER_ID), dict(prior, cwd=str(self.root)), dict(prior, path=str(self.cwd))):
            with self.assertRaisesRegex(RunnerError, '记录已变化'):
                self.codex_rename(bad, prior)
            self.assertEqual(len(self.rpc), 1)
        with self.assertRaisesRegex(RunnerError, '未读回新标题'):
            self.codex_rename(prior, prior)
