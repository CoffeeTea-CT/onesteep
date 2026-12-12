"""对话入口、真实三阶段、飞书追问和本机实时接口回归。"""
import base64
from http.client import HTTPConnection
import json
from threading import Barrier, Event, Lock, Thread
import unittest

from unittest.mock import patch

from runner.util import canonical
from runner.v2.adapters import CodexRunner, TurnResult
from runner.v2.chat import add_app_message
from runner.v2.routing import adaptive_route, route_task
from runner.v2.workflow_engine import WorkflowEngine
from runner.v2.workflows import build_config_snapshot
import test_v2_api_and_ui as http_fixture
import test_v2_feishu_continuity as feishu_fixture
from test_v2_routing_and_workflow import FakeRunner


PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aX1sAAAAASUVORK5CYII=')


class AppChatTests(unittest.TestCase):
    setUp = http_fixture.V2APIAndUITests.setUp
    http = http_fixture.V2APIAndUITests.http
    ok = http_fixture.V2APIAndUITests.ok

    def engine(self, overrides=None):
        self.calls = []
        lock = Lock()
        runners = {actor: FakeRunner(self.store, self.calls, lock, overrides or {})
                   for actor in ('claude_code', 'codex', 'dsh')}
        self.app.workflow_engine.runners = runners
        return WorkflowEngine(self.store, runners)

    def task(self, goal, mode='direct', suffix='1', owner='codex'):
        task = self.ok('/api/v2/tasks', dict(goal=goal, mode=mode, workspace=self.project_id, owner=owner,
                                             request_id='new-chat-' + suffix))
        return '/api/v2/tasks/' + task['id']

    def test_direct_sse_stream_and_stop_without_task_rows(self):
        with patch('runner.v2.direct_chat.local_models', return_value={
                'codex': {'default_model': 'gpt-fixture', 'default_effort': 'medium', 'fast_mode': False,
                          'models': [{'id': 'gpt-fixture', 'efforts': ['medium'], 'default_effort': 'medium'}]}}):
            def run(job):
                self.app.direct._emit(job, 'delta', text='实时增量')
                self.assertTrue(job['cancel'].wait(5))
            with patch.object(self.app.direct, '_run_codex', side_effect=run):
                sent = self.ok('/api/v2/direct/send', dict(agent='codex', workspace=self.project_id, text='只聊天'))
                conn = HTTPConnection('127.0.0.1', self.port, timeout=4)
                self.addCleanup(conn.close)
                conn.request('GET', '/api/v2/stream', headers={'Authorization': 'Bearer ' + self.token})
                stream = conn.getresponse()
                def direct_event():
                    while True:
                        line = stream.readline().decode()
                        if line == 'event: direct\n':
                            return json.loads(stream.readline().decode().removeprefix('data: '))
                        if not line:
                            self.fail('SSE 提前关闭')
                event = direct_event()
                self.assertEqual((event['run_id'], event['text']), (sent['run_id'], '实时增量'))
                self.assertTrue(self.ok('/api/v2/direct/stop', sent)['stopping'])
                self.assertTrue(direct_event()['cancelled'])
                self.assertEqual(self.ok('/api/v2/state')['tasks'], [])

    def test_direct_reply_and_multiturn_resume(self):
        for owner in ('codex', 'claude_code'):
            with self.subTest(owner=owner):
                engine = self.engine({'work': lambda turn, sid: TurnResult(
                    '第二条独立回复' if turn.resume else '# 第一轮结论', sid)})
                path = self.task('你是什么模型', 'auto', suffix=owner, owner=owner)
                engine.run_task(path.rsplit('/', 1)[1])
                first = self.ok(path)
                self.assertEqual([node['title'] for node in first['nodes']], ['第 1 轮回复'])
                self.assertEqual(first['status'], 'completed')
                turn = dict(text='帮我把上条回复简短一点', request_id='round-two')
                self.ok(path + '/chat', turn)
                engine.run_task(first['id'])
                self.ok(path + '/chat', turn)
                final = self.ok(path)
                self.assertEqual([node['title'] for node in final['nodes']], ['第 1 轮回复', '第 2 轮回复'])
                self.assertEqual([row['text_plain'] for row in final['messages']], ['你是什么模型', turn['text']])
                self.assertEqual([row['text'] for row in final['chat_replies']], ['# 第一轮结论', '第二条独立回复'])
                self.assertEqual(final['nodes'][1]['session_id'], final['nodes'][0]['session_id'])
                self.assertTrue(self.calls[-1][1].resume)
                self.assertEqual(final['outbox'], [])

    def test_sse_attachment_and_stop_round(self):
        self.assertEqual(self.http('/api/v2/stream', authorized=False)[0], 401)
        self.assertEqual(self.http('/api/v2/attachments', dict(name='bad', data='?'))[0], 409)
        conn = HTTPConnection('127.0.0.1', self.port, timeout=2)
        self.addCleanup(conn.close)
        conn.request('GET', '/api/v2/stream', headers={'Authorization': 'Bearer ' + self.token})
        stream = conn.getresponse()
        self.assertEqual(stream.status, 200)
        self.assertIn('text/event-stream', stream.getheader('Content-Type'))
        def revision():
            value = stream.readline().decode().strip()
            self.assertEqual(stream.readline().strip(), b'event: change')
            stream.readline()
            stream.readline()
            return int(value.removeprefix('id: '))
        before = revision()
        attachment = self.ok('/api/v2/attachments', dict(name='截图.png', data=base64.b64encode(PNG).decode()))
        self.assertGreater(revision(), before)
        raw = self.http('/api/v2/materials/' + attachment['id'] + '/raw')
        self.assertEqual((raw[0], raw[2]), (200, PNG))
        task = self.ok('/api/v2/tasks', dict(goal='', mode='direct', owner='codex', workspace=self.project_id,
                                             attachments=[attachment['id']], request_id='upload-test'))
        begin, stop = Event(), Event()
        def slow(turn, sid):
            self.assertIn(str(self.store.data_dir / 'materials' / 'app-uploads'), turn.image_paths[0])
            begin.set()
            self.assertTrue(stop.wait(5))
            return TurnResult('迟到结果', sid)
        engine = self.engine({'work': slow})
        engine.runners['codex'].stop_node = lambda _node: stop.set()
        thread = Thread(target=engine.run_task, args=(task['id'],))
        thread.start()
        self.addCleanup(thread.join, 6)
        self.assertTrue(begin.wait(5))
        path = '/api/v2/tasks/' + task['id']
        self.ok(path + '/stop', {'round_no': 1})
        thread.join(5)
        stopped = self.ok(path)
        self.assertEqual(stopped['status'], 'cancelled')
        self.assertEqual(stopped['nodes'][0]['status'], 'cancelled')
        self.assertEqual(stopped['chat_replies'], [])
        self.assertEqual(self.http(path + '/chat', dict(text='重复附件', attachments=[attachment['id']]))[0], 409)
        self.ok(path + '/chat', dict(text='重新继续'))
        self.assertEqual(self.http(path + '/stop', dict(round_no=1))[0], 409)
        engine = self.engine()
        engine.run_task(task['id'])
        self.assertEqual(self.ok(path)['status'], 'completed')

    def test_terminal_parent_closes_unfinished_children(self):
        task = self.store.open_or_get_task(title='本机上报', owner='antigravity', entry_type='antigravity_manual')
        parent = self.store.start_node(task['id'], key='owner', title='主会话', role='owner',
                                       actor='antigravity', tool='antigravity')
        child = self.store.start_node(task['id'], key='lookup', title='读取资料', role='evidence',
                                      actor='codex', tool='codex', parent_node_id=parent['id'])
        self.store.deliver_task(task['id'], summary='已完成')
        node = self.store.get_task_detail(task['id'])['nodes'][1]
        self.assertEqual((node['id'], node['status']), (child['id'], 'cancelled'))
        self.assertTrue(node['ended_at'])


