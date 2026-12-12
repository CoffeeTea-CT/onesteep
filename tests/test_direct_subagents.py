from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from uuid import UUID

from runner.util import RunnerError
from runner.v2.direct_subagents import snapshot


FIRST = '11111111-1111-4111-8111-111111111111'
SECOND = '22222222-2222-4222-8222-222222222222'
CHILD_A = '30303030-3030-4030-8030-303030303030'
CHILD_B = '40404040-4040-4040-8040-404040404040'
CHILD_FOREIGN = '50505050-5050-4050-8050-505050505050'
CHILD_MISMATCH = '60606060-6060-4060-8060-606060606060'
TURN = '71717171-7171-4171-8171-717171717171'


def row(kind, **payload):
    return {'type': kind, 'payload': payload}


def native_text(phase, text, role='assistant', identifier=None):
    return row('response_item', type='message', phase=phase, role=role, id=identifier,
               content=[{'type': 'output_text', 'text': text}])


def write_events(path, events, *, start=0):
    with path.open('a' if start else 'w', encoding='utf-8') as stream:
        for index, event in enumerate(events, start):
            stream.write(json.dumps(dict(event, ordinal=index), ensure_ascii=False) + '\n')


def first_events(cwd, child, parent, task, name, *, started=True):
    source = {'subagent': {'thread_spawn': {
        'parent_thread_id': parent, 'depth': 1, 'agent_path': task,
        'agent_role': '测试执行', 'agent_nickname': name,
    }}}
    events = [
        row('session_meta', id=child, cwd=str(cwd), source=source, parent_thread_id=parent,
            subagent_history_start_ordinal=3, forked_from_id=parent, base_instructions='私有系统指令'),
        native_text('commentary', '不应出现的继承父进度'),
        native_text('final_answer', '不应出现的继承父答复'),
        row('response_item', type='agent_message', recipient='other', content='私有代理通信'),
        row('response_item', type='reasoning', summary='私有思考'),
    ]
    if started:
        events.extend([
            row('event_msg', type='task_started', turn_id=TURN),
            native_text('commentary', f'{name}已核对来源。'),
            row('event_msg', type='item_completed', turn_id=TURN,
                item={'type': 'CommandExecution', 'id': 'cmd-a', 'exit_code': 0,
                      'command': '私有命令参数', 'aggregated_output': '私有完整工具输出'}),
            native_text('commentary', '不可展示的系统角色行', role='system'),
        ])
    return source, events


def seed_children(database, sessions, cwd, foreign):
    paths = {}
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute('CREATE TABLE thread_spawn_edges(parent_thread_id, child_thread_id PRIMARY KEY, status)')
        for child, owner, recorded, directory, name in [
            (CHILD_A, FIRST, FIRST, cwd, '核对资料'),
            (CHILD_B, FIRST, FIRST, cwd, '检查对照'),
            (CHILD_FOREIGN, FIRST, FIRST, foreign, '越区来源'),
            (CHILD_MISMATCH, FIRST, SECOND, cwd, '归属不符'),
        ]:
            task = '/root/alpha' if child == CHILD_A else '/root/beta' if child == CHILD_B else '/root/foreign'
            _, events = first_events(directory, child, recorded, task, name, started=child != CHILD_B)
            indexed, _ = first_events(directory, child, owner, task, name)
            path = sessions / (child + '.jsonl')
            write_events(path, events)
            paths[child] = path, len(events)
            connection.execute('INSERT INTO threads VALUES (?,?,?,?,?,?,?)',
                               (child, str(directory), 0, json.dumps(indexed), name, 2, str(path)))
            connection.execute('INSERT INTO thread_spawn_edges VALUES (?,?,?)', (owner, child, 'open'))
    return paths


def finish(paths):
    path, start = paths[CHILD_A]
    write_events(path, [
        native_text('commentary', '新增进度已进入本机记录。'),
        native_text('final_answer', '最终答复已核对两条记录。', identifier='same-reply'),
        row('event_msg', type='item_completed', turn_id=TURN,
            item={'type': 'AgentMessage', 'id': 'same-reply', 'phase': 'final_answer',
                  'content': [{'type': 'Text', 'text': '最终答复已核对两条记录。'}]}),
        row('event_msg', type='task_complete', turn_id=TURN, last_agent_message='不直接读取的回退答复'),
    ], start=start)


