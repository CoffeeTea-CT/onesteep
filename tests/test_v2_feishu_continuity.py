import hashlib
import io
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import tempfile
from threading import Event, Thread
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from runner.server import App
from runner.sync import device_identity
from runner.v2.feishu_gateway import FeishuGateway, OutboxWorker
from runner.v2.store_v2 import V2Store

PNG = b'\x89PNG\r\n\x1a\nfixture'
CASE_TITLE = '仓库平台推单缺收件人邮箱'
ORDER = '987654-DEMO9'


class Clock:
    def __init__(self):
        self.at = datetime(2026, 11, 27, 1, tzinfo=timezone.utc)

    def __call__(self):
        return self.at

    def advance(self, seconds):
        self.at += timedelta(seconds=seconds)


class FakeFeishu:
    def __init__(self):
        self.detail = {}
        self.pages = {None: {'items': []}}
        self.missing = set()
        self.calls = []
        self.sent = []
        self.send_failure = None

    def __call__(self, args, *, cwd=None):
        self.calls.append((args, cwd))
        if args[:2] == ['api', 'GET']:
            if args[2].endswith('/messages'):
                params = json.loads(args[4])
                return {'data': self.pages[params.get('page_token')]}
            return {'data': {'items': self.detail[args[2].rsplit('/', 1)[-1]]}}
        if args[1] == '+messages-resources-download':
            key = args[args.index('--file-key') + 1]
            if key in self.missing:
                return {'code': 230027}
            (Path(cwd) / args[args.index('--output') + 1]).write_bytes(PNG)
            return {'ok': True, 'identity': 'bot', 'data': {}}
        self.sent.append(args)
        if isinstance(self.send_failure, Exception):
            raise self.send_failure
        if self.send_failure:
            return self.send_failure
        return {'data': {'message_id': f'om_robot{len(self.sent)}'}}


class FakeProcess:
    def __init__(self, events):
        self.stdin = io.StringIO()
        self.stderr = io.StringIO('[event] ready event_key=im.message.receive_v1\n'
                                  '[source] feishu-websocket: connected\n')
        self.stdout = io.StringIO('\n'.join(json.dumps(event) for event in events))
        self.closed = False

    def poll(self):
        return 0 if self.closed else None

    def terminate(self):
        self.closed = True

    def wait(self, timeout=None):
        return 0


class FeishuContinuityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        ws = base / 'workspace'
        ws.mkdir()
        self.store = V2Store(base / 'runner', device_identity(base / 'runner', 'test-device'), ws)
        self.addCleanup(self.store.db.close)
        self.store.migrate_legacy_tasks()
        self.clock = Clock()
        from runner.v2.workspace_registry import WorkspaceRegistry

        registry = WorkspaceRegistry(ws, self.store.data_dir)
        self.bound = registry.bind(str(ws.resolve()))['id']
        self.other = registry.bind(str((base / 'other').resolve()), create=True)['id']
        self.enterContext(patch('runner.v2.local_workflow.discover_agents', return_value=[
            dict(id='codex', available=True, background=True),
            dict(id='claude_code', available=True, background=True),
        ]))
        self.config = dict(account='work', application='runner', expected_app_id='cli_test',
                           owner_open_id='ou_owner', chat_id='oc_chat', start_at=self.clock().isoformat(), workspace=self.bound)
        self.fake = FakeFeishu()
        self.gateway = FeishuGateway(self.store, self.config, self.fake, clock=self.clock)
        self.linker = self.gateway.linker

    def row(self, table, where='', args=()):
        return self.store._row(f'SELECT * FROM v2_{table} ' + where, args)

    def rows(self, table, where='', args=()):
        return self.store._rows(f'SELECT * FROM v2_{table} ' + where, args)

    def message(self, mid, body, kind='text', **extra):
        if kind == 'text' and isinstance(body, str):
            body = {'text': body}
        result = dict(message_id=mid, chat_type='p2p', chat_id=self.config['chat_id'], sender_type='user',
                      sender_id=self.config['owner_open_id'], msg_type=kind, content=json.dumps(body, ensure_ascii=False),
                      create_time=str(int(self.clock().timestamp() * 1000)))
        return {**result, **extra}

    def task(self, task_id):
        return self.row('tasks', 'WHERE id=?', (task_id,))

    def advance(self, seconds):
        self.clock.advance(seconds)
        self.linker.tick()

    def worker(self):
        return OutboxWorker(self.store, dict(self.config, auto_send_enabled=True, dry_run_outbox=False),
                            self.fake, clock=self.clock)

    def reference_case(self, images):
        raw = self.message('om_emailb6', '<p>看下这个问题</p>', parent_id='om_emailece',
                           root_id='om_emailece')
        content = dict(title=CASE_TITLE, content=[
            [{'tag': 'text', 'text': f'订单 {ORDER}，仓库接口提示收件人邮箱不能为空。'},
             {'tag': 'a', 'text': '订单详情', 'href': 'https://example.invalid/order'},
             {'tag': 'at', 'user_name': '同事'},
             *({'tag': 'img', 'image_key': key} for key in images)]
        ])
        self.fake.detail['om_emailece'] = [dict(
            msg_type='post', body={'content': json.dumps(content, ensure_ascii=False)},
            upper_message_id='om_emailb6',
        )]
        task = self.linker.ingest(raw)
        self.assertEqual(self.task(task)['status'], 'collecting')
        self.advance(4)
        row = self.row('messages')
        self.assertEqual(row['text_plain'], '看下这个问题')
        self.assertEqual(json.loads(row['raw_json']), raw)
        self.assertEqual(self.task(task)['title'], f'{CASE_TITLE} ({ORDER})')
        self.assertEqual(sum(args[2].endswith('/om_emailece') for args, _ in self.fake.calls), 1)
        return task

    def test_v1_quote_post_attachments_and_confirmation(self):
        task = self.reference_case(['img_one'])
        self.assertEqual(self.task(task)['status'], 'material_ready')
        image = self.row('materials', "WHERE kind='image'")
        self.assertEqual(Path(image['local_path']).parent.name, 'om_emailb6')
        self.assertEqual(image['size_bytes'], len(PNG))
        self.assertEqual(image['sha256'], hashlib.sha256(PNG).hexdigest())
        self.assertEqual(image['source_account'], 'work')
        quoted = self.row('materials', "WHERE kind='quoted_text'")['text_content']
        self.assertIn('订单详情 (https://example.invalid/order)@同事', quoted)
        out = self.row('outbox')
        self.assertIn(f'同事原文已保留，订单号 {ORDER}，截图 1 已下载 → workspace，Codex 负责', out['text_body'])
        self.assertEqual(out['reply_to_message_id'], 'om_emailb6')
        self.assertEqual(self.gateway.outbox.drain(), 0)
        self.assertEqual(self.fake.sent, [])
        self.assertEqual(self.row('material_bundles')['version'], 1)

    def test_v1b_partial_retains_text_order_and_other_image(self):
        self.fake.missing.add('img_two')
        task = self.reference_case(['img_one', 'img_two'])
        self.assertEqual(self.task(task)['status'], 'material_partial')
        items = self.rows('materials', "WHERE kind='image' ORDER BY item_index")
        self.assertEqual([row['status'] for row in items], ['ready', 'failed'])
        body = self.row('outbox')['text_body']
        self.assertIn(ORDER, body)
        self.assertIn('截图 1 已下载', body)
        self.assertIn('截图 2 未下载（平台返回无权限或资源已过期），请重发截图 2', body)

    def test_missing_critical_then_resend_recovers(self):
        self.fake.missing.add('img_bad')
        self.fake.detail['om_photo'] = [self.message('om_photo', {'image_key': 'img_bad'}, 'image')]
        task = self.linker.ingest(self.message('om_empty', '看下这个', parent_id='om_photo'))
        self.advance(4)
        self.assertEqual(self.task(task)['status'], 'waiting_user')
        self.assertIn('请重发截图 1', self.row('outbox')['text_body'])
        self.linker.ingest(self.message('om_resend', {'image_key': 'img_ok'}, 'image', parent_id='om_empty'))
        self.advance(4)
        self.assertEqual(self.task(task)['status'], 'material_partial')

    def test_forward_uses_shell_for_every_attachment_and_preserves_filename(self):
        mid = 'om_shell'
        self.fake.detail[mid] = [
            self.message(mid, {}, 'merge_forward'),
            self.message('om_childtext', '<p>订单平台 &amp; WMS 对账结果</p>'),
            self.message('om_childimage', {'image_key': 'img_one'}, 'image'),
            self.message('om_childfile', {'file_key': 'file_one', 'file_name': '../../核对表.csv'}, 'file'),
        ]
        self.linker.ingest(self.message(mid, {}, 'merge_forward'))
        self.advance(4)
        attached = [args for args, _ in self.fake.calls if args[1] == '+messages-resources-download']
        self.assertEqual([args[3] for args in attached], [mid, mid])
        self.assertEqual(self.row('materials', "WHERE kind='forward_item'")['text_content'], '订单平台 & WMS 对账结果')
        row = self.row('materials', "WHERE kind='file'")
        self.assertEqual(row['title'], '../../核对表.csv')
        self.assertNotIn('核对表', Path(row['local_path']).name)

    def test_quote_dedup_cycle_and_five_layers(self):
        for index in range(1, 7):
            self.fake.detail[f'om_ref{index}'] = [self.message(
                f'om_ref{index}', f'引用层 {index}', upper_message_id=f'om_ref{index + 1}', root_id='om_root')]
        self.linker.ingest(self.message('om_root', '看下这个', upper_message_id='om_ref1', parent_id='om_ref1'))
        calls = [args[2].rsplit('/', 1)[-1] for args, _ in self.fake.calls]
        self.assertEqual(calls, [f'om_ref{index}' for index in range(1, 6)])

    def test_v2_collect_continuous_messages_and_late_screenshot(self):
        task = self.linker.ingest(self.message('om_start', '看下这个'))
        self.advance(45)
        self.assertEqual(self.linker.ingest(self.message('om_order', ORDER)), task)
        self.advance(35)
        self.assertEqual(self.linker.ingest(self.message('om_image', {'image_key': 'img_one'}, 'image')), task)
        self.advance(1)
        self.assertEqual(self.linker.ingest(self.message('om_note', '请看仓库接口推单缺失收件人邮箱')), task)
        self.advance(4)
        self.assertEqual(self.task(task)['status'], 'material_ready')
        bundles = self.rows('material_bundles', 'ORDER BY version')
        self.assertEqual([row['version'] for row in bundles], [1, 2, 3])
        self.assertIn('看下这个', bundles[0]['items_json'])
        self.assertIn(ORDER, bundles[0]['items_json'])
        self.assertIn('img_one', bundles[1]['items_json'])
        self.assertIn('缺失收件人邮箱', bundles[2]['items_json'])
        with self.store._tx():
            self.store._bump(task, status='dispatched', dispatched_at=self.clock().isoformat())
        self.advance(20)
        self.assertEqual(self.linker.ingest(self.message('om_after_dispatch', {'image_key': 'img_more'}, 'image')), task)
        self.assertEqual(self.task(task)['latest_bundle_version'], 4)
        self.assertEqual(self.task(task)['status'], 'dispatched')

    def two_tasks(self):
        first = self.linker.ingest(self.message('om_first', '订单平台推单仓库接口缺少收件人邮箱'))
        self.advance(5)
        second = self.linker.ingest(self.message('om_second', '仓库波次拣货扫描提交失败'))
        self.advance(5)
        self.assertNotEqual(first, second)
        return first, second

    def test_v3_interleaved_replies_and_clarification_keeps_material(self):
        first, second = self.two_tasks()
        self.assertEqual(self.linker.ingest(self.message('om_add1', '上游接口有异常', parent_id='om_first')), first)
        self.assertEqual(self.linker.ingest(self.message('om_add2', '会在入库以后报错', root_id='om_second')), second)
        self.assertIsNone(self.linker.ingest(self.message('om_ambiguous', {'image_key': 'img_unknown'}, 'image')))
        question = self.row('outbox', "WHERE kind='disambiguation'")
        self.assertIn(self.task(first)['title'], question['text_body'])
        self.assertIn(self.task(second)['title'], question['text_body'])
        self.assertIsNone(self.row('materials', "WHERE message_id='om_ambiguous'")['task_id'])
        self.worker().drain()
        question = self.row('outbox', "WHERE kind='disambiguation'")
        self.assertEqual(self.linker.ingest(self.message('om_choose', self.task(second)['title'],
                                                         parent_id=question['platform_message_id'])), second)
        for mid in ('om_ambiguous', 'om_choose'):
            self.assertEqual(self.row('messages', 'WHERE message_id=?', (mid,))['linked_task_id'], second)
        self.assertEqual(self.row('materials', "WHERE file_key='img_unknown'")['task_id'], second)
        self.assertEqual(self.task(second)['latest_bundle_version'], 3)

    def test_r3_unique_order_and_title_fragment_and_r2_natural_answer(self):
        first, second = self.two_tasks()
        self.linker.ingest(self.message('om_order_ref', ORDER, parent_id='om_first'))
        self.assertEqual(self.linker.ingest(self.message('om_order_named', f'麻烦关注 {ORDER} 的最新反馈')), first)
        self.assertEqual(self.linker.ingest(self.message('om_title_named', '波次拣货还需要补充操作日志')), second)
        self.assertEqual(self.row('messages', "WHERE message_id='om_title_named'")['link_rule'], 'R3')
        q = self.store.ask_question(second, prompt_text='查测试还是生产？')
        self.linker.ingest(self.message('om_r2_image', {'image_key': 'img_one'}, 'image', root_id='om_second'))
        self.assertEqual(self.row('questions', 'WHERE id=?', (q['id'],))['status'], 'pending')
        self.linker.ingest(self.message('om_r2_answer', '生产，查刚才那一单', root_id='om_second'))
        self.assertEqual(self.row('messages', "WHERE message_id='om_r2_answer'")['link_rule'], 'R2')
        self.assertEqual(self.row('questions', 'WHERE id=?', (q['id'],))['status'], 'answered')

    def test_unreferenced_override_only_for_recent_single_task(self):
        task = self.linker.ingest(self.message('om_request', '请梳理一下仓库退件认领的流程'))
        self.advance(5)
        self.assertEqual(self.linker.ingest(self.message('om_switch', '切 Codex')), task)
        self.assertEqual(self.task(task)['owner_source'], 'feishu_explicit')
        self.advance(100)
        self.linker.ingest(self.message('om_not_override', '用 Claude 负责'))
        self.assertEqual(self.task(task)['owner'], 'codex')

    def test_v4_natural_reply_and_unique_option_domain(self):
        first = self.linker.ingest(self.message('om_first', '订单平台推单仓库接口缺少收件人邮箱'))
        self.advance(5)
        ask = self.store.ask_question
        q = ask(first, prompt_text='查测试还是生产？', options=['测试', '生产'])
        self.assertEqual(self.linker.ingest(self.message('om_answer1', '生产，查刚才那一单')), first)
        self.assertEqual(self.row('questions', 'WHERE id=?', (q['id'],))['status'], 'answered')
        q = ask(first, prompt_text='查测试还是生产？')
        second = self.linker.ingest(self.message('om_second', '请帮我设计波次拣货的复盘标题'))
        self.advance(5)
        other = ask(second, prompt_text='选标题 A 还是 B', options=[{'label': '标题 A'}, {'label': '标题 B'}])
        self.assertEqual(self.linker.ingest(self.message('om_answer2', '生产，查刚才那一单')), first)
        self.assertEqual(self.row('questions', 'WHERE id=?', (q['id'],))['answer_message_id'], 'om_answer2')
        self.assertEqual(self.row('questions', 'WHERE id=?', (other['id'],))['status'], 'pending')
        self.assertEqual(len(self.rows('events', "WHERE event_type='feishu_question_continued'")), 2)
        for receipt in self.rows('outbox', "WHERE kind='answer_ack'"):
            self.assertIn('已按《', receipt['text_body'])
            self.assertEqual(receipt['reply_to_message_id'], 'om_first')

    def test_unthreaded_number_matches_the_single_pending_question(self):
        task = self.linker.ingest(self.message('om_start', '请检查仓库订单的交付时间'))
        self.advance(5)
        for index, numeric in enumerate(('选 2', '3', '选择 1')):
            q = self.store.ask_question(task, prompt_text='时间？', options=['早晨', '中午', '晚上'])
            self.assertEqual(self.linker.ingest(self.message(f'om_pick{index}', numeric)), task)
            answered = self.row('questions', 'WHERE id=?', (q['id'],))
            self.assertEqual(answered['answer_text'], ('中午', '晚上', '早晨')[index])
        self.assertEqual(len(self.rows('tasks')), 1)

    def test_out_of_range_number_keeps_question_pending(self):
        task = self.linker.ingest(self.message('om_start', '请检查仓库订单的交付时间'))
        self.advance(5)
        self.store.ask_question(task, prompt_text='时间？', options=['早晨', '中午'])
        self.assertEqual(self.linker.ingest(self.message('om_invalid', '选 9')), task)
        self.assertEqual(self.row('questions')['status'], 'pending')
        self.assertEqual(self.task(task)['status'], 'waiting_user')
        self.assertEqual(len(self.rows('tasks')), 1)
        self.assertFalse(self.rows('outbox', "WHERE kind='answer_ack'"))

    def test_direct_reply_beats_unrelated_open_disambiguation(self):
        first, second = self.two_tasks()
        self.assertIsNone(self.linker.ingest(self.message('om_unknown', '还有这个')))
        self.store.ask_question(first, prompt_text='先看哪一批？', options=['昨日', '今日'])
        self.worker().drain()
        target = self.row('questions')['feishu_message_id']
        self.assertEqual(self.linker.ingest(self.message('om_answer', '选 2', parent_id=target)), first)
        self.assertEqual(self.row('questions')['answer_text'], '今日')
        self.assertIsNone(self.row('feishu_disambiguations')['resolved_at'])
        self.assertIsNone(self.row('messages', "WHERE message_id='om_unknown'")['linked_task_id'])
        disambiguation = self.row('outbox', "WHERE kind='disambiguation'")
        chosen = self.linker.ingest(self.message('om_confirm', '选 2', parent_id=disambiguation['platform_message_id']))
        self.assertEqual(chosen, second)

    def test_r1_question_send_receipt_superseded_and_r2_confirmation_override(self):
        task = self.linker.ingest(self.message('om_request', '请梳理一下仓库退件认领的流程'))
        self.advance(5)
        old = self.store.ask_question(task, prompt_text='先查测试环境吗？')
        worker = self.worker()
        worker.drain()
        old_mid = self.row('questions', 'WHERE id=?', (old['id'],))['feishu_message_id']
        current = self.store.ask_question(task, prompt_text='请补充上架时间')
        worker.drain()
        new_mid = self.row('questions', 'WHERE id=?', (current['id'],))['feishu_message_id']
        self.linker.ingest(self.message('om_old_answer', '确认', parent_id=old_mid))
        self.assertEqual(self.row('questions', 'WHERE id=?', (old['id'],))['status'], 'superseded')
        self.assertEqual(self.row('questions', 'WHERE id=?', (current['id'],))['status'], 'pending')
        self.linker.ingest(self.message('om_current_answer', '上午十点上架', root_id=new_mid))
        self.assertEqual(self.row('messages', "WHERE message_id='om_current_answer'")['link_rule'], 'R1')
        self.assertEqual(self.row('questions', 'WHERE id=?', (current['id'],))['status'], 'answered')
        confirm = self.row('outbox', "WHERE kind='confirmation'")['platform_message_id']
        self.linker.ingest(self.message('om_switch_workspace', f'/workspace {self.other}\n换工作区', parent_id=confirm))
        self.linker.ingest(self.message('om_switch_owner', '这单用 Codex 负责', parent_id=confirm))
        row = self.task(task)
        self.assertEqual((row['workspace'], row['workflow_id']), (self.bound, 'builtin.local'))
        self.assertEqual((row['owner'], row['owner_source']), ('codex', 'feishu_explicit'))
        self.assertEqual((row['dual_plan'], row['dual_plan_source']), (0, 'workflow_default'))

    def test_v10_backfill_dedup_delivery_thread_and_terminal_late_message(self):
        duplicate = self.message('om_duplicate', '请梳理仓库退件签收查询链路')
        self.assertTrue(self.linker.record(duplicate))
        backlog = self.message('om_backlog', '请看公众号选题如何体现个人成长')
        history = {key: value for key, value in backlog.items() if key not in {'chat_type', 'sender_id', 'sender_type'}}
        history['sender'] = {'id': {'open_id': 'ou_owner'}, 'sender_type': 'user'}
        self.clock.advance(20)
        history['create_time'] = str(int(self.clock().timestamp() * 1000))
        self.fake.pages = {None: dict(items=[duplicate], has_more=True, page_token='p2'),
                           'p2': dict(items=[history])}
        self.assertEqual(self.gateway.backfill(), 1)
        self.linker.process_pending()
        self.advance(5)
        self.assertEqual(len(self.rows('messages')), 2)
        self.assertEqual(len(self.rows('tasks')), 2)
        self.assertFalse(self.linker.record(duplicate))
        self.assertEqual(self.gateway.backfill(), 0)
        params = json.loads(self.fake.calls[-2][0][4])
        self.assertEqual(params['sort_type'], 'ByCreateTimeAsc')
        self.assertEqual(int(params['start_time']), int(self.gateway.start_at.timestamp()))
        task = self.row('messages', "WHERE message_id='om_duplicate'")['linked_task_id']
        saved = self.store.deliver_task(task, summary='已查明原因', result_text='退件签收信息已核对')
        self.assertNotEqual(saved['status'], 'delivered')
        self.assertEqual(self.gateway.outbox.drain(), 0)
        worker = self.worker()
        self.assertEqual(worker.drain(), 3)
        self.assertEqual(worker.drain(), 0)
        result = self.row('outbox', "WHERE kind='result'")
        self.assertEqual(self.task(task)['status'], 'delivered')
        self.assertIsNotNone(self.task(task)['delivered_at'])
        self.assertEqual(json.loads(self.task(task)['delivery_receipt_json'])['message_id'], result['platform_message_id'])
        actual = next(args for args in self.fake.sent if result['idempotency_key'] in args)
        self.assertEqual(actual[1:4], ['+messages-reply', '--message-id', 'om_duplicate'])
        self.assertIn('--reply-in-thread', actual)
        self.assertLessEqual(len(result['idempotency_key']), 50)
        self.linker.ingest(self.message('om_late', '补充了跨仓的业务背景', parent_id=result['platform_message_id']))
        self.assertEqual(self.task(task)['status'], 'dispatched')
        self.assertEqual(self.task(task)['latest_bundle_version'], 2)
        self.assertEqual(json.loads(self.task(task)['routing_json'])['round_no'], 2)
        self.assertIsNone(self.row('outbox', "WHERE kind='late_material'"))

    def test_history_watermark_unchanged_on_bad_page_and_validated_sender(self):
        valid = self.message('om_valid', '请核查仓库退件签收的时间差')
        invalid = [self.message('om_other', '测试', sender_id='ou_someone'),
                   self.message('om_group', '测试', chat_type='group'),
                   self.message('om_bot', '测试', sender_type='bot'),
                   self.message('om_wrong_chat', '测试', chat_id='oc_elsewhere'),
                   self.message('om_app', '测试', app_id='cli_wrong')]
        self.fake.pages = {None: dict(items=[valid, *invalid], has_more=True, page_token='repeat'),
                           'repeat': dict(items=[], has_more=True, page_token='repeat')}
        watermark = self.gateway.state()['watermark']
        self.clock.advance(60)
        with self.assertRaisesRegex(Exception, '分页'):
            self.gateway.backfill()
        self.assertEqual(self.gateway.state()['watermark'], watermark)
        self.assertEqual([row['message_id'] for row in self.rows('messages')], ['om_valid'])
        self.assertFalse(self.linker.record(self.message('om_no_chattype', '测试', chat_type=None)))

    def test_outbox_definite_rejection_retries_and_uncertain_never_resends(self):
        self.linker.ingest(self.message('om_origin', '请梳理仓库退件签收查询链路'))
        self.advance(5)
        worker = self.worker()
        configured_dry_run = OutboxWorker(self.store, dict(self.config, auto_send_enabled=True), self.fake)
        self.assertEqual(configured_dry_run.drain(), 0)
        self.fake.send_failure = {'code': 230017}
        for delay in [1, 2, 4]:
            self.assertEqual(worker.drain(), 1)
            self.assertEqual(worker.drain(), 0)
            self.clock.advance(delay)
        self.assertEqual(worker.drain(), 1)
        row = self.row('outbox')
        self.assertEqual((row['attempts'], row['status']), (4, 'failed'))
        self.assertEqual(len({args[args.index('--idempotency-key')+1] for args in self.fake.sent}), 1)
        task = self.row('tasks')['id']
        self.store.ask_question(task, prompt_text='要查生产吗？')
        self.fake.send_failure = subprocess.TimeoutExpired('fixture', 60)
        self.assertEqual(worker.drain(), 1)
        question = self.row('outbox', "WHERE kind='question'")
        self.assertEqual(question['status'], 'unknown_needs_check')
        self.clock.advance(1900)
        self.assertEqual(worker.drain(), 0)

    def test_http_gateway_timeout_is_ambiguous(self):
        self.linker.ingest(self.message('om_http_timeout', '请梳理仓库退件签收查询链路'))
        self.advance(5)
        self.fake.send_failure = {'ok': False, 'code': 504}
        worker = self.worker()
        self.assertEqual(worker.drain(), 1)
        self.clock.advance(1900)
        self.assertEqual(worker.drain(), 0)
        self.assertEqual(self.row('outbox')['status'], 'unknown_needs_check')

    def test_ledger_pending_is_recovered_by_new_gateway_instance(self):
        message = self.message('om_persisted', '请梳理退件签收与上架核对流程')
        self.assertTrue(self.linker.record(message))
        self.assertEqual(self.rows('tasks'), [])
        gateway = FeishuGateway(self.store, self.config, self.fake, clock=self.clock)
        self.fake.pages = {None: {'items': [message]}}
        self.assertEqual(gateway.backfill(), 0)
        gateway.linker.process_pending()
        self.clock.advance(5)
        gateway.linker.tick()
        self.assertEqual(self.row('tasks')['status'], 'material_ready')
        self.assertEqual(len(self.rows('outbox')), 1)

    def test_deployment_dry_run_overrides_channel_send_settings(self):
        self.linker.ingest(self.message('om_dry_origin', '请梳理仓库退件签收查询链路'))
        self.advance(5)
        with patch.dict(os.environ, {'STEEP_RUNNER_DRY_RUN_OUTBOX': '1'}):
            self.assertFalse(self.worker().sending_enabled)
            self.assertEqual(self.worker().drain(), 0)
        self.assertEqual(self.row('outbox')['status'], 'pending')
        self.assertEqual(self.fake.sent, [])

    def test_crashed_send_checked_after_30_minutes(self):
        self.linker.ingest(self.message('om_origin', '请梳理仓库退件签收查询链路'))
        self.advance(5)
        worker = self.worker()
        worker._claim()
        self.clock.advance(1799)
        self.assertEqual(worker.drain(), 0)
        self.assertEqual(self.row('outbox')['status'], 'sending')
        self.clock.advance(1)
        self.assertEqual(worker.drain(), 0)
        self.assertEqual(self.row('outbox')['status'], 'unknown_needs_check')
        self.assertEqual(self.fake.sent, [])

    def test_progress_persisted_while_download_pending(self):
        raw = self.message('om_slow', {'image_key': 'img_one'}, 'image')
        self.assertTrue(self.linker.record(raw))
        self.advance(9)
        self.assertIsNone(self.row('outbox'))
        self.advance(1)
        self.advance(1)
        self.assertEqual(len(self.rows('outbox')), 1)
        self.assertEqual(self.row('outbox')['kind'], 'material_progress')
        self.linker.process_pending()
        self.assertIsNotNone(self.row('messages')['processed_at'])

    def test_long_connection_health_and_disconnect_backfill(self):
        stop = Event()
        calls = []
        mid = 'om_live'
        event = self.message(mid, '请梳理退件签收与上架核对流程')
        processes = []

        def spawn():
            calls.append('spawn')
            self.assertEqual(calls[-2], 'backfill')
            if processes:
                stop.set()
            envelope = dict(header={'app_id': 'cli_test'}, event=dict(
                sender={'sender_type': 'user', 'sender_id': {'open_id': 'ou_owner'}}, message=event))
            process = FakeProcess([envelope])
            processes.append(process)
            return process

        def request(args, **kwargs):
            if args[:3] == ['api', 'GET', '/open-apis/im/v1/messages']:
                calls.append('backfill')
                return {'items': [event]}
            return self.fake(args, **kwargs)

        gateway = FeishuGateway(self.store, self.config, request, process_factory=spawn, clock=self.clock)
        thread = Thread(target=gateway.run, args=(stop,))
        thread.start()
        try:
            thread.join(timeout=5)
        finally:
            stop.set()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(calls.count('spawn'), 2)
        self.assertGreaterEqual(calls.count('backfill'), 3)
        self.assertEqual(len(self.rows('messages')), 1)
        self.assertTrue(all(p.stdin.closed for p in processes))
        self.assertEqual(gateway.state()['status'], 'stopped')
        app = App(self.store.s, None, None, '.')
        gateway.health.update(ready=True, connected=True, status='connected')
        with patch.object(app.feishu_channels, 'state', return_value={'channels': [gateway.state()]}):
            channels = app.v2_get(urlsplit('/api/v2/state'))['channels']
        self.assertTrue(channels[0]['ready'])
        self.assertTrue(channels[0]['connected'])
        self.assertFalse(channels[0]['auto_send_enabled'])


if __name__ == '__main__':
    unittest.main()
