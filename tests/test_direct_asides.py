import os
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Condition, RLock
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from runner.util import RunnerError
from runner.v2.direct_asides import ASIDE_CHANGED
from runner.v2.direct_chat import DirectChat


class DirectAsidesTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        home, workspace, self.cwd = (root / name for name in ('home', 'workspace', 'project'))
        for directory in (home, workspace, self.cwd):
            directory.mkdir()
        self.enterContext(patch.dict(os.environ, HOME=str(home), TMPDIR=str(root), CODEX_HOME=str(home / '.codex')))
        self.store = SimpleNamespace(workspace=workspace, data_dir=root / 'data', lock=RLock(), changes=Condition())
        self.chat = DirectChat(self.store, codex='/fixture/codex', home=home)
        self.home = home
        self.workspace = self.chat.registry.bind(str(self.cwd))['id']
        self.parent, self.side, self.neighbor, self.scope, self.parent_scope = (str(uuid4()) for _ in range(5))
        catalog = {agent: dict(default_model='follow_client', default_effort=None, fast_mode=False,
                               available=True, models=[]) for agent in ('codex', 'antigravity')}
        self.enterContext(patch('runner.v2.direct_chat.local_models', return_value=catalog))
        self.enterContext(patch('runner.v2.direct_chat.Thread'))

    def body(self, **changes):
        values = dict(agent='codex', workspace=self.workspace, aside_parent=self.parent,
                      aside_parent_scope=self.parent_scope, permission_mode='read_only',
                      text='在旁边核对结论', queued_request_id=str(uuid4()))
        return dict(values, **changes)

    def native_row(self, *_args, **_kwargs):
        return dict(workspace=self.workspace, cwd=str(self.cwd))

    def new_side(self, body):
        with patch.object(self.chat, '_get', side_effect=self.native_row):
            run = self.chat.send(body, self.scope)['run_id']
        self.chat._bind(self.chat.jobs[run], self.side)
        return run

    def test_active_parent_without_index_and_initial_replay(self):
        body = self.body()
        self.chat.jobs['parent'] = dict(agent='codex', thread_id=self.parent, window_scope=self.parent_scope,
                                        cwd=self.cwd, workspace=self.workspace, workspace_root=self.cwd,
                                        library_binding=self.chat._aside_workspace_binding(self.workspace))
        with patch.object(self.chat, '_get', side_effect=AssertionError('主轮还未写原生索引')):
            run = self.chat.send(body, self.scope)['run_id']
            self.chat._bind(self.chat.jobs[run], self.side)
            replay = self.chat.send(body, self.scope)
            self.assertEqual(run, replay['run_id'])
            self.assertEqual(self.side, replay['replay'][0]['id'])
            self.assertIsNone(self.chat.jobs['parent'].get('done'))
        with self.assertRaisesRegex(RunnerError, '临时对话关联已失效'):
            self.chat.send(dict(body, queued_request_id=str(uuid4())), self.scope)

    def test_neighbor_foreign_scope_and_wrong_parent_cannot_be_reused(self):
        run = self.new_side(self.body())
        del self.chat.jobs[run]
        with patch.object(self.chat, '_get', side_effect=self.native_row) as get:
            for body, scope in ((self.body(thread_id=self.neighbor), self.scope),
                                (self.body(thread_id=self.side), str(uuid4())),
                                (self.body(thread_id=self.side, aside_parent=self.neighbor), self.scope)):
                with self.assertRaisesRegex(RunnerError, '临时对话关联已失效'):
                    self.chat.send(body, scope)
            get.assert_not_called()

    def test_same_binding_and_panel_resume_after_service_restart(self):
        run = self.new_side(self.body())
        del self.chat.jobs[run]
        reopened = DirectChat(self.store, codex='/fixture/codex', home=self.home)
        body = self.body(thread_id=self.side)
        with patch.object(reopened, '_get', side_effect=self.native_row):
            resumed = reopened.send(body, self.scope)['run_id']
            self.assertEqual(self.side, reopened.jobs[resumed]['thread_id'])
            self.assertEqual(self.scope, reopened.jobs[resumed]['aside']['scope'])
        with patch.object(reopened, '_aside_workspace_binding', return_value='33:102'):
            with self.assertRaisesRegex(RunnerError, ASIDE_CHANGED):
                reopened.send(body, self.scope)

    def test_new_panel_cannot_bind_same_native_child_as_another_panel(self):
        run = self.new_side(self.body())
        del self.chat.jobs[run]
        with patch.object(self.chat, '_get', side_effect=self.native_row):
            another = self.chat.send(self.body(), str(uuid4()))['run_id']
        with self.assertRaisesRegex(RunnerError, ASIDE_CHANGED):
            self.chat._bind(self.chat.jobs[another], self.side)

    def test_antigravity_aside_new_resume_cancel_and_workspace_reader(self):
        self.chat.agy = '/fixture/agy'
        fixture = self.home / 'agy.py'
        log = self.home / 'acp.jsonl'
        fixture.write_text(f'SID = {self.side!r}\nLOG = {str(log)!r}\n' + '''
import json, sys
for line in sys.stdin:
    request = json.loads(line)
    with open(LOG, 'a') as stream:
        stream.write(line)
    method, params = request['method'], request['params']
    if method == 'session/cancel':
        continue
    result = {}
    if method == 'session/new':
        result['sessionId'] = SID
    if method == 'session/prompt':
        print(json.dumps(dict(method='session/update', params=dict(sessionId=SID, update=dict(
            sessionUpdate='agent_message_chunk', content=dict(type='text', text='Aside only'))))), flush=True)
        result['stopReason'] = 'end_turn'
    print(json.dumps(dict(id=request['id'], result=result)), flush=True)
''')
        spawn = self.chat._spawn
        commands = []

        def mock_spawn(job, command):
            commands.append(command)
            return spawn(job, [sys.executable, '-B', str(fixture)])

        def submit(**fields):
            run = self.chat.send(self.body(agent='antigravity', **fields), self.scope)['run_id']
            self.chat._run(self.chat.jobs[run])
            return [event for event in self.chat.events_since(0) if event['run_id'] == run]

        emit = self.chat._emit

        def cancel_on_reply(job, kind, **payload):
            emit(job, kind, **payload)
            if kind == 'delta':
                with self.assertRaises(RunnerError):
                    self.chat.stop(job['id'], self.parent_scope)
                self.assertTrue(self.chat.stop(job['id'], self.scope)['stopping'])

        with (patch.object(self.chat, '_get', side_effect=self.native_row) as get,
              patch.object(self.chat, '_spawn', side_effect=mock_spawn),
              patch('runner.v2.direct_asides.native_keychain', return_value=None)):
            first = submit()
            resumed = submit(thread_id=self.side)
            with patch.object(self.chat, '_emit', side_effect=cancel_on_reply):
                cancelled = submit(thread_id=self.side)
            self.assertTrue(all(call.args[1] == self.parent for call in get.call_args_list))
        for events in (first, resumed):
            self.assertIsNone(events[-1]['error'])
            self.assertEqual(events[-1]['thread_id'], self.side)
            self.assertIn('Aside only', [event.get('text') for event in events])
        self.assertTrue(cancelled[-1]['cancelled'])
        self.assertIsNone(cancelled[-1]['error'])
        messages = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([m['method'] for m in messages].count('session/new'), 1)
        self.assertEqual([m['method'] for m in messages].count('session/resume'), 2)
        self.assertEqual(messages[-1], dict(jsonrpc='2.0', method='session/cancel', params=dict(sessionId=self.side)))
        for record in (m['params'] for m in messages if m['method'] in ('session/new', 'session/resume')):
            self.assertNotEqual(record['cwd'], str(self.cwd))
            reader, = record['mcpServers']
            self.assertEqual(reader['name'], 'ctreadonly')
            self.assertIn(str(self.cwd), reader['args'])
            self.assertEqual(record['additionalDirectories'], [])
        self.assertTrue(all(command[3:6] == ['/fixture/agy', 'acp', '--sandbox'] and
                            '(deny file-write*' in command[2] for command in commands))
        self.assertEqual(self.chat.recent_agy, {})

    def test_antigravity_aside_rejects_foreign_window_and_structured_material(self):
        with patch.object(self.chat, '_get', side_effect=self.native_row):
            run = self.chat.send(self.body(agent='antigravity'), self.scope)['run_id']
            self.chat._bind(self.chat.jobs.pop(run), self.side)
            for changes in (dict(aside_parent_scope=str(uuid4())), dict(attachments=['fake']),
                            dict(context_paths=[{'path': '/outside'}]), dict(context_quotes=[]),
                            dict(permission_mode='full_access')):
                with self.subTest(changes=changes), self.assertRaises(RunnerError):
                    self.chat.send(self.body(**dict(agent='antigravity', thread_id=self.side, **changes)), self.scope)
        moved = self.cwd / 'other-project-directory'
        moved.mkdir()
        with (patch.object(self.chat, '_get', return_value=dict(workspace=self.workspace, cwd=str(moved))),
              self.assertRaisesRegex(RunnerError, ASIDE_CHANGED)):
            self.chat.send(self.body(agent='antigravity', thread_id=self.side), self.scope)
