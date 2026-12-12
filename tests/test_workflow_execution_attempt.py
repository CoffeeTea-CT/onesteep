"""迟到的节点回执不会被重领后的同一节点采纳。"""
from contextlib import redirect_stderr, redirect_stdout
import errno
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from runner import RunnerError
from runner.sync import device_identity
from runner.v2.adapters import TurnResult
from runner.v2.api import _new_task
from runner.v2.ct_cli import main as ct
from runner.v2.store_v2 import V2Store
from runner.v2.workflow_engine import WorkflowEngine
from runner.v2.workspace_registry import WorkspaceRegistry


class WorkflowExecutionAttemptTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch('pathlib.Path.home', return_value=directory))
        self.data = directory / 'state'
        self.root = directory / 'workspace'
        self.root.mkdir()
        self.store = V2Store(self.data, device_identity(self.data, 'attempt-test'), self.root)
        self.addCleanup(self.store.db.close)
        self.store.migrate_legacy_tasks()
        registry = WorkspaceRegistry(self.root, self.data)
        workspace = registry.bind(str(self.root))
        app = SimpleNamespace(v2=self.store, direct=SimpleNamespace(registry=registry), settings_lock=Lock())
        with patch('runner.v2.local_workflow.discover_agents', return_value=[
                dict(id='codex', available=True, background=True)]):
            self.task_id = _new_task(app, dict(goal='核对清单', request_id='attempt-test',
                                               workspace=workspace['id']))['id']
        self.engine = WorkflowEngine(self.store, {'codex': SimpleNamespace(run=self.fake_run)})

    def fake_run(self, turn, observe):
        self.old_observe = observe
        observe(session_id='original-session')
        return TurnResult(text='第一次结果', session_id='original-session')

    def reclaim(self):
        self.store.update_node(self.first['id'], pid=99999999)
        self.assertEqual(self.store.recover_on_boot(managed_only=True), {'interrupted': 1})
        self.ctx, self.completed, [(self.current, resume)] = self.engine._next(self.task_id)
        self.assertTrue(resume)
        self.assertEqual(self.current['id'], self.first['id'])
        self.assertEqual(self.current['session_id'], 'original-session')

    def start(self):
        ctx, _, [(self.first, resume)] = self.engine._next(self.task_id)
        self.old_result = self.engine._execute(self.engine._turn(ctx, self.first, '核对清单', resume))
        self.reclaim()

    def run_ct(self, attempt, *args):
        output = StringIO()
        error = StringIO()
        env = dict(STEEP_TASK_ID=self.task_id, STEEP_NODE_ID=self.first['id'],
                   STEEP_TASK_OWNER='codex', STEEP_EXECUTION_ATTEMPT=str(attempt))
        with patch.dict(os.environ, env), redirect_stdout(output), redirect_stderr(error), patch(
                'runner.v2.client.CTClient._http', side_effect=OSError(errno.ECONNREFUSED, 'fixture')):
            code = ct(['--data-dir', str(self.data), '--workspace-root', str(self.root), *args])
        return (code, json.loads(output.getvalue())) if not code else (code, error.getvalue())

    def test_old_progress_and_result_do_not_overwrite_reclaimed_node(self):
        self.start()
        self.old_observe(session_id='late-session', partial_output='迟到进度')
        after_progress = self.store._node(self.current['id'])
        self.assertEqual((after_progress['session_id'], after_progress['output_text']),
                         ('original-session', None))
        self.engine._adaptive_finish(self.ctx, self.first, self.old_result, self.completed)
        live = self.store._node(self.current['id'])
        self.assertEqual((live['status'], live['session_id'], live['output_text']),
                         ('running', 'original-session', None))
        self.assertIsNone(self.store._task(self.task_id)['result_text'])
        self.engine._adaptive_finish(self.ctx, self.current, TurnResult(text='第二次结果'), self.completed)
        self.assertEqual(self.store._task(self.task_id)['result_text'], '第二次结果')

    def test_stale_ct_process_cannot_lease_or_finish_action_or_submit_question(self):
        self.start()
        lease = ('action', 'lease', '--type', '创建工单', '--payload-json', '{"order":"fixture"}')
        old = self.first['execution_attempt']
        current = self.current['execution_attempt']
        self.assertEqual(current, old + 1)
        for args in [lease, ('ask', '--question', '旧问题'), ('task', 'touch', '--text', '旧进度')]:
            code, error = self.run_ct(old, *args)
            self.assertNotEqual(code, 0)
            self.assertIn('节点执行已被替换', error)
        self.assertEqual(self.store._rows('SELECT * FROM v2_actions'), [])
        self.assertEqual(self.store._rows('SELECT * FROM v2_questions'), [])
        code, action = self.run_ct(current, *lease)
        self.assertEqual(code, 0)
        self.assertTrue(action['acquired'])
        finish = ('action', 'finish', '--key', action['idempotency_key'], '--status', 'succeeded')
        code, error = self.run_ct(old, *finish)
        self.assertNotEqual(code, 0)
        self.assertIn('节点执行已被替换', error)
        code, done = self.run_ct(current, *finish)
        self.assertEqual(code, 0)
        self.assertEqual(done['status'], 'succeeded')

    def test_unsettled_external_action_requires_review_before_another_attempt(self):
        def interrupted(turn, observe):
            self.store.lease_action(turn.task_id, turn.node_id, actor=turn.actor,
                                    action_type='提交申请', payload={'test': True})
            return TurnResult(error='连接中断', exit_code=1)

        self.engine.runners['codex'].run = interrupted
        self.engine.run_task(self.task_id)
        task = self.store._task(self.task_id)
        self.assertEqual((task['status'], task['needs_user']), ('waiting_user', 1))
        action = self.store._row('SELECT * FROM v2_actions')
        self.assertEqual(action['status'], 'unknown_needs_check')
        self.assertIsNone(self.engine._next(self.task_id))
        self.assertIsNone(task['result_text'])
        self.store.complete_action(action['idempotency_key'], actor='codex', status='succeeded')
        self.engine.runners['codex'].run = self.fake_run
        self.engine.run_task(self.task_id)
        self.assertEqual(self.store._task(self.task_id)['status'], 'completed')
        self.assertEqual(len(self.store._rows('SELECT * FROM v2_actions')), 1)

    def test_old_worker_error_handler_cannot_fail_reclaimed_node(self):
        def delayed_error(turn):
            self.first = self.store._node(turn.node_id)
            self.store.update_node(turn.node_id, session_id='original-session')
            self.reclaim()
            raise RunnerError('旧 worker 已结束')

        with patch.object(self.engine, '_execute', side_effect=delayed_error):
            self.engine.run_task(self.task_id)
        self.assertEqual(self.store._node(self.current['id'])['status'], 'running')
        self.assertEqual(self.store._task(self.task_id)['status'], 'running')

    def test_migration_keeps_existing_node_and_increments_attempt_on_reclaim(self):
        ctx, _, [(self.first, resume)] = self.engine._next(self.task_id)
        self.engine._execute(self.engine._turn(ctx, self.first, '核对清单', resume))
        with self.store._tx():
            self.store.db.execute('ALTER TABLE v2_nodes DROP COLUMN execution_attempt')
            self.store.db.execute("DELETE FROM meta WHERE key='v2_execution_attempt_migrated_at'")
        self.store.migrate_legacy_tasks()
        self.assertEqual(self.store._node(self.first['id'])['execution_attempt'], 0)
        self.reclaim()
        self.assertEqual(self.current['execution_attempt'], 1)
