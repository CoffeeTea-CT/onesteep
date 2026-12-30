import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from runner.codex_appserver import CodexAppServer
from runner.v2.direct_chat import DirectChat, codex_turns, context_prompt
from runner.v2.workspace_collaboration import wrap_agent_prompt


TURN_ID = str(UUID(int=1, version=4))
NEXT_TURN_ID = str(UUID(int=2, version=4))
CHILD_ID = str(UUID(int=3, version=4))
THREAD_ID = str(UUID(int=4, version=4))
INLINE = 'data:image/png;base64,YXR0YWNobWVudA=='
EXTRA = 'data:image/png;base64,Ym9keQ=='


def event(kind, turn_id=TURN_ID, **values):
    return dict(type='event_msg', payload=dict(type=kind, turn_id=turn_id, **values))


def response(role, identity, blocks, *, phase=None, turn_id=TURN_ID):
    return dict(type='response_item', payload=dict(type='message', role=role, id=identity, phase=phase,
                content=blocks, internal_chat_message_metadata_passthrough=dict(
                    turn_id=turn_id, content_item_kinds=['user.' + ('text' if block['type'] == 'input_text' else 'image')
                                                         for block in blocks] if role == 'user' else ['unknown'])))


def completed(item, turn_id=TURN_ID):
    return event('item_completed', turn_id, item=item)


def text(value):
    return dict(type='input_text', text=value)


def image(url):
    return dict(type='input_image', image_url=url)


