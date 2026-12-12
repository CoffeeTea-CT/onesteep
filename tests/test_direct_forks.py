import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from runner.util import RunnerError
from runner.v2.direct_chat import codex_turns
from runner.v2.direct_forks import DirectForks, fork_through


class DirectForkTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cwd = Path(temporary.name)
        self.source, self.child, self.first, self.second = (str(uuid4()) for _ in range(4))
        self.root = dict(id='test',device=1,inode=9)
        self.chat = SimpleNamespace(codex='codex',home=self.cwd,
                                    _get=Mock(return_value={'cwd':str(self.cwd),'workspace':'test'}),
                                    registry=Mock())
        self.chat.registry.for_path.return_value = self.root
        self.chat.registry.list.return_value = [dict(self.root, binding='1:9')]
        self.turns = [{'id':self.first,'status':'completed'}, {'id':self.second,'status':'completed'}]
        self.rpc = MagicMock()
        self.native = MagicMock()
        self.native.return_value._server.return_value.__enter__.return_value = self.rpc
        self.rpc.request.side_effect = self.request
        self.boundary = patch('runner.v2.direct_forks.supported',return_value=True)
        self.boundary.start()
        self.addCleanup(self.boundary.stop)
        server = patch('runner.v2.direct_forks.CodexGoals',self.native)
        server.start()
        self.addCleanup(server.stop)

    def request(self, method, params, **options):
        if method == 'thread/fork':
            self.assertEqual(params['lastTurnId'], self.first)
            return {'thread':{'id':self.child,'cwd':str(self.cwd),'forkedFromId':self.source}}
        self.assertEqual(method,'thread/read')
        sid = params['threadId']
        turns = self.turns if sid == self.source else self.turns[:1]
        return {'thread':{'id':sid,'cwd':str(self.cwd),'turns':turns}}

    def test_retry_returns_the_same_branch_and_a_different_turn_is_refused(self):
        forks = DirectForks(self.chat)
        scope = str(uuid4())
        body = dict(agent='codex',thread_id=self.source,turn_id=self.first,origin=False,request_id=str(uuid4()))
        self.assertEqual(forks.create(body,scope)['id'], self.child)
        self.assertEqual(forks.create(body,scope)['id'], self.child)
        self.assertEqual(sum(call.args[0]=='thread/fork' for call in self.rpc.request.call_args_list),1)
        with self.assertRaises(RunnerError):
            forks.create(dict(body,turn_id=self.second),scope)
        self.chat.registry.list.return_value = [dict(self.root, binding='1:10')]
        with self.assertRaisesRegex(RunnerError, '已解绑或被替换'):
            forks.create(body,scope)

    def test_unfinished_or_rebound_parent_never_starts_a_fork(self):
        self.turns[0]['status']='inProgress'
        with self.assertRaises(RunnerError):
            fork_through(self.chat,'codex',self.source,self.first)
        self.turns[0]['status']='completed'
        self.chat.registry.list.side_effect=[[dict(self.root,binding='1:9')], [dict(self.root,binding='1:10')]]
        with self.assertRaises(RunnerError):
            fork_through(self.chat,'codex',self.source,self.first)
        self.assertFalse(any(call.args[0]=='thread/fork' for call in self.rpc.request.call_args_list))

    def test_continuation_reads_same_thread_prefix_without_fork_badge(self):
        root = self.cwd.resolve() / '.codex/sessions/2026/12/10'
        root.mkdir(parents=True)
        old = root / f'rollout-2026-12-10T10-00-00-{self.source}.jsonl'
        latest = root / f'rollout-2026-12-10T10-01-00-{self.source}_{uuid4()}.jsonl'
        workspace = dict(cwd=str(self.cwd), workspace='test', id=self.source)
        header = dict(id=self.source, cwd=str(self.cwd))

        def encode(*records):
            return ''.join(json.dumps(record) + '\n' for record in records).encode()

        start = encode(dict(type='session_meta', ordinal=0, payload=header),
                       dict(type='response_item', ordinal=1,
                            payload=dict(type='message', role='user', content='旧段消息')))
        old.write_bytes(start)
        history = dict(thread_id=self.source, end_ordinal_exclusive=2, end_byte_offset=len(start))
        latest.write_bytes(encode(dict(type='session_meta', ordinal=2, payload=dict(header, history_base=history)),
                                  dict(type='response_item', ordinal=3,
                                       payload=dict(type='message', role='user', content='新段消息'))))
        forks = DirectForks(self.chat)
        relation = {}
        row = dict(workspace, path=latest)
        inherited = forks.inherited(row, relation=relation)
        self.assertEqual([item['text'] for item in codex_turns(latest, inherited=inherited)],
                         ['旧段消息', '新段消息'])
        self.assertEqual(relation, {})
        old.write_bytes(start[:-1])
        with self.assertRaisesRegex(RunnerError, '找不到与边界匹配'):
            forks.inherited(row)

    def test_paginated_history_reads_both_exact_boundaries_and_child_records(self):
        workspace = dict(cwd=str(self.cwd), workspace='test')
        source = self.cwd / 'source.jsonl'
        child = self.cwd / 'child.jsonl'
        grand = self.cwd / 'grand.jsonl'
        def meta(i, sid, nominal=None, base=None, end=None, offset=None):
            link = dict(thread_id=base, end_ordinal_exclusive=end, end_byte_offset=offset)
            payload = dict(id=sid, forked_from_id=nominal, forked_from_ordinal_exclusive=end, history_base=link)
            return dict(ordinal=i, type='session_meta', payload=payload if nominal else dict(id=sid))
        def turn(i, turn_id, text):
            return [dict(ordinal=i, type='event_msg', payload=dict(type='task_started', turn_id=turn_id)),
                    dict(ordinal=i+1, type='response_item', payload=dict(type='message', role='user', content=text)),
                    dict(ordinal=i+2, type='event_msg', payload=dict(type='task_complete', turn_id=turn_id,
                                                                    last_agent_message='回答'))]
        def encode(records):
            return ''.join(json.dumps(item) + '\n' for item in records).encode()
        start = encode([meta(0, self.source), *turn(1, self.first, '保留的父轮')])
        source.write_bytes(start + encode(turn(4, self.second, '不继承的父轮')))
        child_turn_id, grand_id = str(uuid4()), str(uuid4())
        child.write_bytes(encode([meta(4, self.child, self.source, self.source, 4, len(start)),
                                  *turn(5, child_turn_id, '独立子轮')]))
        grand.write_bytes(encode([meta(4, grand_id, self.child, self.source, 4, len(start))]))
        rows = {sid: dict(workspace, id=sid, path=path) for sid, path in
                [(self.source, source), (self.child, child), (grand_id, grand)]}
        self.chat._get.side_effect = lambda _agent, sid, _origin: rows[sid]
        forks = DirectForks(self.chat)
        for sid, expected in [(self.child, ['保留的父轮', '独立子轮']), (grand_id, ['保留的父轮'])]:
            inherited = forks.inherited(rows[sid])
            self.assertEqual([item['text'] for item in codex_turns(rows[sid]['path'], inherited=inherited)], expected)
        grand.write_bytes(encode([meta(8, grand_id, self.child, self.child, 8, child.stat().st_size)]))
        self.assertEqual([item['text'] for item in codex_turns(grand, inherited=forks.inherited(rows[grand_id]))],
                         ['保留的父轮', '独立子轮'])
        # 即使继承前缀已有缓存，访问权限和精确边界仍须核对。
        self.chat.registry.list.return_value = []
        with self.assertRaisesRegex(RunnerError, '已解绑或被替换'):
            forks.inherited(rows[self.child])
        self.chat.registry.list.return_value = [dict(self.root, binding='1:9')]
        child.write_bytes(encode([meta(4, self.child, self.source, self.source, 4, len(start)+1)]))
        with self.assertRaisesRegex(RunnerError, '请重新读取分支'):
            forks.inherited(rows[self.child])
