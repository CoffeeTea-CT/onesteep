"""Codex 侧栏候选排序与请求内目录复用。"""
from contextlib import closing
from itertools import islice
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from runner.v2.direct_chat import DirectChat, _codex_request
from runner.v2.direct_partners import BOT_TASK_HEADER
from runner.v2.schema import session_uuid
from runner.util import safe_text


class RegistryFixture:
    def __init__(self, home):
        self.workspaces = [
            dict(id='core', name='Core', path=(home / 'workspace').resolve()),
            dict(id='pm', name='PM', path=(home / 'workspace/PM').resolve()),
        ]
        self.calls = {}

    def for_path(self, raw):
        self.calls[raw] = self.calls.get(raw, 0) + 1
        try:
            path = Path(raw).resolve()
        except (OSError, RuntimeError, TypeError, ValueError):
            return None
        matches = [row for row in self.workspaces if path.is_relative_to(row['path'])]
        return max(matches, key=lambda row: len(row['path'].parts), default=None)


def reference_rows(home, registry, *, workspace='all', blocked=(), limit=60):
    """重放旧版一次性读取完整记录的结果，作为排序与筛选基准。"""
    codex = home / '.codex'
    db = codex / 'state_5.sqlite'
    with closing(sqlite3.connect(db)) as connection:
        connection.row_factory = sqlite3.Row
        columns = {row['name'] for row in connection.execute('PRAGMA table_info(threads)')}
        fields = ('id', 'cwd', 'rollout_path', 'name', 'title', 'preview', 'first_user_message',
                  'model', 'reasoning_effort', 'updated_at_ms', 'updated_at')
        selected = ','.join(field for field in fields if field in columns)
        query = (f"SELECT {selected} FROM threads WHERE archived=0 AND source IN ('vscode','cli','appServer') "
                 'ORDER BY COALESCE(NULLIF(updated_at_ms,0),updated_at*1000,NULL,0) DESC,id')
        rows = []
        for record in connection.execute(query):
            row = dict(record)
            if ('codex', row['id']) in blocked or not isinstance(row['rollout_path'], str) or not row['rollout_path']:
                continue
            if any((row.get(key) or '').startswith(BOT_TASK_HEADER)
                   for key in ('first_user_message', 'title', 'preview')):
                continue
            try:
                path = Path(row['rollout_path']).resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            if not path.is_relative_to(codex) or path.suffix != '.jsonl':
                continue
            directory = registry.for_path(row['cwd'])
            if directory is None or (workspace != 'all' and directory['id'] != workspace):
                continue
            if not session_uuid(row['id']):
                continue
            title = row.get('name') or next((clean for key in ('title', 'preview', 'first_user_message')
                if (clean := _codex_request(row.get(key), extract_images=False)[0])), '')
            rows.append(dict(agent='codex', id=row['id'], cwd=row['cwd'], workspace=directory['id'],
                             directory=directory['name'], title=safe_text(title).strip()[:180] or '未命名对话',
                             model=row.get('model'), effort=row.get('reasoning_effort'),
                             updated_at_ms=row.get('updated_at_ms') or (row.get('updated_at') or 0) * 1000,
                             path=path))
            if len(rows) == limit:
                break
        return rows


class CodexRowsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name).resolve()
        self.codex = self.home / '.codex'
        self.sessions = self.codex / 'sessions'
        self.sessions.mkdir(parents=True)
        self.rollout = self.sessions / 'fixture.jsonl'
        self.rollout.write_text('{}\n', encoding='utf-8')
        self.external_rollout = self.home / 'external.jsonl'
        self.external_rollout.write_text('{}\n', encoding='utf-8')
        self.rollout_link = self.sessions / 'external-link.jsonl'
        self.rollout_link.symlink_to(self.external_rollout)
        self.internal_rollout_link = self.sessions / 'internal-link.jsonl'
        self.internal_rollout_link.symlink_to(self.rollout)
        self.workspace = self.home / 'workspace'
        self.pm = self.workspace / 'PM'
        self.pm.mkdir(parents=True)
        self.registry = RegistryFixture(self.home)
        self.direct = object.__new__(DirectChat)
        self.direct.home = self.home
        self.direct.registry = self.registry
        self.db = self.codex / 'state_5.sqlite'
        connection = sqlite3.connect(self.db)
        with connection:
            connection.execute('''CREATE TABLE threads (
                id TEXT PRIMARY KEY, cwd TEXT, rollout_path TEXT, archived INTEGER, source TEXT,
                title TEXT, preview TEXT, first_user_message TEXT, name TEXT, model TEXT,
                reasoning_effort TEXT, updated_at_ms INTEGER, updated_at INTEGER
            )''')
        connection.close()

    def insert(self, *, cwd=None, rollout=None, timestamp=1, source='vscode', archived=0,
               title='会话', preview='', first_user_message='', name='', session_id=None):
        session_id = session_id or str(uuid4())
        cwd = cwd or str(self.pm)
        rollout = rollout or str(self.rollout)
        connection = sqlite3.connect(self.db)
        with connection:
            connection.execute('''INSERT INTO threads
                (id,cwd,rollout_path,archived,source,title,preview,first_user_message,name,
                 model,reasoning_effort,updated_at_ms,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (session_id, cwd, rollout, archived, source, title, preview, first_user_message, name,
                 'gpt-fixture', 'medium', timestamp, 0))
        connection.close()
        return session_id

    @staticmethod
    def projection(rows):
        return [(row['id'], row['title'], row['workspace'], row['updated_at_ms'], row['path']) for row in rows]

    def test_bot_history_is_hidden_before_and_after_rename(self):
        self.insert(first_user_message='你是本轮独立只读搭档。完成下面的任务并把证据交还主 Agent。旧任务')
        self.insert(first_user_message=BOT_TASK_HEADER + '新任务')
        visible = self.insert(first_user_message='请 @方案搭档 核对清单')
        self.assertEqual([row['id'] for row in self.direct._codex_rows()], [visible])

    def test_sorted_batches_match_previous_rows_and_reuse_workspace_lookup(self):
        long_context = '背景材料' * 320
        for index in range(130):
            self.insert(timestamp=10000 - index,
                        first_user_message=BOT_TASK_HEADER + long_context,
                        title='隐藏的搭档会话')
        ids = []
        for index in range(70):
            ids.append(self.insert(timestamp=5000 - index // 3, title='', preview=f'摘要 {index}',
                                   first_user_message=f'首条消息 {index} {long_context}'))
        parent_id = self.insert(timestamp=20000, cwd=str(self.workspace), title='父工作区会话')
        self.insert(timestamp=19000, cwd=str(self.home), title='未绑定目录')
        self.insert(timestamp=18000, rollout=str(self.rollout_link), title='外部历史')
        self.insert(timestamp=17000, source='subagent', title='子 Agent')
        self.insert(timestamp=16000, archived=1, title='已归档')
        blocked = {('codex', ids[-1])}

        actual = list(islice(self.direct._codex_rows(blocked=blocked), 60))
        expected = reference_rows(self.home, RegistryFixture(self.home), blocked=blocked, limit=60)
        self.assertEqual(self.projection(actual), self.projection(expected))
        self.assertEqual(len(actual), 60)
        self.assertEqual(actual[0]['id'], parent_id)
        self.assertTrue({row['id'] for row in actual[1:]}.issubset(set(ids[:-1])))
        self.assertEqual(actual[0]['workspace'], 'core')
        self.assertEqual(self.registry.calls[str(self.pm)], 1)

    def test_workspace_filter_uses_nested_binding_and_observes_unbind_next_request(self):
        ids = [self.insert(timestamp=100 - index) for index in range(5)]
        self.insert(timestamp=120, cwd=str(self.workspace), title='父级工作区')

        actual = list(islice(self.direct._codex_rows(workspace='pm'), 60))
        expected = reference_rows(self.home, RegistryFixture(self.home), workspace='pm', limit=60)
        self.assertEqual(self.projection(actual), self.projection(expected))
        self.assertEqual([row['id'] for row in actual], ids)
        self.assertEqual(self.registry.calls[str(self.pm)], 1)

        linked_id = self.insert(rollout=str(self.internal_rollout_link))
        linked_row, = self.direct._codex_rows(thread_id=linked_id)
        self.assertEqual(linked_row['path'], self.rollout.resolve())

        self.registry.workspaces = self.registry.workspaces[:1]
        self.registry.calls.clear()
        self.assertEqual(list(self.direct._codex_rows(workspace='pm')), [])
        self.assertEqual(self.registry.calls[str(self.pm)], 1)

    def test_rollout_paths_keep_resolve_behavior_for_leaf_links_and_parent_segments(self):
        nested = self.sessions / 'nested'
        nested.mkdir()
        parent_link = self.codex / 'session-alias'
        parent_link.symlink_to(self.sessions, target_is_directory=True)
        paths = [
            self.rollout,
            self.internal_rollout_link,
            nested / '..' / self.rollout.name,
            parent_link / self.rollout.name,
        ]
        for path in paths:
            self.insert(rollout=str(path))

        actual = list(self.direct._codex_rows())
        expected = reference_rows(self.home, RegistryFixture(self.home), limit=60)
        self.assertEqual(self.projection(actual), self.projection(expected))
        self.assertEqual({row['path'] for row in actual}, {self.rollout.resolve()})

    def test_empty_workspace_result_scans_beyond_multiple_batches(self):
        for index in range(130):
            self.insert(cwd=str(self.workspace), timestamp=130 - index)

        actual = list(self.direct._codex_rows(workspace='pm'))
        expected = reference_rows(self.home, RegistryFixture(self.home), workspace='pm', limit=60)
        self.assertEqual(self.projection(actual), self.projection(expected))
        self.assertEqual(actual, [])
        self.assertEqual(self.registry.calls[str(self.workspace)], 1)


if __name__ == '__main__':
    unittest.main()
