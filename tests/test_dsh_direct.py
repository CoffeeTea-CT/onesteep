"""DSH 原生会话、目录授权、任务回跳和直接对话停止。"""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from runner.sync import device_identity
from runner.util import RunnerError
from runner.v2.adapters import TurnResult
from runner.v2.direct_chat import DirectChat, dsh_turns
from runner.v2.dsh_sessions import dsh_history
from runner.v2.session_open import node_session_jump, open_session_or_record, transcript_preview
from runner.v2.store_v2 import V2Store
from runner.v2.workspace_registry import WorkspaceRegistry


MODEL = 'test-provider/deepseek-v4-pro'


class DshDirectTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.home = Path(temporary).resolve()
        self.dsh_home = self.home / '.dsh'
        self.root = self.home / 'workspace'
        self.pm = self.root / 'Primary-Project'
        self.other = self.root / 'Secondary-Project'
        for path in (self.pm, self.other):
            path.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.home), 'DSH_HOME': str(self.dsh_home),
                                                'CODEX_HOME': str(self.home / '.codex')}))
        data = self.home / 'data'
        self.store = V2Store(data, device_identity(data, 'DSH direct fixture'), self.root)
        self.addCleanup(self.store.db.close)
        registry = WorkspaceRegistry(self.store.workspace, self.store.data_dir)
        self.project_id = registry.bind(str(self.pm))['id']
        self.store.migrate_legacy_tasks()
        self.direct = DirectChat(self.store, home=self.home)
        self.addCleanup(self.direct.close)
        registry.bind(str(self.other))
        self.sid = f'session-{uuid4()}'

    def test_new_conversation_joins_native_workspace_after_desktop_exits(self):
        registry = self.direct.dsh_workspace.registry
        registry.parent.mkdir(parents=True)
        previous = str(uuid4())
        workspace = dict(path=str(self.pm), title='PM', sessionIds=[previous], createdAt='old', updatedAt='old')
        registry.write_text(json.dumps({
            'unit': dict(name='workspace', version=2),
            'global': dict(initialized=True, workspaceIds=['pm']),
            'tables': dict(workspaces={'pm': workspace}),
        }))
        original = registry.read_bytes()
        sid = str(uuid4())

        def run(turn, observe):
            self.assertEqual(turn.cwd, self.pm)
            self.session(sid, self.pm)
            observe(session_id=sid)
            return TurnResult(text='完成', session_id=sid)

        self.direct.dsh = Mock()
        self.direct.dsh.run.side_effect = run
        with patch('runner.v2.dsh_workspace._desktop_stopped', return_value=False) as stopped:
            self.events(self.send())
            queue = self.direct.dsh_workspace
            self.assertEqual(json.loads(queue.pending.read_bytes()), {sid: str(self.pm)})
            self.assertTrue(queue.flush())
            self.assertEqual(registry.read_bytes(), original)
            stopped.return_value = True
            self.assertFalse(queue.flush())
            workspace = json.loads(registry.read_bytes())['tables']['workspaces']['pm']
            self.assertEqual(workspace['sessionIds'], [sid, previous])
            self.assertNotEqual(workspace['updatedAt'], 'old')
            backup, = registry.parent.glob('workspace.json.bak.*')
            self.assertEqual(backup.read_bytes(), original)
            updated = registry.read_bytes()
            queue.enqueue(sid, self.pm)
            self.assertFalse(queue.flush())
            self.assertEqual(registry.read_bytes(), updated)
            self.assertEqual(list(registry.parent.glob('workspace.json.bak.*')), [backup])

    def test_active_native_steer_uses_prefixed_session_and_survives_queue_retry(self):
        self.scope = str(uuid4())
        ready, finish = Event(), Event()
        calls = []

        def run(turn, observe):
            self.assertTrue(turn.allow_native_steer)
            observe(session_id=self.sid, turn_id='native-turn', native_steer=steer)
            ready.set()
            finish.wait(5)
            observe(session_id=self.sid, native_steer=None)
            return TurnResult(text='完成', session_id=self.sid)

        def steer(text, request_id, report_status):
            calls.append(text)
            return {'state':'accepted'}

        self.direct.dsh = Mock()
        self.direct.dsh.run.side_effect = run
        rid = self.send()
        try:
            self.assertTrue(ready.wait(3))
            body = dict(run_id=rid, thread_id=self.sid, request_id=str(uuid4()), text='等下吧')
            with self.assertRaises(RunnerError):
                self.direct.steer(body, str(uuid4()))
            receipt = self.direct.steer(body, self.scope)
            self.assertTrue(receipt['accepted'])
            self.assertEqual(self.direct.steer(body, self.scope), receipt)
            self.assertEqual(calls, ['等下吧'])
        finally:
            finish.set()
        events = self.events(rid)
        self.assertEqual([e['enabled'] for e in events if e['kind'] == 'steer_ready'], [True, False])
        self.assertFalse(events[-1]['cancelled'])

    def test_history_keeps_native_inserts_within_their_turn(self):
        def message(text):
            return dict(type='user/message', surfaceOp='append',
                        data=dict(role='user', source={'kind':'user'}, content=[dict(type='text', text=text)]))

        records = [dict(type='session', id=self.sid, cwd=str(self.pm)),
                   dict(type='turn/start', data={'turn':1}), message('原问题'), message('等下吧'),
                   dict(type='turn/end', data={'turn':1}),
                   dict(type='turn/start', data={'turn':2}), message('下一轮'), dict(type='turn/end')]
        path = self.session(self.sid, self.pm)
        path.write_text(''.join(json.dumps(dict(row, seq=index)) + '\n' for index, row in enumerate(records)))
        turns = dsh_turns(dsh_history(self.sid, self.home))
        self.assertEqual([(t['text'], t.get('supplements')) for t in turns],
                         [('原问题', ['等下吧']), ('下一轮', None)])

    def session(self, sid, cwd, *, compressed=False):
        events = [
            dict(type='session', id=sid, cwd=str(cwd)),
            dict(type='session/title', data={'title': '原生任务梳理'}),
            dict(type='user/message', time='2026-11-30T10:00:00Z',
                 data={'message': {'content': [{'type': 'text', 'text': '梳理已确认问题'}]}}),
            dict(type='model/selection', data=dict(provider='test-provider', model='deepseek-v4-pro', reasoningEffort='high')),
            dict(type='assistant/message', time='2026-11-30T10:00:01Z',
                 data={'message': {'content': [{'type': 'text', 'text': '保留原生会话内容'}]}}),
        ]
        path = self.dsh_home / 'sessions' / 'fixture' / sid / 'session.v4.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = '\n'.join(map(json.dumps, events)).encode() + b'\n'
        if compressed:
            from zstandard import ZstdCompressor
            path = path.with_suffix('.jsonl.zstd')
            payload = ZstdCompressor().compress(payload)
        path.write_bytes(payload)
        return path

    def send(self, **fields):
        models = {'dsh': {'default_model': MODEL, 'default_effort': 'high', 'fast_mode': False,
                          'models': [{'id': MODEL, 'efforts': ['high'], 'default_effort': 'high'}]}}
        with patch('runner.v2.direct_chat.local_models', return_value=models):
            return self.direct.send(dict(agent='dsh', workspace=self.project_id, text='继续检查', **fields),
                                    scope=getattr(self, 'scope', None))['run_id']

    def events(self, run_id):
        deadline = monotonic() + 3
        while monotonic() < deadline:
            events = [item for item in self.direct.events_since(0) if item['run_id'] == run_id]
            if events and events[-1]['kind'] == 'done':
                return events
            sleep(.01)
        self.fail('DSH 运行未结束')

    def test_writes_in_live_steps_and_reopened_history(self):
        self.direct.dsh = Mock()
        cases = [('write', 'write_file', 'created.md', True), ('replace', 'replace', 'changed.md', True),
                 ('read', 'read', 'unchanged.md', True), ('failed', 'edit', 'failed.md', False)]

        def run(_turn, observe):
            observe(session_id=self.sid)
            for key, name, path, success in cases:
                observe(tool_event=dict(type='tool_call', callId=key, tool=name, status='pending', input={'file_path': path}))
                observe(tool_event=dict(type='tool_result', callId=key, status='completed' if success else 'failed'))
            observe(tool_event=dict(type='tool_result', callId='acp', status='completed', kind='edit',
                                    locations=[{'path': 'location.md'}],
                                    content=[{'type': 'diff', 'path': 'diff.md'}]))
            return TurnResult(text='完成', session_id=self.sid)

        self.direct.dsh.run.side_effect = run
        events = self.events(self.send())
        steps = [event for event in events if event['kind'] == 'step']
        self.assertTrue(all(not event['step']['writes'] for event in steps if event['running']))
        self.assertEqual([Path(path).name for event in steps for path in event['step']['writes']],
                         ['created.md', 'changed.md', 'diff.md', 'location.md'])
        path = self.session(self.sid, self.pm)
        with path.open('a') as stream:
            for key, name, filename, success in cases:
                call = dict(callId=key, name=name, arguments=json.dumps({'file_path': filename}))
                result = dict(source=dict(kind='tool', callId=key),
                              content=[{'type': 'tool-result', 'toolCallId': key, 'content': [], 'isError': not success}])
                for event in [dict(type='tool/call', data=call), dict(type='tool/result', data=dict(message=result))]:
                    stream.write(json.dumps(event) + '\n')
        detail = self.direct.detail('dsh', self.sid)
        self.assertEqual([path for step in detail['turns'][0]['steps'] for path in step.get('writes', [])],
                         [str(self.pm / 'created.md'), str(self.pm / 'changed.md')])

    def test_new_resume_and_directory_grant(self):
        outside = self.home / '外部样例目录'
        outside.mkdir()
        context = [{'path': str(outside), 'kind': 'dir'}]
        self.scope = str(uuid4())
        with self.assertRaisesRegex(RunnerError, 'Finder'):
            self.send(context_paths=context)
        self.direct.files.authorize(self.scope, [str(outside)])
        native = Mock()
        self.direct.dsh = native

        def run(turn, observe):
            self.assertEqual(turn.task_id, '')
            self.assertEqual(turn.cwd, self.pm)
            self.assertEqual(turn.registry_root, self.root)
            self.assertEqual(turn.add_dirs, (str(outside),))
            self.assertIn(str(outside), turn.prompt)
            self.assertEqual(turn.model, MODEL)
            self.assertEqual(turn.effort, 'high')
            self.session(self.sid, turn.cwd)
            observe(session_id=self.sid, thinking='检查输入', partial_output='部分回复')
            return TurnResult(text='本轮完成', session_id=self.sid, model_confirmed=MODEL,
                              effort_confirmed='high', usage={'total_tokens': 23})

        native.run.side_effect = run
        events = self.events(self.send(context_paths=context))
        self.assertEqual(events[0]['id'], self.sid)
        self.assertFalse(native.run.call_args.args[0].resume)
        self.assertEqual(events[-2]['text'], '本轮完成')
        self.assertEqual(events[-1]['usage'], {'total_tokens': 23})
        self.assertIsNone(events[-1]['error'])
        threads = self.direct.threads(self.project_id, 1)
        self.assertEqual([(row['agent'], row['id']) for row in threads], [('dsh', self.sid)])
        detail = self.direct.detail('dsh', self.sid)
        self.assertEqual(detail['turns'][0]['reply'], '保留原生会话内容')
        self.assertIn(f'--session-id {self.sid}', detail['resume_command'])
        events = self.events(self.send(thread_id=self.sid, context_paths=context))
        self.assertEqual(native.run.call_args.args[0].session_id, self.sid)
        self.assertTrue(native.run.call_args.args[0].resume)
        self.assertIsNone(events[-1]['error'])

    def test_stop_targets_one_native_turn(self):
        ready, stopped = Event(), Event()
        native = Mock()
        self.direct.dsh = native

        def run(turn, observe):
            observe(session_id=self.sid, partial_output='已读取前半段')
            ready.set()
            stopped.wait(3)
            return TurnResult(session_id=self.sid)

        native.run.side_effect = run
        native.stop_node.side_effect = lambda _run: stopped.set()
        run_id = self.send()
        self.assertTrue(ready.wait(3))
        self.assertEqual(self.direct.stop(run_id), {'stopping': True})
        native.stop_node.assert_called_once_with(run_id)
        finished = self.events(run_id)[-1]
        self.assertTrue(finished['cancelled'])
        self.assertIsNone(finished['error'])
        self.assertEqual(self.direct.stop(run_id), {'stopping': False})

    def test_managed_sessions_are_filtered_before_limit_and_open_from_task(self):
        ordinary = f'session-{uuid4()}'
        self.session(ordinary, self.pm)
        self.session(f'session-{uuid4()}', self.other)
        original = self.session(self.sid, self.pm, compressed=True)
        task = self.store.open_or_get_task(title='原生会话', workspace=self.project_id, owner='dsh')
        node = self.store.start_node(task['id'], key='answer', title='直接回答', role='owner', actor='dsh',
                                     tool='dsh', session_id=self.sid, cwd=str(self.pm))
        self.assertFalse(node_session_jump(self.store, node['id'])['can_open_origin'])
        with self.assertRaisesRegex(RunnerError, '后台工作流'):
            self.direct.detail('dsh', self.sid, origin=True)
        self.store.finish_node(node['id'], status='succeeded')
        self.assertTrue(node_session_jump(self.store, node['id'])['can_open_origin'])
        self.assertEqual(self.direct.threads(self.project_id, 1)[0]['id'], ordinary)
        self.assertEqual(self.direct.detail('dsh', self.sid, origin=True)['turns'][0]['model'], MODEL)
        self.assertIn('user/message', transcript_preview(self.store, node['id'])['text'])
        with (patch('runner.v2.session_open._open') as opened,
              patch('runner.v2.dsh_runtime.dsh_executable', return_value='/fixture path/dsh')):
            self.assertTrue(open_session_or_record(self.store, node['id'], 'origin')['opened'])
            script = Path(opened.call_args.args[-1])
            self.assertIn(f"exec '/fixture path/dsh' headless --session-id {self.sid} -- -", script.read_text())
            self.assertTrue(open_session_or_record(self.store, node['id'], 'finder')['opened'])
            opened.assert_called_with('-R', str(original))