class CodexMessageTimelineTest(unittest.TestCase):
    def test_local_attachments_reopen_as_names_without_paths_or_new_file_access(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            raw = context_prompt('核对库存', [(root / '表格 "A".docx', 'file'), (root / '旧资料', 'dir')])
            wrapped = wrap_agent_prompt(raw, '模拟额外说明')
            turn, = self.decode(root, [event('task_started'), event('user_message', message=wrapped),
                response('user', 'first', [text(wrapped)]), event('task_complete', last_agent_message='已核对')])
        self.assertEqual(turn['text'], '核对库存')
        self.assertEqual(turn['paths'], [dict(kind='file', name='表格 "A".docx'), dict(kind='dir', name='旧资料')])
        self.assertNotIn(str(root), json.dumps(turn, ensure_ascii=False))
        self.assertNotIn('RUNNER_CONTEXT_PATHS', str(turn))

    def test_attachment_only_round_keeps_its_reply_and_the_next_request_separate(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            raw = context_prompt('', [(root / '资料.md', 'file')])
            first, second = self.decode(root, [event('task_started'), response('user', 'first', [text(raw)]),
                event('user_message', message=raw), event('task_complete', last_agent_message='已收到文件'),
                event('task_started', NEXT_TURN_ID), response('user', 'other', [text('继续')], turn_id=NEXT_TURN_ID),
                event('task_complete', NEXT_TURN_ID, last_agent_message='已处理')])
        self.assertEqual((first['text'], first['reply'], first['paths']),
                         ('', '已收到文件', [dict(kind='file', name='资料.md')]))
        self.assertEqual((second['text'], second['reply']), ('继续', '已处理'))
        self.assertNotIn('paths', second)

    def test_image_echo_does_not_duplicate_label_or_remove_adjacent_document(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            raw = context_prompt('看附件', [(root / '截图.png', 'file'), (root / '表格.xlsx', 'file')])
            turn, = self.decode(root, [event('task_started'), event('user_message', message=raw),
                response('user', 'first', [text(raw), image(INLINE)]), event('task_complete')])
        self.assertEqual(turn['images'], [INLINE])
        self.assertEqual(turn['paths'], [dict(kind='file', name='表格.xlsx')])

    def test_malformed_context_is_not_an_attachment(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            valid = context_prompt('看附件', [(root / 'example.txt', 'file')])
            for raw in (valid.replace('用户附加的本机路径', '示例'),
                        valid.replace(str(root), '..'), valid.replace('- 文件 "', '- 文件 "错误" "'),
                        valid.replace('example.txt', r'\ud800'),
                        context_prompt('看附件', [(root / str(i), 'dir') for i in range(33)])):
                with self.subTest(raw=raw[:80]):
                    turn, = self.decode(root, [response('user', 'first', [text(raw)])])
                    self.assertNotIn('paths', turn)
                    self.assertEqual(turn['text'], '看附件')

    def test_input_echoes_progress_and_pure_image_supplement_follow_native_order(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            path = directory / 'local.png'
            path.write_bytes(b'not the exported inline bytes')
            missing = directory / 'missing.png'
            wrapper = (f'# Files mentioned by the user:\n\n## local.png: {path}\nImage attachment: true\n\n'
                       f'## missing.png: {missing}\nImage attachment: true\n\n## My request:\n原问题')
            blocks = [text(wrapper), text(f'<image name=[Image #1] path="{path}">'), image(INLINE), text('</image>'),
                      text(f'<image name=[Image #2] path="{missing}">'), image(EXTRA), text('</image>')]
            parent, = self.decode(directory, [
                event('task_started'),
                response('user', 'first', blocks),
                completed(dict(type='UserMessage', id='first-echo', content=[
                    dict(type='text', text=wrapper), dict(type='local_image', path=str(path)),
                    dict(type='local_image', path=str(missing))])),
                completed(dict(type='AgentMessage', id='p1', phase='commentary', content=[
                    dict(type='Text', text='第一条公开进展')])),
                response('assistant', 'p1', [text('第一条公开进展')], phase='commentary'),
                response('user', 'followup-1', [image(INLINE)]),
                completed(dict(type='UserMessage', id='followup-1-echo',
                               content=[dict(type='local_image', path=str(path))])),
                response('assistant', 'p2', [text('第二条公开进展')], phase='commentary'),
                dict(type='response_item', payload=dict(type='reasoning', summary=[text('私有推理')])),
                response('user', 'followup-2', [text('再发原问题')]),
                completed(dict(type='UserMessage', id='followup-2-echo', content=[text('再发原问题')])),
                response('user', 'followup-3', [text('再发原问题')]),
                completed(dict(type='UserMessage', id='followup-3-echo', content=[text('再发原问题')])),
                response('assistant', 'stale', [text('别的原生轮')], phase='commentary', turn_id=NEXT_TURN_ID),
                response('assistant', 'other-phase', [text('非公开')], phase='unrecognized'),
                response('assistant', 'answer', [text('最终答复')], phase='final_answer'),
                completed(dict(type='AgentMessage', id='answer', phase='final_answer', text='最终答复')),
                event('task_complete', last_agent_message='原生回执'),
            ])
        self.assertEqual(parent['text'], '原问题')
        self.assertEqual(parent['images'], [INLINE, EXTRA, INLINE])
        self.assertEqual(parent['supplements'], ['', '再发原问题', '再发原问题'])
        self.assertEqual(parent['timeline'], [
            dict(kind='progress', id='p1', text='第一条公开进展'),
            dict(kind='supplement', index=0, images=[2]),
            dict(kind='progress', id='p2', text='第二条公开进展'),
            dict(kind='supplement', index=1, images=[]),
            dict(kind='supplement', index=2, images=[]),
        ])
        self.assertEqual(parent['reply'], '最终答复')
        self.assertEqual(parent['steps'], [])
        self.assertTrue(parent['native_turn_completed'])

    def test_declared_local_fallback_preserves_unrelated_body_image_and_repeated_next_turn(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            local = directory / 'header.png'
            local.write_bytes(b'header')
            wrapper = f'# Files mentioned by the user:\n\n## header.png: {local}\nImage attachment: true\n\n## My request:\n一样'
            turns = self.decode(directory, [
                event('task_started'),
                response('user', 'one', [text(wrapper), image(EXTRA)]),
                response('assistant', 'progress', [text('公开进展，不是最终答复')], phase='commentary'),
                event('turn_aborted', last_agent_message='公开进展，不是最终答复'),
                event('task_started', NEXT_TURN_ID),
                response('user', 'two', [text('一样')], turn_id=NEXT_TURN_ID),
                response('assistant', 'old', [text('旧协议回复')], turn_id=NEXT_TURN_ID),
                event('task_complete', NEXT_TURN_ID),
            ])
        self.assertEqual([turn['text'] for turn in turns], ['一样', '一样'])
        self.assertEqual(turns[0]['images'], [EXTRA, str(local)])
        self.assertEqual([turn['reply'] for turn in turns], ['', '旧协议回复'])

    def test_subagent_receipt_and_repeated_activity_are_one_child(self):
        with TemporaryDirectory() as folder:
            parent, = self.decode(Path(folder), [
                event('task_started'),
                response('user', 'first', [text('调用子代理')]),
                dict(type='response_item', payload=dict(type='function_call', name='spawn_agent', call_id='call-one')),
                completed(dict(type='SubAgentActivity', kind='started', id='call-one',
                               agent_thread_id=CHILD_ID, agent_path='/root/fixture')),
                dict(type='response_item', payload=dict(type='function_call_output', call_id='call-one',
                     output=json.dumps({'task_name': '/root/fixture'}))),
                completed(dict(type='SubAgentActivity', kind='completed', id='other',
                               agent_thread_id=CHILD_ID, agent_path='/root/fixture')),
            ])
        self.assertEqual(parent['subagent_calls'], [
            dict(id='call-one', child_id=CHILD_ID, task_name='/root/fixture', label='fixture')])

    @staticmethod
    def decode(directory, records):
        rollout = directory / 'rollout.jsonl'
        rollout.write_text('\n'.join(json.dumps(record) for record in records), encoding='utf-8')
        return codex_turns(rollout)

    def test_live_progress_is_cumulative_unknown_phase_waits_and_other_turn_is_ignored(self):
        subject = SimpleNamespace(codex='mock', lock=Lock(), questions=Mock(), _emit=Mock(),
                                  _bind=Mock(), _codex_turn_ready=Mock(), _set_steer_ready=Mock())
        job = dict(id='job', cwd=Path('/'), thread_id=THREAD_ID, model='follow_client', effort=None,
                   text='提问', files=[], directories=[], fast_mode=False, cancel=Event())
        bot, agent_message = Mock(), 'agentMessage'

        def turn(*_, on_notification, on_turn_ready, **_options):
            def notice(method, turn_id=TURN_ID, **values):
                on_notification(method, dict(threadId=THREAD_ID, turnId=turn_id, **values))

            finish = dict(id='final', type=agent_message, phase='final_answer', text='最终答复')
            on_turn_ready(THREAD_ID, TURN_ID)
            notice('item/started', item=dict(id='p1', type=agent_message, phase='commentary', text=''))
            notice('item/agentMessage/delta', itemId='p1', delta='在')
            notice('item/agentMessage/delta', itemId='p1', delta='检查')
            notice('item/completed', item=dict(id='p1', type=agent_message, phase='commentary', text='在检查'))
            notice('item/agentMessage/delta', NEXT_TURN_ID, itemId='bad', delta='其他轮次')
            notice('item/agentMessage/delta', itemId='p2', delta='阶段暂未知')
            notice('item/started', item=dict(type='subAgentActivity', id='spawn', agentThreadId=CHILD_ID,
                                            kind='started', agentPath='/root/fixture'))
            notice('item/completed', item=dict(id='p2', type=agent_message, phase='commentary', text='阶段暂未知'))
            notice('item/reasoning/textDelta', itemId='hidden', delta='私有推理')
            notice('item/agentMessage/delta', itemId='final', delta='最终')
            notice('turn/completed', turn=dict(id=TURN_ID, items=[finish], status='completed'))
            notice('item/agentMessage/delta', itemId='p1', delta='迟到')
            return dict(status='completed', text='最终答复')

        bot.run_turn.side_effect = turn
        with patch('runner.v2.direct_chat.CodexAppServer', return_value=bot), \
                patch('runner.v2.direct_chat.CodexTurnDiff'), \
                patch('runner.v2.direct_chat.general_agent_instructions', return_value=''):
            DirectChat._run_codex(subject, job)
        self.assertEqual([(args[1], kwargs) for args, kwargs in subject._emit.call_args_list], [
            ('progress', dict(item_id='p1', text='在')),
            ('progress', dict(item_id='p1', text='在检查')),
            ('subagent_call', dict(call=dict(id='spawn', child_id=CHILD_ID, task_name='/root/fixture',
                                             label='fixture'))),
            ('progress', dict(item_id='p2', text='阶段暂未知')),
            ('delta', dict(text='最终答复')),
            ('reply', dict(text='最终答复')),
        ])

    def test_app_server_does_not_relabel_public_progress_or_stale_completion_as_final(self):
        app = CodexAppServer('mock', Path('/'), None)
        app.process = Mock()
        app.on_deferred_request = app.waiting_on_question = None
        completed_p1 = dict(type='agentMessage', id='p1', text='进展')

        def request(method, _params, on_notification, **_options):
            if method == 'thread/resume':
                return dict(thread=dict(id=THREAD_ID))
            on_notification('turn/started', dict(threadId=THREAD_ID, turn=dict(id=TURN_ID)))
            on_notification('turn/completed', dict(threadId=THREAD_ID, turn=dict(id=NEXT_TURN_ID, status='failed')))
            on_notification('item/started', dict(threadId=THREAD_ID, turnId=TURN_ID,
                                                 item={**completed_p1, 'phase': 'commentary', 'text': ''}))
            on_notification('item/completed', dict(threadId=THREAD_ID, turnId=TURN_ID, item=completed_p1))
            on_notification('turn/completed', dict(threadId=THREAD_ID,
                                                  turn=dict(id=TURN_ID, items=[completed_p1], status='completed')))
            return dict(turn=dict(id=TURN_ID))

        app.request = request
        result = app.run_turn('提问', None, None, thread_id=THREAD_ID)
        self.assertEqual((result['turn_id'], result['status'], result['text']), (TURN_ID, 'completed', ''))


if __name__ == '__main__':
    unittest.main()
