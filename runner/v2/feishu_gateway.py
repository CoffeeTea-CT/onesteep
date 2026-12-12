"""飞书入站水位、事件监听和持久发件箱。"""
from datetime import datetime, timedelta, timezone
import json
import os
from queue import Empty, Queue
import subprocess
from threading import Event, Thread
from time import monotonic

from ..feishu import stamp
from ..util import RunnerError, canonical
from .chat import begin_round
from .feishu_linker import FeishuLinker
from .feishu_materials import CLIError, MaterialParser, platform_rejected, response_data
from .schema import STATUS_LABELS, TERMINAL_TASK_STATES

MESSAGES_API = '/open-apis/im/v1/messages'
BOT_JSON = ['--as', 'bot', '--format', 'json']
MAX_RETRIES = 3
UNKNOWN_AFTER = timedelta(minutes=30)


def _utcnow():
    return datetime.now(timezone.utc)


class OutboxWorker:
    def __init__(self, store, config, transport, *, clock=None, can_run=None):
        self.store, self.config = store, config
        self.transport = transport
        self.clock = clock or _utcnow
        self.can_run = can_run or (lambda: True)

    @property
    def sending_enabled(self):
        return (self.config.get('auto_send_enabled') is True
                and self.config.get('dry_run_outbox', True) is False
                and os.environ.get('STEEP_RUNNER_DRY_RUN_OUTBOX') != '1')

    def _claim(self):
        at = self.clock()
        account, chat = self.config['account'], self.config['chat_id']
        with self.store._tx():
            if not self.can_run():
                return None
            self.store.db.execute(
                "UPDATE v2_outbox SET status='unknown_needs_check',next_retry_at=NULL,"
                "error_text='30 分钟内未取得可验证的发送回执，请核查飞书原会话' "
                "WHERE account=? AND chat_id=? AND status='sending' AND attempt_started_at<=?",
                (account, chat, (at - UNKNOWN_AFTER).isoformat()),
            )
            self.store.db.execute(
                "UPDATE v2_outbox SET status='cancelled',next_retry_at=NULL "
                "WHERE account=? AND chat_id=? AND status IN ('pending','retry') AND question_id IN "
                "(SELECT id FROM v2_questions WHERE status<>'pending')", (account, chat),
            )
            row = self.store._row(
                "SELECT * FROM v2_outbox WHERE account=? AND chat_id=? AND status IN ('pending','retry') "
                "AND (next_retry_at IS NULL OR next_retry_at<=?) ORDER BY rowid LIMIT 1",
                (account, chat, at.isoformat()),
            )
            if row:
                row.update(status='sending', attempt_started_at=at.isoformat(), attempts=row['attempts'] + 1)
                self.store._update('v2_outbox', 'idempotency_key', row['idempotency_key'],
                                   {key: row[key] for key in ('status', 'attempt_started_at', 'attempts')})
            return row

    def _send(self, row):
        key = row['idempotency_key']
        if len(key) > 50:
            raise CLIError('飞书发件幂等键超过 50 字符', rejected=True)
        if row['reply_to_message_id']:
            if self.config.get('official_sdk'):
                with self.store.lock:
                    anchor = self.store._row('SELECT 1 FROM v2_messages WHERE message_id=? AND account=? '
                                             'AND chat_id=? AND sender_id=?', (row['reply_to_message_id'],
                                             self.config['account'], self.config['chat_id'], self.config['owner_open_id']))
                if not anchor:
                    raise CLIError('飞书回复目标不属于已绑定单聊', rejected=True)
            args = ['im', '+messages-reply', '--message-id', row['reply_to_message_id'], '--reply-in-thread']
        else:
            args = ['im', '+messages-send', '--chat-id', row['chat_id']]
        args += ['--text', row['text_body'].replace('<at', '＜at'), '--idempotency-key', key, *BOT_JSON]
        payload = self.transport(args)
        if platform_rejected(payload):
            raise CLIError('飞书拒绝了发送请求', rejected=True)
        data = response_data(payload)
        mid = data.get('message_id')
        if not isinstance(mid, str) or not mid or data.get('chat_id', row['chat_id']) != row['chat_id']:
            raise ValueError('飞书未返回匹配的送达回执')
        return mid

    def _finish(self, row, mid=None, error=None):
        at = self.clock()
        key = row['idempotency_key']
        with self.store._tx():
            current = self.store._row('SELECT * FROM v2_outbox WHERE idempotency_key=?', (key,))
            if current['status'] not in {'sending', 'unknown_needs_check'}:
                return
            if error:
                certain = isinstance(error, CLIError) and error.rejected
                if not certain or current['status'] == 'unknown_needs_check':
                    fields = dict(status='unknown_needs_check', next_retry_at=None,
                                  error_text='发送结果不确定，请核查飞书原会话')
                elif row['attempts'] <= MAX_RETRIES:
                    delay = timedelta(seconds=2 ** (row['attempts'] - 1))
                    fields = dict(status='retry', next_retry_at=(at + delay).isoformat(), error_text=str(error))
                else:
                    fields = dict(status='failed', next_retry_at=None, error_text=str(error))
                self.store._update('v2_outbox', 'idempotency_key', key, fields)
                return
            at = at.isoformat()
            self.store._update('v2_outbox', 'idempotency_key', key, dict(
                status='sent', platform_message_id=mid, sent_at=at, delivered_at=at,
                next_retry_at=None, error_text=None,
            ))
            if row['question_id']:
                self.store._update('v2_questions', 'id', row['question_id'], dict(feishu_message_id=mid))
            if row['kind'] == 'result' and row['task_id']:
                task_id = row['task_id']
                task = self.store._task(task_id)
                receipt = dict(channel='feishu', account=row['account'], chat_id=row['chat_id'],
                               message_id=mid, reply_to_message_id=row['reply_to_message_id'], at=at)
                if task['status'] not in TERMINAL_TASK_STATES:
                    self.store._bump(task_id, status='delivered', status_detail=STATUS_LABELS['delivered'],
                                     status_truth='fact', last_activity_source='飞书发件箱',
                                     delivered_at=at, delivery_receipt_json=canonical(receipt))
                self.store._event(task_id, 'task_delivered', '结果已送达', detail=receipt)
                pending = self.store._row(
                    "SELECT detail_json FROM v2_events WHERE task_id=? AND event_type='followup_after_queue' "
                    "AND id>(SELECT COALESCE(MAX(id),0) FROM v2_events WHERE task_id=? "
                    "AND event_type='queued_followup_started') ORDER BY id DESC LIMIT 1",
                    (task_id, task_id))
                if pending and self.store._task(task_id)['status'] == 'delivered':
                    begin_round(self.store, self.store._task(task_id), json.loads(pending['detail_json'])['message_id'])
                    self.store._event(task_id, 'queued_followup_started', '已开始发件期间收到的追问')

    def drain(self, limit=20):
        if not self.sending_enabled:
            return 0
        handled = 0
        while handled < limit and self.can_run() and (row := self._claim()):
            try:
                mid = self._send(row)
            except Exception as error:
                self._finish(row, error=error)
            else:
                self._finish(row, mid)
            handled += 1
        return handled


