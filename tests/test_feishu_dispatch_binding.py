"""A binding change must take effect before the next background claim."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
import unittest
from unittest.mock import Mock

from runner.sync import device_identity
from runner.util import canonical
from runner.v2.store_v2 import V2Store
from runner.v2.workflow_engine import WorkflowEngine


class FeishuDispatchBindingTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        data = root / 'runner'
        self.store = V2Store(data, device_identity(data, 'binding fixture'), root)
        self.addCleanup(self.store.db.close)
        self.store.migrate_legacy_tasks()
        self.channels = Mock(lock=RLock())
        self.engine = WorkflowEngine(self.store, runners={}, channels=self.channels)
        self.engine._context = Mock(return_value=None)
        task = self.store.open_or_get_task(workspace='a', title='已接单', owner='codex', entry_type='feishu',
                                           origin_account='fixture', origin_chat_id='oc_fixture')
        self.task_id = task['id']
        with self.store._tx():
            self.store._bump(self.task_id, status='material_ready', routing_json='{"workspace":"a"}')

    def test_queued_work_never_starts_in_a_previous_workspace(self):
        self.channels.workspace_for_origin.return_value = 'b'
        self.engine._next(self.task_id)
        self.engine._context.assert_not_called()
        self.channels.workspace_for_origin.assert_called_once_with('fixture', 'oc_fixture')
        task = self.store._task(self.task_id)
        self.assertEqual((task['workspace'], task['status']), ('a', 'interrupted'))
        self.engine._next(self.task_id)
        self.assertEqual(self.store._task(self.task_id)['version'], task['version'])
        self.channels.workspace_for_origin.return_value = 'a'
        self.engine._next(self.task_id)
        self.engine._context.assert_called_once()

    def test_old_pending_route_cannot_move_the_task(self):
        self.channels.workspace_for_origin.return_value = 'b'
        with self.store._tx():
            self.store._bump(self.task_id, routing_json=canonical({'workspace': 'a', 'pending_route': {
                'routing': {'workspace': 'b'}, 'snapshot': 'old'}}))
        self.engine._next(self.task_id)
        task = self.store._task(self.task_id)
        self.assertEqual(task['workspace'], 'a')
        self.assertNotIn('pending_route', json.loads(task['routing_json']))
        self.engine._context.assert_not_called()

    def test_already_started_round_can_settle_but_next_round_must_match(self):
        node = self.store.start_node(self.task_id, key='work', actor='codex', tool='codex',
                                     role='orchestrate', title='处理任务')
        self.store.finish_node(node['id'], status='succeeded', summary='已处理', exit_code=0)
        self.channels.workspace_for_origin.return_value = 'b'
        self.engine._next(self.task_id)
        self.engine._context.assert_called_once()
        self.engine._context.reset_mock()
        with self.store._tx():
            self.store._bump(self.task_id, status='dispatched',
                             routing_json=canonical({'workspace':'a','after_node_seq':node['seq']}))
        self.engine._next(self.task_id)
        self.engine._context.assert_not_called()
