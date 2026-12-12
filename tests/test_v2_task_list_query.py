"""任务列表投影和其相关查询索引。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from runner.store import Store
from runner.sync import device_identity
from runner.v2.store_v2 import V2Store, IDLE_OWNER_WORK


def previous_list_query(store, limit=None, *, include_legacy=True):
    """保留宽投影版本，作为任务列表返回值的兼容性基准。"""
    sql = f'''SELECT t.*, {IDLE_OWNER_WORK} AS _idle_owner_work,
        (SELECT summary FROM v2_material_bundles b WHERE b.task_id=t.id AND b.version=t.latest_bundle_version)
            AS material_summary,
        (SELECT title FROM v2_nodes n WHERE n.task_id=t.id AND t.legacy_readonly=0 AND n.status='running' ORDER BY seq DESC LIMIT 1)
            AS current_node,
        EXISTS(SELECT 1 FROM v2_questions q WHERE q.task_id=t.id AND t.legacy_readonly=0 AND q.status='pending'
            AND q.feishu_message_id IS NOT NULL) AS question_sent,
        (SELECT status FROM v2_outbox o WHERE o.task_id=t.id AND o.kind='result'
            ORDER BY created_at DESC LIMIT 1) AS result_outbox_status
        FROM v2_tasks t'''
    if not include_legacy:
        sql += ' WHERE t.legacy_readonly=0'
    sql += ' ORDER BY last_activity_at DESC,id'
    args = ()
    if limit is not None:
        sql += ' LIMIT ?'
        args = (limit,)
    with store.lock:
        return [store._summary({key: value for key, value in task.items()
                                if key not in {'legacy_body_json', 'result_text', 'config_snapshot_json'}})
                for task in store._rows(sql, args)]


class TaskListQueryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.data = self.root / 'data'
        device = device_identity(self.data, 'task-list-test')
        self.store = Store(self.data, device, self.root)
        self.addCleanup(self.store.db.close)
        self.v2 = V2Store(self.store)
        self.v2.migrate_legacy_tasks()

    def seed(self, count=12):
        large = '摘要与正文负载。' * 200
        tasks = []
        for number in range(count):
            task_id = f'task-{number:02d}'
            activity = f'2026-12-02T12:00:00.{number:06d}+00:00'
            tasks.append((task_id, f'任务 {number}', 'message', 'core', 'workflow', 'manual',
                          'codex', 'default', 'completed' if number % 2 else 'running', '处理进度',
                          1 if number % 3 == 0 else 0, '请确认' if number % 3 == 0 else None,
                          0, None, 1, '{}', '{"snapshot":true}', None, f'结果摘要 {number}',
                          large, None, None, None, None, f'conversation-{number}',
                          1 if number % 4 == 0 else 0, large if number % 4 == 0 else None,
                          activity, activity, activity, 1))
        self.store.db.executemany('''INSERT INTO v2_tasks (
            id,title,title_source,workspace,workflow_id,entry_type,owner,owner_source,status,status_detail,
            needs_user,needs_user_summary,dual_plan,dual_plan_source,latest_bundle_version,routing_json,
            config_snapshot_json,decision_record_json,result_summary,result_text,delivery_receipt_json,
            origin_chat_id,origin_message_id,origin_account,origin_conversation_id,legacy_readonly,
            legacy_body_json,created_at,updated_at,last_activity_at,version
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''', tasks)

        nodes, bundles, questions, outbox = [], [], [], []
        for number in range(count):
            task_id = f'task-{number:02d}'
            created = f'2026-12-02T12:00:{number % 60:02d}.000000+00:00'
            bundles.append((f'bundle-{number}', task_id, 1, 'a' * 64, 'ready',
                            f'material {number}', '[]', created))
            if number % 2 == 0:
                nodes.append((f'node-{number}', task_id, 'work', 1, f'步骤 {number}', 'owner', 'codex',
                              'codex', 'running', 'fact', created))
            if number % 3 == 0:
                questions.append((f'question-{number}', task_id, '能否继续', 'agent_request', 'pending',
                                  created,
                                  f'message-{number}' if number % 2 == 0 else None))
            outbox.extend((
                (f'outbox-old-{number}', task_id, 'result', 'account', 'chat', 'old result', 'failed',
                 created),
                (f'outbox-new-{number}', task_id, 'result', 'account', 'chat', 'new result', 'delivered',
                 created.replace('.000000', '.000001')),
            ))
        self.store.db.executemany('''INSERT INTO v2_material_bundles
            (id,task_id,version,sha256,readiness,summary,items_json,created_at)
            VALUES (?,?,?,?,?,?,?,?)''', bundles)
        self.store.db.executemany('''INSERT INTO v2_nodes
            (id,task_id,node_key,seq,title,role,actor,tool,status,status_truth,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)''', nodes)
        self.store.db.executemany('''INSERT INTO v2_questions
            (id,task_id,prompt_text,kind,status,created_at,feishu_message_id)
            VALUES (?,?,?,?,?,?,?)''', questions)
        self.store.db.executemany('''INSERT INTO v2_outbox
            (idempotency_key,task_id,kind,account,chat_id,text_body,status,created_at)
            VALUES (?,?,?,?,?,?,?,?)''', outbox)
        self.store.db.commit()

    def test_projection_matches_previous_results_and_existing_install_gets_index(self):
        self.seed()
        with self.store.lock:
            self.store.db.execute('DROP INDEX IF EXISTS v2_outbox_task_result')

        for kwargs in ({}, {'include_legacy': False}, {'limit': 5}, {'limit': 8, 'include_legacy': False}):
            self.assertEqual(self.v2.list_tasks(**kwargs), previous_list_query(self.v2, **kwargs))

        # Simulate an existing database that has not installed the new index yet.
        self.v2.migrate_legacy_tasks()
        with self.store.lock:
            index = self.store.db.execute("SELECT sql FROM sqlite_master WHERE name='v2_outbox_task_result'").fetchone()
            plan = self.store.db.execute('''EXPLAIN QUERY PLAN
                SELECT status FROM v2_outbox WHERE task_id=? AND kind='result'
                ORDER BY created_at DESC LIMIT 1''', ('task-00',)).fetchall()
        self.assertIsNotNone(index)
        self.assertTrue(any('v2_outbox_task_result' in row[-1] for row in plan), plan)
        self.assertEqual(self.v2.list_tasks(), previous_list_query(self.v2))

        first = self.v2.list_tasks(1)
        first[0]['title'] = '局部修改'
        self.assertNotEqual(self.v2.list_tasks(1)[0]['title'], '局部修改')
        self.assertEqual(json.loads(self.v2.list_tasks(1)[0]['routing_json']), {})


if __name__ == '__main__':
    unittest.main()
