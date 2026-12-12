"""任务中心通过原生主会话接续跨 Agent 交接。"""
import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from runner.sync import device_identity
from runner.v2.adapters import TurnResult
from runner.v2.api import api_post
from runner.v2.store_v2 import V2Store
from runner.v2.workflow_engine import WorkflowEngine
from runner.v2.workspace_registry import WorkspaceRegistry
from test_v2_routing_and_workflow import FakeRunner


class OwnerHandoffDeltaTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        home = directory / 'home'
        home.mkdir()
        self.enterContext(patch('pathlib.Path.home', return_value=home))
        self.agents = ('codex', 'claude_code')
        discovered = [dict(id=actor, available=True, background=True) for actor in self.agents]
        self.enterContext(patch('runner.v2.local_workflow.discover_agents', return_value=discovered))
        self.enterContext(patch('runner.v2.workspace_collaboration.discover_agents', return_value=discovered))

        data = directory / 'runtime'
        root = data / 'workspace'
        root.mkdir(parents=True)
        self.store = V2Store(data, device_identity(data, 'handoff-test'), root)
        self.addCleanup(self.store.db.close)
        self.store.migrate_legacy_tasks()
        registry = WorkspaceRegistry(root, data)
        self.project = directory / 'ordinary workspace'
        self.project.mkdir()
        registry.bind(str(self.project))
        self.workspace_id = registry.list()[0]['id']
        self.calls = []
        self.next_output = None
        self.app = SimpleNamespace(v2=self.store, direct=SimpleNamespace(registry=registry),
                                   settings_lock=Lock())
        self._attach_engine()

    def _attach_engine(self):
        lock = Lock()
        runners = {actor: FakeRunner(self.store, self.calls, lock, {'work': self._work})
                   for actor in self.agents}
        self.engine = self.app.workflow_engine = WorkflowEngine(self.store, runners)

    def _reopen_store(self):
        directory, workspace = self.store.data_dir, self.store.workspace
        self.store.db.close()
        self.store = self.app.v2 = V2Store(directory, device_identity(directory, 'handoff-test'), workspace)
        self.addCleanup(self.store.db.close)
        self._attach_engine()

    def _work(self, turn, session):
        return TurnResult(self.next_output, session)

    def _attachment(self, name, content=b'fixture'):
        return api_post(self.app, '/api/v2/attachments', {
            'name': name, 'data': base64.b64encode(content).decode('ascii'),
        })['id']

    def _submit(self, goal, owner='codex', *, attachments=()):
        return api_post(self.app, '/api/v2/tasks', dict(
            goal=goal, workspace=self.workspace_id, owner=owner, request_id=uuid4().hex,
            attachments=list(attachments),
        ))['id']

    def _chat(self, task_id, text, owner=None, *, attachments=(), question=None):
        body = dict(request_id=uuid4().hex, attachments=list(attachments))
        if owner:
            body['owner'] = owner
        action = 'chat'
        if question:
            action = 'answer'
            body.update(answer_text=text, question_id=question['id'], version=question['version'])
        else:
            body['text'] = text
        return api_post(self.app, f'/api/v2/tasks/{task_id}/{action}', body)

    def _run(self, task_id, output, *, status='completed'):
        self.next_output = output
        previous_calls = len(self.calls)
        self.engine.run_task(task_id)
        task = self.store.get_task_detail(task_id)
        self.assertEqual(task['status'], status, task['status_detail'])
        self.assertEqual(len(self.calls), previous_calls + 1)
        key, turn, session_id = self.calls[-1]
        self.assertEqual((key, turn.task_id, turn.cwd), ('work', task_id, self.project))
        return turn, session_id

    def _assert_delta(self, turn, *, once, absent):
        for marker in once:
            with self.subTest(marker=marker):
                self.assertEqual(turn.prompt.count(marker), 1)
        for marker in absent:
            with self.subTest(marker=marker):
                self.assertNotIn(marker, turn.prompt)

    def test_round_trip_reuses_primary_sessions_and_sends_only_unseen_content(self):
        original_attachment = self._attachment('already-seen.txt')
        pixel = base64.b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a9WQAAAAASUVORK5CYII='
        )
        original_image = self._attachment('already-seen.png', pixel)
        task = self._submit('最初委托标记', attachments=[original_attachment, original_image])
        first, codex_session = self._run(task, 'Codex初始答复标记')
        self.assertFalse(first.resume)
        self.assertEqual(first.image_paths, (self.store.material_record(original_image)['local_path'],))

        changed_attachment = self._attachment('claude-added.txt')
        changed_image = self._attachment('claude-added.png', pixel)
        self._chat(task, 'Claude新规则标记', 'claude_code', attachments=[changed_attachment, changed_image])
        claude, claude_session = self._run(task, json.dumps({
            'reply': 'Claude初始答复标记', 'question': '是否确认新规则？',
        }, ensure_ascii=False), status='waiting_user')
        self.assertFalse(claude.resume)
        self.assertIn('最初委托标记', claude.prompt)
        self.assertIn('Codex初始答复标记', claude.prompt)
        question = self.store.get_task_detail(task)['questions'][-1]

        other_task = self._submit('另一任务私有材料标记')
        _, other_session = self._run(other_task, '另一任务答复标记')
        independent = self.store.start_node(
            task, key='plan_peer', title='独立搭档', role='independent_plan', actor='codex',
            tool='codex', session_id=uuid4().hex,
        )
        self.store.finish_node(independent['id'], status='succeeded', output_text='独立草案内部标记')

        self._chat(task, '用户本轮确认标记', 'codex', question=question)
        returned_codex, session = self._run(task, 'Codex复核答复标记')
        self.assertTrue(returned_codex.resume)
        self.assertEqual((returned_codex.session_id, session), (codex_session, codex_session))
        self.assertNotIn(session, (other_session, independent['session_id']))
        self.assertEqual(returned_codex.image_paths, (self.store.material_record(changed_image)['local_path'],))
        self._assert_delta(returned_codex, once=(
            'Claude新规则标记', 'Claude初始答复标记', '是否确认新规则？', 'claude-added.txt',
            'claude-added.png', '用户本轮确认标记',
        ), absent=(
            '最初委托标记', 'Codex初始答复标记', 'already-seen.txt', 'already-seen.png',
            '另一任务私有材料标记', '另一任务答复标记', '独立草案内部标记',
        ))

        self._reopen_store()
        self._chat(task, 'Claude回切本轮标记', 'claude_code')
        returned_claude, session = self._run(task, 'Claude回切答复标记')
        self.assertTrue(returned_claude.resume)
        self.assertEqual((returned_claude.session_id, session), (claude_session, claude_session))
        self.assertFalse(returned_claude.image_paths)
        self._assert_delta(returned_claude, once=(
            '用户本轮确认标记', 'Codex复核答复标记', 'Claude回切本轮标记',
        ), absent=(
            '最初委托标记', 'Codex初始答复标记', 'Claude新规则标记', 'Claude初始答复标记',
            '是否确认新规则？', 'claude-added.txt', 'claude-added.png', '独立草案内部标记',
        ))

        self._chat(task, '同主新轮标记')
        next_claude, session = self._run(task, '最终答复标记')
        self.assertTrue(next_claude.resume)
        self.assertEqual(session, claude_session)
        self._assert_delta(next_claude, once=('同主新轮标记',), absent=(
            '用户本轮确认标记', 'Codex复核答复标记', 'Claude回切本轮标记', 'claude-added.txt',
        ))

    def test_pre_upgrade_session_receives_full_context_before_starting_incremental_handoff(self):
        task = self._submit('旧任务首轮标记')
        _, codex_session = self._run(task, '旧任务首轮答复标记')
        self._chat(task, '旧任务补充标记', 'claude_code')
        self._run(task, '旧任务补充答复标记')
        # 已升级数据库中，两端都没有保存过交接游标的旧任务。
        with self.store._tx():
            if self.store._row("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_owner_cursors'"):
                self.store.db.execute('DELETE FROM v2_owner_cursors')

        self._chat(task, '旧任务回切标记', 'codex')
        returned, session = self._run(task, '旧任务回切答复标记')
        self.assertTrue(returned.resume)
        self.assertEqual((returned.session_id, session), (codex_session, codex_session))
        for marker in ('旧任务首轮标记', '旧任务首轮答复标记', '旧任务补充标记', '旧任务补充答复标记'):
            with self.subTest(marker=marker):
                self.assertIn(marker, returned.prompt)

        self._chat(task, '旧任务下一轮标记')
        next_turn, session = self._run(task, '旧任务交付标记')
        self.assertTrue(next_turn.resume)
        self.assertEqual(session, codex_session)
        self._assert_delta(next_turn, once=('旧任务下一轮标记',), absent=(
            '旧任务首轮标记', '旧任务补充标记', '旧任务回切标记', '旧任务补充答复标记',
        ))
