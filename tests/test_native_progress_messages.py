"""过程回复、原生插话与最终答复的顺序回归。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from unittest import TestCase
from unittest.mock import Mock
from uuid import uuid4

from runner.v2.adapters import TurnResult
from runner.v2.direct_chat import DirectChat, agy_turns, claude_turns, dsh_turns
from runner.v2.dsh_sessions import dsh_history


def _text(text):
    return dict(type='text', text=text)


def _events(op, **payload):
    return dict(type='stream_event', event=dict(type=op, **payload))


class NativeProgressTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix='ct-native-progress-'))).resolve()
        self.thread = str(uuid4())
        self.path = self.root / f'{self.thread}.jsonl'
        self.direct = object.__new__(DirectChat)
        self.direct.root = self.root
        self.direct.home = self.root
        self.direct.store = Mock(data_dir=self.root)
        self.direct._emit = Mock()
        self.direct._bind = Mock()
        self.direct._context_source = Mock()

    def _records(self, rows, path=None):
        (path or self.path).write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows),
                                       encoding='utf-8')

    def _public_events(self):
        return [(call.args[1], call.kwargs.get('text')) for call in self.direct._emit.call_args_list
                if call.args[1] in ('delta', 'reply', 'progress')]

    def test_claude_durable_blocks_and_late_queue_receipt_keep_native_order(self):
        progress = '先检查现有记录。'
        self._records([
            dict(type='user', uuid='u', message=dict(content='主问题')),
            dict(type='assistant', uuid='a1', message=dict(id='first', content=[_text(progress)])),
            dict(type='assistant', uuid='a2', message=dict(id='first', content=[
                _text(progress), dict(type='tool_use', id='call', name='Read', input=dict(file_path='x'))])),
            dict(type='assistant', isSidechain=True, message=dict(id='other', content=[_text('隐藏子 Agent')])),
            dict(type='user', uuid='r', message=dict(content=[dict(type='tool_result', tool_use_id='call')])),
            dict(type='attachment', parentUuid='r', attachment=dict(type='queued_command', source_uuid='cmd',
                 prompt=[_text('继续核对'), dict(type='image', url='data:image/png;base64,fixture')])),
            dict(type='assistant', message=dict(id='second', content=[
                dict(type='thinking', thinking='隐藏思考'), _text('准备写入结果。')])),
            dict(type='assistant', message=dict(id='third', content=[_text('最终结果。')])),
            dict(type='queue-operation', operation='remove', reason='absorbed_mid_turn', commandUuid='cmd'),
        ])
        turn, = claude_turns(self.path)
        self.assertEqual(turn['timeline'], [
            dict(kind='progress', id='first', text=progress), dict(kind='supplement', index=0, images=[0]),
            dict(kind='progress', id='second', text='准备写入结果。')])
        self.assertEqual(turn['reply'], '最终结果。')
        self.assertEqual(turn['supplements'], ['继续核对'])
        self.assertEqual(turn['images'], ['data:image/png;base64,fixture'])

    def test_claude_live_tool_preamble_moves_once_and_hidden_stream_does_not_leak(self):
        self.direct.claude = '/fixture/claude'
        self.direct._spawn = Mock(return_value=(Mock(), Mock()))
        self.direct._write = Mock()
        self.direct._claude_candidates = Mock(return_value=[])
        tool = dict(type='tool_use', id='tool', name='Read', input=dict(file_path='fixture'))
        self.direct._receive = Mock(side_effect=[
            _events('message_start', message=dict(id='m1')),
            _events('content_block_delta', delta=dict(type='text_delta', text='先检查。')),
            dict(_events('content_block_delta', delta=dict(type='text_delta', text='隐藏子 Agent')),
                 parent_tool_use_id='tool'),
            _events('content_block_start', content_block=tool),
            _events('message_delta', delta=dict(stop_reason='tool_use')),
            dict(type='assistant', message=dict(id='m1', content=[_text('先检查。'), tool])),
            _events('message_start', message=dict(id='m2')),
            _events('content_block_delta', delta=dict(type='text_delta', text='检查结束。')),
            dict(type='assistant', message=dict(id='m2', content=[_text('检查结束。')])),
            dict(type='result', result='检查结束。'),
        ])
        self.direct._run_claude(dict(id='run', thread_id=self.thread, permission_mode='default',
                                    model='follow_client', effort=None, directories=[], files=[],
                                    text='主问题', cancel=Event()))
        self.assertEqual(self._public_events(), [('delta', '先检查。'), ('progress', '先检查。'), ('reply', ''),
                                                ('delta', '检查结束。'), ('reply', '检查结束。')])

    def test_dsh_history_binds_tool_preamble_and_image_insert_to_the_same_native_turn(self):
        def message(role, *blocks, source='user', step=None):
            if role == 'user':
                return dict(type='user/message', data=dict(source=dict(kind=source), content=blocks))
            return dict(type='assistant/message', data=dict(turn=1, step=step, message=dict(content=blocks)))

        sid = 'session-' + self.thread
        home = self.root / 'home'
        path = home / '.dsh/sessions/fixture' / sid / 'session.v4.jsonl'
        path.parent.mkdir(parents=True)
        image = dict(attachmentId='sha256:' + '1' * 64, mediaType='image/png', bytes=16)
        records = [
            dict(type='session', id=sid, cwd=str(self.root)), dict(type='turn/start'),
            message('user', _text('原文')), message('user', _text('内部合成'), source='goal'),
            message('assistant', _text('过程文字'), dict(type='reasoning', text='思考不可进时间线'), step=1),
            dict(type='tool/call', data=dict(turn=1, step=1, name='read')),
            message('user', _text('图文补充'), dict(type='image', attachment=image)),
            message('assistant', _text('最终答复'), step=2), dict(type='turn/end'),
        ]
        self._records([dict(row, seq=index) for index, row in enumerate(records)], path)
        turn, = dsh_turns(dsh_history(sid, home, defer_images=True))
        self.assertEqual(turn['timeline'], [dict(kind='progress', text='过程文字'),
                                            dict(kind='supplement', index=0, images=[0])])
        self.assertEqual((turn['reply'], turn['supplements'], turn['images']), ('最终答复', ['图文补充'], [image]))

    def test_dsh_live_cumulative_transcript_does_not_repeat_progress_as_final(self):
        def run(_, observe):
            observe(partial_output='读取')
            observe(tool_event=dict(type='tool_call', callId='tool', tool='Read'))
            observe(tool_event=dict(type='tool_result', callId='tool', status='completed'))
            observe(partial_output='读取完成。')
            return TurnResult(text='读取完成。')

        self.direct.dsh = Mock()
        self.direct.dsh.run.side_effect = run
        self.direct._run_dsh(dict(id='run', cwd=self.root, workspace_root=self.root, workspace='core',
                                  thread_id=None, model='follow_client', effort=None, directories=[],
                                  files=[], text='主问题', cancel=Event()))
        self.assertEqual(self._public_events(), [('reply', '读取'), ('progress', '读取'), ('reply', ''),
                                                ('reply', '完成。')])

    def test_agy_native_tool_step_uses_public_text_without_guessing_user_boundaries(self):
        row = dict(type='PLANNER_RESPONSE', source='MODEL', content='检查工具', step_index=1,
                   tool_calls=[dict(name='read_file', args={'Path': 'fixture'})])
        self._records([dict(type='USER_INPUT', content='第一问'), row, row,
                       dict(type='GENERIC', source='MODEL', content='过程里不显示这个工具回执'),
                       dict(type='PLANNER_RESPONSE', source='MODEL', step_index=3, content='第一答'),
                       dict(type='USER_INPUT', content='第二问'),
                       dict(type='PLANNER_RESPONSE', source='MODEL', step_index=5, content='第二答')])
        first, second = agy_turns(self.path)
        self.assertEqual(first['timeline'], [dict(kind='progress', id='agy/1', text='检查工具')])
        self.assertEqual((first['reply'], second['text'], second['reply']), ('第一答', '第二问', '第二答'))
        self.assertNotIn('supplements', first)

    def test_agy_live_tool_boundary_and_replay_follow_the_same_text_order(self):
        def send(handler, kind, **value):
            handler(dict(sessionId=self.thread, update=dict(sessionUpdate=kind, **value)))

        def rpc(job, process, stream, method, params, on_update=None, **kwargs):
            if method == 'session/load':
                send(on_update, 'user_message_chunk', content=_text('主问题'))
            if method in ('session/load', 'session/prompt'):
                send(on_update, 'agent_message_chunk', content=_text('先查。'))
                send(on_update, 'tool_call', toolCallId='t1', title='Read')
                send(on_update, 'tool_call_update', toolCallId='t1', status='completed')
                send(on_update, 'agent_message_chunk', content=_text('查完。'))
            return {}

        self.direct._agy_config_job = Mock(return_value=dict(process=None))
        self.direct._agy_start = Mock(return_value=(Mock(), Mock()))
        self.direct._agy_rpc = Mock(side_effect=rpc)
        self.direct._agy_transcript = Mock(return_value=None)
        self.direct._terminate = Mock()
        self.direct.recent_agy = {}
        self.direct.lock = Lock()
        self.direct._summary = Mock(return_value=None)
        self.direct._run_agy(dict(id='run', cwd=self.root, thread_id=self.thread, cancel=Event(),
                                  agy_model='follow_client', model='follow_client', effort=None,
                                  directories=[], files=[], text='主问题'))
        self.assertEqual(self._public_events(), [('delta', '先查。'), ('progress', '先查。'), ('reply', ''),
                                                ('delta', '查完。')])
        turn, = self.direct._agy_history(dict(cwd=self.root, id=self.thread))
        self.assertEqual(turn['timeline'], [dict(kind='progress', text='先查。')])
        self.assertEqual(turn['reply'], '查完。')
