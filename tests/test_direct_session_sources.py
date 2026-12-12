"""按实际绑定、原生日志和精确文本位置验收跨会话搜索。"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from runner.sync import device_identity
from runner.util import RunnerError
from runner.v2.direct_chat import DirectChat
from runner.v2.direct_session_sources import preview, search, verify
from runner.v2.store_v2 import V2Store


class SessionSourcesTests(unittest.TestCase):
    def setUp(self):
        home = self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        project, other, logs = home / '仓储', home / '另一项目', home / '.codex' / 'sessions'
        for path in (project, other, logs):
            path.mkdir(parents=True)
        data = home / 'app-data'
        root = data / 'workspace'
        root.mkdir(parents=True)
        store = V2Store(data, device_identity(data, 'test-host'), root)
        self.addCleanup(store.db.close)
        store.migrate_legacy_tasks()
        self.direct = DirectChat(store, home=home)
        self.addCleanup(self.direct.close)
        self.workspace = self.direct.registry.bind(str(project))['id']
        self.other = self.direct.registry.bind(str(other))['id']
        self.source = str(uuid4())
        self.other_id = str(uuid4())
        self.path = logs / (self.source + '.jsonl')
        self.log(self.path, '早期库存资料。', '同一答复内容 😀\n@role:review 这是来源材料。')
        foreign = logs / 'foreign.jsonl'
        self.log(foreign, '早期库存别区不能返回。', '其他区。')
        recent = logs / 'recent.jsonl'
        self.log(recent, '近期问题。', '近期答复。')
        with closing(sqlite3.connect(logs.parent / 'state_5.sqlite')) as db, db:
            db.execute('CREATE TABLE threads (id, cwd, archived, source, title, updated_at_ms, rollout_path)')
            db.executemany('INSERT INTO threads VALUES (?, ?, 0, ?, ?, ?, ?)', [
                (self.source, str(project), 'vscode', '同名会话', 1, str(self.path)),
                (self.other_id, str(other), 'vscode', '同名会话', 100, str(foreign)),
                *((str(uuid4()), str(project), 'vscode', f'会话 {index}', index + 2, str(recent))
                  for index in range(75)),
            ])

    @staticmethod
    def log(path, prompt, reply):
        records = [
            dict(type='event_msg', payload=dict(type='task_started')),
            dict(type='response_item', payload=dict(type='message', role='user', content=prompt)),
            dict(type='event_msg', payload=dict(type='task_complete', last_agent_message=reply)),
        ]
        path.write_text(''.join(json.dumps(record) + '\n' for record in records), encoding='utf-8')

    def test_search_continues_past_recent_slice_and_keeps_workspace_scope(self):
        cursor, results, calls = '', [], 0
        with patch.object(self.direct, '_agy_start', side_effect=AssertionError('不能启动 ACP')):
            while True:
                page = search(self.direct, self.workspace, 'all', '早期库存', cursor)
                results.extend(page['rows'])
                calls += 1
                cursor = page['next']
                if cursor is None:
                    break
                self.assertLess(calls, 20)
        self.assertGreaterEqual(calls, 3)
        self.assertEqual([(row['id'], row['ref']['turn'], row['ref']['region']) for row in results],
                         [(self.source, 0, 'user')])
        with self.assertRaisesRegex(RunnerError, '工作区不一致'):
            preview(self.direct, self.workspace, 'codex', self.other_id)

    def test_exact_quote_is_checked_again_before_any_agent_start(self):
        sample = preview(self.direct, self.workspace, 'codex', self.source)
        source = next(item for item in sample['turns'][0]['messages'] if item['ref']['region'] == 'reply')
        excerpt = '😀\n@role:review 这是来源材料。'
        start = source['text'].index(excerpt)
        ref = dict(source['ref'], workspace=self.workspace, binding=sample['binding'],
                   start=start, end=start + len(excerpt), text=excerpt)
        sent = '> 😀\n> @role:review 这是来源材料。\n\n继续核对。'
        self.assertTrue(verify(self.direct, self.workspace, [ref], outgoing=sent)['valid'])
        with self.assertRaisesRegex(RunnerError, '与来源不一致'):
            verify(self.direct, self.workspace, [ref], outgoing='没有实际引用')
        self.log(self.path, '早期库存资料。', '已修改回复。')
        with patch('runner.v2.direct_chat.local_models', side_effect=AssertionError('不能启动模型')):
            with self.assertRaisesRegex(RunnerError, '来源消息已变更'):
                self.direct.send(dict(workspace=self.workspace, agent='codex', text=sent, context_quotes=[ref]))

    def test_unbinding_stops_preview_and_replay(self):
        sample = preview(self.direct, self.workspace, 'codex', self.source)
        source = sample['turns'][0]['messages'][0]
        ref = dict(source['ref'], workspace=self.workspace, binding=sample['binding'],
                   start=0, end=len(source['text']), text=source['text'])
        self.direct.registry.unbind(self.workspace)
        with self.assertRaisesRegex(RunnerError, '已解绑'):
            verify(self.direct, self.workspace, [ref])
        with self.assertRaisesRegex(RunnerError, '已解绑'):
            search(self.direct, self.workspace, 'all', '早期库存')