class DirectSubagentSnapshots(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix='ct-subagent-test-')
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        home, cwd, other = root / 'home', root / 'pm', root / 'other'
        codex = home / '.codex'
        for path in (cwd, other, codex / 'sessions'):
            path.mkdir(parents=True)
        self.database = codex / 'state_5.sqlite'
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('CREATE TABLE threads(id,cwd,archived,source,title,updated_at_ms,rollout_path)')
        self.paths = seed_children(self.database, codex / 'sessions', cwd, other)
        self.binding = 'pm-fixture-binding'
        registry = SimpleNamespace(
            list=lambda **kwargs: [{'id': 'pm', 'binding': self.binding}],
            for_path=lambda path: {'id': 'pm'} if Path(path) == cwd else {'id': 'other'},
        )
        self.chat = SimpleNamespace(home=home, registry=registry,
                                    _get=lambda agent, parent, origin: {'id': parent, 'workspace': 'pm'})

    def read(self, **options):
        query = {'parent': FIRST, 'workspace': 'pm', 'binding': self.binding, **options}
        return snapshot(self.chat, {key: [value] for key, value in query.items()})

    def test_only_related_and_authorized_children_are_public(self):
        self.assertEqual([(child['id'], child['name']) for child in self.read()['children']],
                         [(CHILD_A, 'Alpha'), (CHILD_B, 'Beta')])
        self.assertEqual(self.read(parent=SECOND)['children'], [])
        for options in ({'parent': SECOND, 'child': CHILD_A}, {'child': CHILD_FOREIGN}, {'child': CHILD_MISMATCH},
                        {'binding': 'old-binding', 'child': CHILD_A}):
            with self.assertRaises(RunnerError):
                self.read(**options)

    def test_discovery_works_with_older_source_only_indexes(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('DROP TABLE thread_spawn_edges')
        self.assertEqual([child['id'] for child in self.read()['children']], [CHILD_A, CHILD_B])

    def test_newest_direct_child_remains_available_after_many_earlier_children(self):
        original = self.paths[CHILD_A][0]
        directory = Path(json.loads(original.read_bytes().splitlines()[0])['payload']['cwd'])
        with closing(sqlite3.connect(self.database)) as connection, connection:
            for number in range(85):
                child = str(UUID(int=0x71111111000040008000000000000000 + number))
                source, events = first_events(directory, child, FIRST, f'/root/extra-{number}', '其他子 Agent')
                path = original.with_name(f'{child}.jsonl')
                write_events(path, events)
                connection.execute('INSERT INTO threads VALUES (?,?,?,?,?,?,?)',
                                   (child, str(directory), 0, json.dumps(source), '其他子 Agent', 3, str(path)))
                connection.execute('INSERT INTO thread_spawn_edges VALUES (?,?,?)', (FIRST, child, 'open'))
        receipt = self.read(child=child)
        self.assertEqual(len(receipt['children']), 87)
        self.assertEqual(receipt['child']['id'], child)

    def test_active_new_events_conditional_read_completion_and_privacy(self):
        started = self.read(child=CHILD_A)['child']
        self.assertEqual(started['status'], 'started')
        self.assertEqual([(item['kind'], item['text']) for item in started['events']],
                         [('progress', '核对资料已核对来源。'), ('tool', '执行命令')])
        self.assertTrue(self.read(child=CHILD_A, version=started['version'])['child']['unchanged'])
        self.assertEqual(self.read(child=CHILD_B)['child']['status'], 'unknown')
        finish(self.paths)
        done = self.read(child=CHILD_A, version=started['version'])['child']
        self.assertEqual(done['status'], 'completed')
        self.assertNotEqual(done['version'], started['version'])
        self.assertEqual([item['text'] for item in done['events'] if item['kind'] == 'reply'], ['最终答复已核对两条记录。'])
        self.assertIn('新增进度已进入本机记录。', [item['text'] for item in done['events']])
        self.assertNotIn('私有', json.dumps(done, ensure_ascii=False))

    def test_failed_turn_is_drawn_from_native_terminal_evidence(self):
        path, start = self.paths[CHILD_B]
        write_events(path, [row('event_msg', type='task_started', turn_id=TURN),
                            row('event_msg', type='turn_failed', turn_id=TURN, error='私有生错误')], start=start)
        self.assertEqual(self.read(child=CHILD_B)['child']['status'], 'failed')

    def test_identical_public_messages_with_different_ids_both_appear(self):
        path, start = self.paths[CHILD_A]
        write_events(path, [native_text('commentary', '相同进度消息', identifier=identifier)
                            for identifier in ('msg-1', 'msg-2')], start=start)
        self.assertEqual(sum(item['text'] == '相同进度消息' for item in self.read(child=CHILD_A)['child']['events']), 2)
