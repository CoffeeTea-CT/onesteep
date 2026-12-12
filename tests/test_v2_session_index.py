"""会话列表在重开和本机原生记录增量变化时保持准确。"""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from runner.sync import device_identity
from runner.util import RunnerError
from runner.v2.claude_session_index import INDEX_NAME
from runner.v2.direct_chat import DirectChat
from runner.v2.store_v2 import V2Store
from runner.v2.workspace_registry import WorkspaceRegistry


class SessionIndexTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.workspace = self.home / 'workspace'
        self.pm = self.workspace / 'Primary-Project'
        self.pm.mkdir(parents=True)
        self.data = self.home / 'runner'
        self.store = V2Store(self.data, device_identity(self.data, 'session-index-fixture'), self.workspace)
        self.addCleanup(self.store.db.close)
        registry = WorkspaceRegistry(self.store.workspace, self.store.data_dir)
        registry.bind(str(self.workspace))
        self.project_id = registry.bind(str(self.pm))['id']
        self.store.migrate_legacy_tasks()

    def open(self):
        direct = DirectChat(self.store, home=self.home)
        self.addCleanup(direct.close)
        return direct

    def claude(self, title, when, *, cwd=None):
        folder = re.sub(r'[^A-Za-z0-9-]', '-', str(self.pm))
        path = self.home / '.claude' / 'projects' / folder / f'{uuid4()}.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        self.update_claude(path, title, when, cwd=cwd)
        return path

    def update_claude(self, path, title, when, *, cwd=None):
        path.write_text('\n'.join(map(json.dumps, [
            dict(type='user', cwd=str(cwd or self.pm), customTitle=title, message=dict(content='正文夹具保密标记')),
            dict(type='assistant', message=dict(model='claude', content='回复夹具保密标记')),
        ])))
        os.utime(path, (when, when))

    def block(self, agent, session_id):
        task = self.store.open_or_get_task(title='内部运行')
        self.store.start_node(task['id'], key='work', title='内部节点', role='work', actor=agent,
                              tool=agent, session_id=session_id)

    def test_reopen_reads_only_current_and_permitted_summaries(self):
        older = self.claude('较旧的可见会话', 100)
        latest = self.claude('含 API_KEY=fixture-secret-value 的标题', 200)
        probe = self.claude('Greeting', 300)
        internal = self.claude('隐藏的后台标题', 400)
        outside = self.claude('工作区外的标题', 500, cwd=self.home)
        subfolder = self.pm / '普通目录'
        linked = self.claude('链接工作目录', 180, cwd=subfolder)
        self.block('claude_code', internal.stem)
        direct = self.open()
        with patch.object(direct, '_claude_summary', wraps=direct._claude_summary) as parse:
            rows = direct.threads(self.project_id, 1)
            self.assertEqual([row['id'] for row in rows], [latest.stem])
            self.assertNotIn('fixture-secret-value', rows[0]['title'])
            sources = [call.args[0] for call in parse.call_args_list]
            self.assertTrue({probe, outside, latest} <= set(sources))
            self.assertTrue({older, linked, internal}.isdisjoint(sources))

        cache = self.data / INDEX_NAME
        self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
        cache_text = cache.read_text()
        for private in ('fixture-secret-value', '正文夹具保密标记', '回复夹具保密标记', '隐藏的后台标题', '工作区外的标题', 'Greeting'):
            self.assertNotIn(private, cache_text)

        reopened = self.open()
        with patch.object(reopened, '_claude_summary', wraps=reopened._claude_summary) as parse:
            self.assertEqual([row['id'] for row in reopened.threads(self.project_id, 1)], [latest.stem])
            self.assertNotIn(latest, [call.args[0] for call in parse.call_args_list])
            self.assertNotIn(probe, [call.args[0] for call in parse.call_args_list])
        self.assertEqual(reopened.detail('claude_code', probe.stem)['turns'][0]['reply'], '回复夹具保密标记')

        self.update_claude(latest, '新标题', 200)  # mtime 不变也要识别覆盖写入。
        self.assertEqual(reopened.threads(self.project_id, 1)[0]['title'], '新标题')
        latest.unlink()
        latest.symlink_to(outside)
        self.assertEqual([row['id'] for row in reopened.threads(self.project_id, 1)], [linked.stem])
        subfolder.symlink_to(self.home, target_is_directory=True)
        self.assertEqual([row['id'] for row in reopened.threads(self.project_id, 1)], [older.stem])
        self.assertNotIn(str(latest), cache.read_text())
        self.assertNotIn(str(linked), cache.read_text())

    def test_codex_fills_page_after_visibility_filters_with_legacy_timestamps(self):
        direct = self.open()
        codex = self.home / '.codex'
        codex.mkdir()
        rows = []
        for name, cwd, archived, source, parent, milliseconds, seconds in [
            ('只读第一条', self.pm, 0, 'vscode', None, 0, 18),
            ('只读第二条', self.pm, 0, 'cli', None, 17000, 999),
            ('不同工作区', self.workspace, 0, 'appServer', None, 99000, 99),
            ('受保护目录', self.pm / '.env', 0, 'cli', None, 99000, 99),
            ('已归档', self.pm, 1, 'cli', None, 99000, 99),
            ('子 Agent', self.pm, 0, 'subagent', None, 99000, 99),
            ('挂载子会话', self.pm, 0, 'cli', str(uuid4()), 99000, 99),
            ('内部节点', self.pm, 0, 'cli', None, 99000, 99),
        ]:
            sid = str(uuid4())
            rows.append((sid, str(cwd), archived, source, parent, milliseconds, seconds,
                         name, str(codex / f'{sid}.jsonl')))
            if name == '内部节点':
                self.block('codex', sid)
        with closing(sqlite3.connect(codex / 'state_5.sqlite')) as db, db:
            db.execute('CREATE TABLE threads(id,cwd,archived,source,attached_thread_parent_id,'
                       'updated_at_ms,updated_at,title,rollout_path)')
            db.executemany('INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?)', rows)
        self.assertEqual([row['title'] for row in direct.threads(self.project_id, 2)], ['只读第一条', '只读第二条'])
        self.assertEqual([row['title'] for row in direct.threads('all', 2)], ['不同工作区', '只读第一条'])

    def test_project_pages_reach_old_history_and_keep_ties_across_native_sources(self):
        direct = self.open()
        claude = [self.claude('同一时刻的会话', 100).stem for _ in range(23)]
        codex = self.home / '.codex'
        codex.mkdir()
        db = self.enterContext(closing(sqlite3.connect(codex / 'state_5.sqlite')))
        db.execute('CREATE TABLE threads(id,cwd,archived,source,title,updated_at_ms,rollout_path)')
        ids = [claude[0], *(str(uuid4()) for _ in range(202))]
        with db:
            db.executemany("INSERT INTO threads VALUES (?,?,0,'vscode','历史',?,?)",
                           [(sid, str(self.pm), 100_000, str(codex / (sid + '.jsonl'))) for sid in ids] +
                           [(str(uuid4()), str(self.workspace), 120_000, str(codex / 'recent.jsonl')) for _ in range(62)])
        self.assertTrue(all(row['workspace'] != self.project_id for row in direct.threads()))
        binding = direct._aside_workspace_binding(self.project_id)
        read = direct.library.project_page
        first = read(self.project_id, binding)
        collected = [(row['agent'], row['id']) for row in first['threads']]
        self.assertEqual(len(collected), 20)
        cursor = first['next']
        with db:
            db.execute('DELETE FROM threads WHERE id=?', (collected[-1][1],))
            db.execute("INSERT INTO threads VALUES (?,?,0,'vscode','翻页期间的新消息',130000,?)",
                       (str(uuid4()), str(self.pm), str(codex / 'new.jsonl')))
        while cursor:
            page = read(self.project_id, binding, cursor=cursor)
            self.assertLessEqual(len(page['threads']), 20)
            self.assertTrue(all(row['workspace'] == self.project_id and 'path' not in row for row in page['threads']))
            collected.extend((row['agent'], row['id']) for row in page['threads'])
            self.assertLessEqual(len(collected), len(ids) + len(claude))
            cursor = page['next']
        self.assertEqual(collected, [('codex', sid) for sid in sorted(ids)] + [('claude_code', sid) for sid in sorted(claude)])
        self.assertEqual(read(self.project_id, binding)['threads'][0]['title'], '翻页期间的新消息')
        self.assertTrue(all(row['agent'] == 'claude_code' for row in read(self.project_id, binding, 'claude_code')['threads']))
        with self.assertRaisesRegex(RunnerError, '分页位置无效'):
            read(self.project_id, binding, 'dsh', first['next'])
        with self.assertRaisesRegex(RunnerError, '目录已更换'):
            read(self.project_id, '旧目录的绑定')

    def test_old_window_cannot_send_to_a_replaced_or_rebound_project(self):
        direct = self.open()
        old = direct._aside_workspace_binding(self.project_id)
        self.pm.rename(self.workspace / '原项目')
        self.pm.mkdir()
        direct.registry.bind(str(self.pm))
        self.assertNotEqual(old, direct._aside_workspace_binding(self.project_id))
        body = dict(workspace=self.project_id, workspace_binding=old, agent='codex', text='保留在草稿')
        with patch('runner.v2.direct_chat.local_models', side_effect=AssertionError('不能在错误目录启动')):
            with self.assertRaisesRegex(RunnerError, '重新选择工作区'):
                direct.send(body)
            self.assertFalse(direct.jobs)
        with self.assertRaisesRegex(RunnerError, '有效的工作区绑定'):
            direct.send(dict(body, workspace_binding=None))