class FeishuFollowupTests(unittest.TestCase):
    setUp = feishu_fixture.FeishuContinuityTests.setUp
    row = feishu_fixture.FeishuContinuityTests.row
    rows = feishu_fixture.FeishuContinuityTests.rows
    message = feishu_fixture.FeishuContinuityTests.message
    task = feishu_fixture.FeishuContinuityTests.task
    advance = feishu_fixture.FeishuContinuityTests.advance
    worker = feishu_fixture.FeishuContinuityTests.worker

    def closed(self):
        task_id = self.linker.ingest(self.message('om_origin', '请排查奥瑞客订单 625769-SYFQ2 缺少收件人邮箱'))
        self.advance(5)
        self.store.deliver_task(task_id, summary='已核对', result_text='原始回复')
        self.worker().drain()
        return task_id, self.row('outbox', "WHERE kind='result'")['platform_message_id']

    def test_closed_reply_reference_preserves_prior_receipt_and_sends_new_round(self):
        task_id, result_id = self.closed()
        self.advance(601)
        self.assertEqual(self.linker.ingest(self.message('om_follow', '再补下结论', parent_id=result_id)), task_id)
        self.assertEqual(self.task(task_id)['status'], 'dispatched')
        history = self.store.get_task_detail(task_id)['chat_replies']
        self.assertEqual([(row['round_no'], row['text']) for row in history], [(1, '原始回复')])
        runners = {actor: FakeRunner(self.store, [], Lock(), {}) for actor in ('codex', 'claude_code')}
        WorkflowEngine(self.store, runners).run_task(task_id)
        self.worker().drain()
        detail = self.store.get_task_detail(task_id)
        self.assertEqual(detail['status'], 'delivered')
        replies = detail['chat_replies']
        self.assertEqual([row['round_no'] for row in replies], [1, 2])
        self.assertEqual(len({row['outbox_key'] for row in replies}), 2)

    def test_topic_clarification_preserves_decision_and_defers_choice_until_next_turn(self):
        task_id = self.linker.ingest(self.message('om_topic', '请核对 Steep 应用图标和深色侧栏的配色'))
        self.advance(5)
        calls = []

        def work(turn, session):
            if len(calls) == 1:
                return TurnResult(json.dumps(dict(question='接下来选哪位设计师？',
                                                   options=['保留原设计师', '改用独立搭档'])), session)
            if len(calls) == 2:
                self.assertIn('为什么不选改用独立搭档', turn.prompt)
                self.linker.ingest(self.message('om_choice', '选 2', root_id='om_topic'))
                return TurnResult('因为还要先校验角色绑定。', session)
            self.assertIn('改用独立搭档', turn.prompt)
            self.assertNotIn('保留待确认事项', turn.prompt)
            return TurnResult('已按选择继续。', session)

        runner = FakeRunner(self.store, calls, Lock(), {'work': work})
        engine = WorkflowEngine(self.store, {'codex': runner})
        engine.run_task(task_id)
        self.worker().drain()
        outgoing = self.row('outbox', "WHERE kind='question'")
        self.assertIn('2. 改用独立搭档', outgoing['text_body'])
        self.assertEqual(self.linker.ingest(self.message(
            'om_why', '为什么不选改用独立搭档', parent_id=outgoing['platform_message_id'],
            root_id='om_topic')), task_id)
        self.assertEqual(self.row('questions')['status'], 'pending')
        engine.run_task(task_id)
        self.worker().drain()

        self.assertEqual(self.row('questions')['answer_text'], '改用独立搭档')
        self.assertEqual(self.row('outbox', "WHERE kind='question_clarification'")['text_body'],
                         '因为还要先校验角色绑定。')
        self.assertEqual(self.task(task_id)['status'], 'delivered')
        self.assertEqual(len(calls), 3)
        self.assertEqual(len({session for _, _, session in calls}), 1)
        self.assertEqual([turn.resume for _, turn, _ in calls], [False, True, True])
        self.assertEqual({turn.sandbox for _, turn, _ in calls}, {'danger_full_access'})
        command = CodexRunner(binary='codex').command
        self.assertIn('danger-full-access', command(calls[0][1]))
        self.assertIn('sandbox_mode="danger-full-access"', command(calls[-1][1]))


    def test_channel_rebind_blocks_a_queued_followup_even_with_a_previous_turn(self):
        task = self.linker.ingest(self.message('om_first', '核对项目发货规则并确认数量'))
        self.advance(5)
        calls = []
        runner = FakeRunner(self.store, calls, Lock(), {})
        engine = WorkflowEngine(self.store, {'codex': runner})
        engine.run_task(task)
        self.worker().drain()
        self.assertEqual(self.task(task)['status'], 'delivered')
        self.linker.ingest(self.message('om_next', '补查第二批', root_id='om_first'))
        with patch.object(engine, 'channels') as channels:
            channels.workspace_for_origin.return_value = self.other
            engine.run_task(task)
            self.assertEqual(len(calls), 1)
            self.assertEqual(self.task(task)['status'], 'interrupted')
            channels.workspace_for_origin.return_value = self.bound
            engine.run_task(task)
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[1][1].resume)
        self.assertIn('补查第二批', calls[1][1].prompt)

    def test_queued_explanation_still_runs_before_an_early_selection(self):
        task = self.linker.ingest(self.message('om_topic', '核对发货时使用的承运商范围'))
        self.advance(5)
        calls = []
        outputs = iter([json.dumps(dict(question='选哪种？', options=['快递', '自提'])),
                        '自提需要预约。', '已选择自提。'])
        runner = FakeRunner(self.store, calls, Lock(), {'work': lambda t, sid: TurnResult(next(outputs), sid)})
        engine = WorkflowEngine(self.store, {'codex': runner})
        engine.run_task(task)
        self.worker().drain()
        self.linker.ingest(self.message('om_why', '为什么要预约？', root_id='om_topic'))
        self.linker.ingest(self.message('om_choice', '选 2', root_id='om_topic'))
        engine.run_task(task)
        self.worker().drain()
        self.assertEqual([row['text'] for row in self.rows('chat_replies', 'ORDER BY id')],
                         ['选哪种？', '自提需要预约。', '已选择自提。'])
        self.assertEqual(len(calls), 3)
        self.assertIn('保留待确认事项', calls[1][1].prompt)
        self.assertNotIn('选 2', calls[1][1].prompt)
        self.assertNotIn('保留待确认事项', calls[2][1].prompt)
        self.assertIn('自提', calls[2][1].prompt)
        self.assertEqual(len({sid for _, _, sid in calls}), 1)
        self.assertEqual(self.task(task)['status'], 'delivered')

    def test_owner_handoff_includes_actual_selected_option_once(self):
        task = self.linker.ingest(self.message('om_start', '请确认供应商使用的送货规则'))
        self.advance(5)
        calls = []
        outputs = iter([json.dumps(dict(question='选择交接方式？', options=['送货上门', '到店自取'])), '已确认'])
        runner = FakeRunner(self.store, calls, Lock(), {'work': lambda t, sid: TurnResult(next(outputs), sid)})
        engine = WorkflowEngine(self.store, {'codex': runner, 'claude_code': runner})
        engine.run_task(task)
        self.worker().drain()
        self.store.switch_task_owner(task, owner='claude_code')
        self.linker.ingest(self.message('om_pick', '选 2', root_id='om_start'))
        engine.run_task(task)
        self.assertEqual(calls[-1][1].actor, 'claude_code')
        self.assertEqual(calls[-1][1].prompt.count('到店自取'), 1)
        self.assertNotIn('送货上门', calls[-1][1].prompt)

    def test_same_order_overrides_recency(self):
        task_id, _ = self.closed()
        self.advance(602)
        self.assertEqual(self.linker.ingest(self.message('om_follow', '625769-SYFQ2 还要补什么')), task_id)

    def test_new_order_and_new_opening_do_not_attach_to_old(self):
        task_id, result_id = self.closed()
        self.assertNotEqual(self.linker.ingest(self.message('om_new', '另一批还有 774145-KJA')), task_id)
        self.assertNotEqual(self.linker.ingest(self.message('om_explicit', '另开一单，奥瑞客新链路', parent_id=result_id)), task_id)
        self.assertEqual(self.task(task_id)['status'], 'delivered')

    def test_ambiguous_after_ten_minutes_opens_new_task(self):
        task_id, _ = self.closed()
        self.advance(601)
        self.assertNotEqual(self.linker.ingest(self.message('om_far', '这样就行吗')), task_id)
        self.assertFalse(self.rows('feishu_disambiguations'))

    def test_recent_ambiguous_message_waits_and_can_choose_new(self):
        task_id, _ = self.closed()
        self.assertIsNone(self.linker.ingest(self.message('om_ambiguous', '这样就行吗')))
        queued = self.row('outbox', "WHERE kind='disambiguation'")
        self.assertEqual(queued['text_body'], f"这条是继续追问《{self.task(task_id)['title']}》，还是新开一项任务？")
        new_id = self.linker.ingest(self.message('om_pick', '新开一项任务'))
        self.assertIsNotNone(new_id)
        self.assertNotEqual(new_id, task_id)
        self.assertEqual(self.row('messages', "WHERE message_id='om_ambiguous'")['linked_task_id'], new_id)

    def test_recent_followup_with_material_terms_adds_continuation_hint(self):
        self.fake.detail['om_quote'] = [self.message('om_quote', '仓配服务商奥瑞客，订单 625769-SYFQ2')]
        old = self.linker.ingest(self.message('om_origin', '请排查收件人邮箱缺失', parent_id='om_quote'))
        self.advance(5)
        self.store.deliver_task(old, summary='已核对', result_text='原始回复')
        self.worker().drain()
        self.assertEqual(self.linker.ingest(self.message('om_cont', '那奥瑞客那边要改接口吗？')), old)
        self.assertTrue(self.row('outbox', "WHERE kind='continuation_ack'")['text_body'].startswith('（续《'))
