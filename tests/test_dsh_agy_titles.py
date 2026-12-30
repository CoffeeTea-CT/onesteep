"""核对 DSH 的原身份、写锁回执与原生标题投影。"""

import fcntl
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from runner.util import RunnerError
from runner.v2.dsh_agy_titles import agy_rename_unavailable, rename_agy, rename_dsh
from runner.v2.dsh_runtime import dsh_executable
from runner.v2.dsh_sessions import _records, dsh_session_path, dsh_session_summary
from runner.v2.native_goals import DshGoals


class DshAgyTitlesTests(TestCase):
    def setUp(self):
        self.probe = os.environ.get('STEEP_TEST_NATIVE_DSH_TITLE')
        self.root = Path(self.enterContext(TemporaryDirectory(prefix='ct-dsh-title-test-'))).resolve()
        self.home = self.root / 'home'
        self.cwd = self.root / 'work'
        for folder in (self.home, self.cwd, self.root / 'tmp', self.root / 'codex'):
            folder.mkdir()
        self.enterContext(patch.dict(os.environ, dict(HOME=str(self.home), TMPDIR=str(self.root / 'tmp'),
                                                     CODEX_HOME=str(self.root / 'codex'),
                                                     DSH_HOME=str(self.home / '.dsh'),
                                                     DSH_TELEMETRY_DISABLED='1', PATH=os.defpath), clear=True))
        self.thread_id = 'session-' + str(uuid4())

    def _fixture(self):
        path = self.home / '.dsh/sessions/fixture' / self.thread_id / 'session.v4.jsonl'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(dict(type='session', id=self.thread_id, cwd=str(self.cwd))) + '\n',
                        encoding='utf-8')
        return dict(agent='dsh', id=self.thread_id, cwd=str(self.cwd), path=str(path))

    def test_requires_exact_session_and_native_title_bounds(self):
        thread = self._fixture()
        with (patch('runner.v2.dsh_agy_titles.dsh_executable', return_value='/fixture/dsh'),
              patch('runner.v2.dsh_agy_titles._run_dsh_title') as native):
            for title, row in [('足' * 27, thread), ('\x1b]标题', thread), ('两个  空格', thread),
                               ('名字', dict(thread, id=str(uuid4()))),
                               ('名字', dict(thread, path=str(self.cwd)))]:
                with self.subTest(title=title, thread=row), self.assertRaises(RunnerError):
                    rename_dsh(self.thread_id, title, row, home=self.home)
            native.assert_not_called()

    def test_duplicate_native_session_id_does_not_select_one_copy(self):
        thread = self._fixture()
        duplicate = Path(thread['path']).parents[2] / 'duplicate' / self.thread_id / 'session.v4.jsonl'
        duplicate.parent.mkdir(parents=True)
        duplicate.write_bytes(Path(thread['path']).read_bytes())
        with (patch('runner.v2.dsh_agy_titles.dsh_executable', return_value='/fixture/dsh'),
              patch('runner.v2.dsh_agy_titles._run_dsh_title') as native,
              self.assertRaisesRegex(RunnerError, '重复身份')):
            rename_dsh(self.thread_id, '新标题', thread, home=self.home)
        native.assert_not_called()

    def test_native_acceptance_must_match_the_requested_session_and_projection(self):
        thread = self._fixture()
        with (patch('runner.v2.dsh_agy_titles.dsh_executable', return_value='/fixture/dsh'),
              patch('runner.v2.dsh_agy_titles._run_dsh_title') as native):
            native.return_value = {'id': str(uuid4()), 'title': '新标题'}
            with self.assertRaisesRegex(RunnerError, '未返回有效的原生改名回执'):
                rename_dsh(self.thread_id, '新标题', thread, home=self.home)
            native.return_value = {'id': self.thread_id, 'title': '新标题'}
            with self.assertRaisesRegex(RunnerError, '原生标题投影尚未更新'):
                rename_dsh(self.thread_id, '新标题', thread, home=self.home)

    def test_title_input_accepts_text_and_numbered_first_message_before_rename(self):
        self._fixture()
        path = self.home / '.dsh/storages/session_projcache/sessions' / (self.thread_id + '.json')
        path.parent.mkdir(parents=True)
        for first in ('原始输入', {'seq': 0, 'text': '原始输入'}):
            rows = {'titleInput': {'val': {'first': first}}}
            path.write_text(json.dumps(dict(version=7, record=dict(identity={'cwd': str(self.cwd)}, rows=rows))))
            summary = dsh_session_summary(self.thread_id, self.home)
            self.assertEqual(summary['title'], '原始输入')
            self.assertFalse(summary['explicit_title'])

    def test_antigravity_disable_reason_names_the_correct_native_client(self):
        for native_cli, reason in ((True, 'CLI.* /rename'), (False, 'IDE.*会话菜单')):
            thread = dict(native_cli=native_cli)
            with self.subTest(native_cli=native_cli):
                self.assertRegex(agy_rename_unavailable(thread), reason)
                with self.assertRaisesRegex(RunnerError, reason):
                    rename_agy(str(uuid4()), '会话标题', thread)

    def test_real_dsh_persists_only_one_title_event_and_respects_the_native_lock(self):
        if not self.probe or not dsh_executable(self.home):
            self.skipTest('设置 STEEP_TEST_NATIVE_DSH_TITLE=1 后使用已安装的 DSH 在隔离目录验收')
        dsh = DshGoals(self.cwd, self.home)
        patchfile = self.root / 'create-fixture.json'
        patchfile.write_text(json.dumps([dict(id=name, disabled=True) for name in (
            'goal-round-driver', 'schedule', 'session-title-llm', 'mcp-manager', 'remote-access')]), encoding='utf-8')
        with dsh._sdk([dsh.executable, '--profile', 'sdk', '--patch', str(patchfile)]) as call:
            call('initialize', dict(provider='deepseek-official', model='deepseek-flash', cwd=str(self.cwd)))
            receipt = call('session/query', dict(sessionId=self.thread_id, contentBlocks=[
                dict(type='text', text='/goal 为原生会话改名造隔离夹具')]))
            self.assertEqual(receipt['kind'], 'command')
        path = Path(dsh_session_path(self.thread_id, self.home))
        original = list(_records(path))
        thread = dict(agent='dsh', id=self.thread_id, cwd=str(self.cwd), path=str(path))
        title = '已同步到原生侧栏'
        with path.with_name('session.lock').open('rb') as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            with self.assertRaisesRegex(RunnerError, '正在 DeepSeek Harness 中打开'):
                rename_dsh(self.thread_id, title, thread, home=self.home)
            self.assertEqual(list(_records(path)), original)
        self.assertEqual(rename_dsh(self.thread_id, title, thread, home=self.home), title)
        renamed = list(_records(path))
        self.assertEqual(renamed[:-1], original)
        self.assertEqual((renamed[-1]['type'], renamed[-1]['data']),
                         ('session/title', dict(title=title, messageSeqs=[], source=dict(kind='user'))))
        self.assertEqual(dsh_session_summary(self.thread_id, self.home)['title'], title)
        stale = dict(thread, _history=dict(explicit_title=True, title='其他窗口改名前的旧标题'))
        with self.assertRaisesRegex(RunnerError, '标题已变化'):
            rename_dsh(self.thread_id, '不应覆盖', stale, home=self.home)
        self.assertEqual(list(_records(path)), renamed)
        projection = self.home / '.dsh/storages/session_projcache/sessions' / (self.thread_id + '.json')
        projection.unlink()  # 模拟事件已经落盘而投影未保存，重试只能补投影。
        self.assertEqual(rename_dsh(self.thread_id, title, thread, home=self.home), title)
        self.assertEqual(list(_records(path)), renamed)
        self.assertEqual(dsh_session_summary(self.thread_id, self.home)['title'], title)