class FeishuGateway:
    def __init__(self, store, config, transport, *, process_factory=None, clock=None, can_run=None, wake=None):
        self.store, self.config = store, dict(config)
        self.clock = clock or _utcnow
        self.can_run = can_run or (lambda: True)
        self.transport = transport
        self.process_factory = process_factory
        parser = MaterialParser(self.config, store.data_dir / 'materials', self.transport)
        self.linker = FeishuLinker(store, self.config, parser, clock=self.clock, wake=wake, can_run=self.can_run)
        self.outbox = OutboxWorker(store, self.config, self.transport, clock=self.clock, can_run=self.can_run)
        self.binding = {key: self.config.get(key) for key in (
            'account', 'application', 'expected_app_id', 'chat_id', 'owner_open_id')}
        self.start_at = stamp(self.config.get('start_at') or self.clock().isoformat())
        self.state_key = f"v2_feishu:{config['account']}:{config['chat_id']}"
        self.health = dict(ready=False, connected=False, status='idle', last_error=None)
        if self.config.get('official_sdk'):
            self.health.update(transport='official_openapi_sdk', identity_verified=False)

    def _watermark(self):
        state = self.store.s.meta(self.state_key)
        if not state:
            # 首次切换从已运行的旧通道水位接续，避免把整段历史当作待处理任务。
            legacy = self.store.s.meta(f"feishu:{self.config['account']}")
            if legacy and legacy.get('binding') == self.binding:
                return max(self.start_at, stamp(legacy['watermark']))
            return self.start_at
        if state['binding'] != self.binding:
            raise RunnerError('飞书通道绑定已变化，需核对原有水位')
        return max(self.start_at, stamp(state['watermark']))

    def state(self):
        health = dict(self.health)
        try:
            watermark = self._watermark().isoformat()
        except (RunnerError, ValueError) as error:
            watermark = None
            health.update(status='configuration_error', last_error=str(error))
        return dict(account=self.config['account'], display_name=self.config.get('display_name'), chat_id=self.config['chat_id'],
                    enabled=True, auto_send_enabled=self.outbox.sending_enabled,
                    dry_run_outbox=not self.outbox.sending_enabled, watermark=watermark, **health)

    def backfill(self):
        end = self.clock()
        previous = self._watermark()
        start = max(self.start_at, previous - timedelta(seconds=120))
        params = dict(container_id_type='chat', container_id=self.config['chat_id'],
                      sort_type='ByCreateTimeAsc', page_size=50,
                      start_time=str(int(start.timestamp())), end_time=str(int(end.timestamp()) + 1))
        seen = set()
        count = 0
        while True:
            data = response_data(self.transport(['api', 'GET', MESSAGES_API, '--params', canonical(params), *BOT_JSON]))
            if not self.can_run():
                return count
            if not isinstance(data.get('items'), list) or not all(isinstance(x, dict) for x in data['items']):
                raise RunnerError('飞书历史列表不完整，水位保留')
            with self.store._tx():
                for raw in data['items']:
                    count += self.linker.record(raw, history=True, not_before=self.start_at)
            if not data.get('has_more'):
                break
            token = data.get('page_token')
            if not isinstance(token, str) or not token or token in seen:
                raise RunnerError('飞书分页标识无效，水位保留')
            seen.add(token)
            params['page_token'] = token
        with self.store._tx():
            watermark = max(self._watermark(), end).isoformat()
            self.store.s.setmeta(self.state_key, dict(binding=self.binding, watermark=watermark))
        return count

    def _stderr(self, process, connected):
        for line in process.stderr:
            if '[event] ready ' in line:
                self.health.update(ready=True)
            if 'feishu-websocket: connected' in line:
                self.health.update(connected=True, status='connected', last_error=None)
                connected.set()
            elif 'feishu-websocket: disconnected' in line:
                self.health.update(connected=False, status='reconnecting')

    def _listen(self, stop):
        if self.process_factory is None:
            raise RunnerError('飞书通道缺少官方事件监听')
        process = self.process_factory()
        connected, stream = Event(), Queue()

        def read():
            try:
                for line in process.stdout:
                    stream.put(line)
            finally:
                stream.put(None)

        readers = [Thread(target=read, daemon=True),
                   Thread(target=self._stderr, args=(process, connected), daemon=True)]
        for reader in readers:
            reader.start()
        try:
            caught_up = False
            checkpoint = last_online = monotonic()
            while not stop.is_set() and self.can_run():
                if self.health['connected']:
                    last_online = monotonic()
                elif self.config.get('official_sdk') and monotonic() - last_online >= 45:
                    return
                if connected.is_set() or (caught_up and self.config.get('official_sdk') and monotonic() >= checkpoint):
                    connected.clear()
                    # 补齐历史请求结束到 WebSocket 握手之间的消息，也覆盖 CLI 自行重连。
                    self.backfill()
                    caught_up = True
                    checkpoint = monotonic() + 900
                try:
                    line = stream.get(timeout=0.25)
                except Empty:
                    continue
                if line is None:
                    return
                if not caught_up:
                    self.backfill()
                    caught_up = True
                try:
                    raw = json.loads(line)
                except ValueError:
                    continue
                if isinstance(raw, dict):
                    self.linker.record(raw, not_before=self.start_at)
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
            for reader in readers:
                reader.join(timeout=1)
            for pipe in (process.stdin, process.stdout, process.stderr):
                pipe.close()

    def _run_work(self, stop, action, error_key):
        while not stop.is_set():
            if self.can_run():
                try:
                    action()
                except Exception as error:
                    self.health[error_key] = str(error)
                else:
                    self.health.pop(error_key, None)
            stop.wait(0.25)

    def _tick(self):
        self.linker.tick()
        self.outbox.drain()

    def run(self, stop):
        workers = []
        attempt = 0
        while not stop.is_set():
            if not self.can_run():
                self.health.update(connected=False, status='waiting')
                stop.wait(1)
                continue
            started = monotonic()
            self.health.update(ready=False, connected=False, status='backfill')
            if self.config.get('official_sdk'):
                self.health.update(identity_verified=False)
            try:
                self.backfill()
                if not self.can_run():
                    continue
                if self.config.get('official_sdk'):
                    self.health.update(identity_verified=True)
                if not workers:
                    workers = [Thread(target=self._run_work, args=(stop, action, key), daemon=True)
                               for action, key in ((self.linker.process_pending, 'material_error'),
                                                   (self._tick, 'outbox_error'))]
                    for worker in workers:
                        worker.start()
                self.health.update(status='connecting')
                self._listen(stop)
                if not stop.is_set() and self.can_run():
                    self.health.update(last_error='飞书事件监听已断开')
            except Exception as error:
                self.health.update(last_error=str(error))
            self.health.update(ready=False, connected=False, status='reconnecting')
            attempt = 0 if monotonic() - started >= 30 else min(attempt + 1, 6)
            stop.wait(2 ** attempt)
        self.health.update(ready=False, connected=False, status='stopped')
        for worker in workers:
            worker.join(timeout=None if self.config.get('official_sdk') else 1)
