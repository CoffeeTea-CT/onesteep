import json
from threading import Event, Lock
import time
import unittest
from uuid import uuid4

from runner.util import RunnerError
from runner.v2.direct_questions import DirectQuestions


class QuestionChat:
    def __init__(self):
        self.lock = Lock()
        self.jobs = {}
        self.events = []
        self.valid = True

    def _steer_workspace_valid(self, job):
        return self.valid

    def _emit(self, job, kind, **data):
        self.events.append(dict(kind=kind, **data))


class DirectQuestionTests(unittest.TestCase):
    def setUp(self):
        self.chat = QuestionChat()
        self.questions = DirectQuestions(self.chat)
        self.thread, self.turn, self.scope = (str(uuid4()) for _ in range(3))
        self.job = dict(id='run-1', agent='codex', thread_id=self.thread, turn_id=self.turn,
                        cancel=Event(), window_scope=self.scope)
        self.chat.jobs[self.job['id']] = self.job
        self.sent = []
        self.params = dict(threadId=self.thread, turnId=self.turn, itemId='native-item', isBlocking=True,
                           questions=[dict(id='qualified', header='验收', question='请选择处理方式',
                                           options=[dict(label='仅核对', description='保留原记录'),
                                                    dict(label='补充材料', description='带已有材料')],
                                           isOther=True),
                                      dict(id='note', header='备注', question='写下说明')])
        self.addCleanup(self.questions.close, self.job, cancel=True)

    def offer(self, **params):
        return self.questions.offer(self.job, 'item/tool/requestUserInput', {**self.params, **params}, 'native-rpc', self.sent.append)

    def body(self):
        return dict(run_id=self.job['id'], thread_id=self.thread, request_id=self.chat.events[-1]['request_id'],
                    answers={'qualified': {'option': 1}, 'note': {'text': '只补充本周材料'}})

    def test_ack_requires_original_window_turn_and_options_and_can_only_be_sent_once(self):
        self.assertTrue(self.offer())
        self.assertTrue(self.questions.blocking(self.job))
        body = self.body()
        self.assertNotIn('questions', self.chat.events[-1])
        with self.assertRaises(RunnerError):
            self.questions.read(body, str(uuid4()))
        form = self.questions.read(body, self.scope)
        self.assertEqual('补充材料', form['questions'][0]['options'][1]['label'])
        with self.assertRaises(RunnerError):
            self.questions.answer({**body, 'thread_id': str(uuid4())}, self.scope)
        with self.assertRaises(RunnerError):
            self.questions.answer({**body, 'answers': {'qualified': {'option': 5}}}, self.scope)
        ack = self.questions.answer(body, self.scope)
        self.assertTrue(ack['answered'])
        self.assertEqual([{'answers': {'qualified': {'answers': ['补充材料']},
                                       'note': {'answers': ['只补充本周材料']}}}], self.sent)
        with self.assertRaises(RunnerError):
            self.questions.answer(body, self.scope)
        self.assertNotIn('pending_question', self.job)
        self.assertNotIn('只补充本周材料', json.dumps(self.chat.events, ensure_ascii=False))

    def test_nonblocking_and_native_resolution_do_not_wait_or_echo_reply(self):
        self.assertTrue(self.offer(isBlocking=False))
        self.assertFalse(self.questions.blocking(self.job))
        self.assertIsNotNone(self.job['pending_question'])
        body = self.body()
        self.questions.native_resolved(self.job, {'threadId': self.thread, 'requestId': 'native-rpc'})
        self.assertEqual('resolved', self.chat.events[-1]['state'])
        self.assertEqual([], self.sent)
        with self.assertRaises(RunnerError):
            self.questions.answer(body, self.scope)

    def test_secret_approval_and_other_turn_do_not_render_cards(self):
        self.assertFalse(self.questions.offer(self.job, 'item/commandExecution/requestApproval', self.params,
                                               'native-approval', self.sent.append))
        self.assertTrue(self.offer(questions=[dict(self.params['questions'][0], isSecret=True)]))
        self.assertTrue(self.offer(turnId=str(uuid4())))
        self.assertTrue(self.offer(threadId=str(uuid4())))
        self.assertEqual([], self.chat.events)
        self.assertEqual([{'answers': {}}] * 3, self.sent)

    def test_native_command_approval_is_scoped_and_defaults_to_decline(self):
        self.job['permission_mode'] = 'follow_native'
        params = dict(threadId=self.thread, turnId=self.turn, itemId='command', command='ls /tmp')
        method = 'item/commandExecution/requestApproval'
        self.assertTrue(self.questions.offer(self.job, method, params, 'first', self.sent.append))
        body = self.body()
        body['answers'] = {'approval': {'option': 0}}
        with self.assertRaises(RunnerError):
            self.questions.answer(body, str(uuid4()))
        self.questions.answer(body, self.scope)
        self.assertEqual(self.sent, [{'decision': 'accept'}])

        self.assertTrue(self.questions.offer(self.job, method, params, 'second', self.sent.append))
        self.questions.close(self.job, cancel=True)
        self.assertEqual(self.sent[-1], {'decision': 'decline'})

    def test_cancel_and_timeout_settle_empty_once(self):
        self.questions.timeout = .03
        self.assertTrue(self.offer())
        body = self.body()
        end = time.monotonic() + 1
        while not self.sent and time.monotonic() < end:
            time.sleep(.01)
        self.questions.close(self.job, cancel=True)
        self.assertEqual([{'answers': {}}], self.sent)
        self.assertEqual('expired', self.chat.events[-1]['state'])
        with self.assertRaises(RunnerError):
            self.questions.answer(body, self.scope)
        self.chat.events.clear()
        self.questions.timeout = 5
        self.job['question_wire_ids'].clear()
        self.assertTrue(self.offer())
        self.questions.close(self.job, cancel=True)
        self.questions.close(self.job, cancel=True)
        self.assertEqual('cancelled', self.chat.events[-1]['state'])
        self.assertEqual(2, len(self.sent))

    def test_workspace_replacement_while_waiting_blocks_reads_and_submissions(self):
        self.assertTrue(self.offer())
        body = self.body()
        self.chat.valid = False
        with self.assertRaises(RunnerError):
            self.questions.read(body, self.scope)
        with self.assertRaises(RunnerError):
            self.questions.answer(body, self.scope)
        self.assertEqual([], self.sent)
