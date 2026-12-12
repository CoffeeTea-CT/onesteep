"""本人私聊入站台账、收集窗口与按序会话关联。"""
from datetime import datetime, timedelta, timezone
import json
import re
from threading import Lock

from ..feishu import stamp
from ..util import RunnerError, canonical, digest
from .chat import begin_round, option_labels
from .feishu_materials import (ATTACHMENTS, ORDER, REFERENCES, SAFE_ID, MaterialBundle,
                               message_parts, substantive, unpack)
from .routing import (FEISHU_SCOPE_HISTORY, OWNER, explicit_overrides,
                      explicit_workspace, feishu_workspace, route_task, workspace_root)
from .schema import STATUS_LABELS, TERMINAL_TASK_STATES
from .workspace_registry import WorkspaceRegistry
from .workflows import build_config_snapshot

OWNERS = {'claude_code': 'Claude Code', 'codex': 'Codex', 'antigravity': 'Antigravity', 'dsh': 'DSH'}
ANSWER = re.compile(r'^(?:生产(?:环境)?|测试(?:环境)?|开发(?:环境)?|预发(?:环境)?|好|对|是|否|可以|确认|同意|不同意|不用|取消|继续|不继续|选[ A-Za-z0-9一二三]+|[AB１２12])(?:$|[，,。！!\s])', re.I)
NUMBERED_CHOICE = re.compile(r'(?:选(?:择)?\s*)?(\d+)[。！!]?')
NEW_REQUEST = re.compile(r'(?:帮我|请|另外|新任务).*(?:写|设计|开发|分析|梳理|创建|生成|整理|拟定|另查)')
ACTION = re.compile(OWNER.pattern + r'[。！!]?', re.I)
NEW_TOPIC = re.compile(r'^(?:另外|另一个|另开|新开|新问题|新任务|换个|写一篇|再查一单|再看一单)')
FOLLOWUP = re.compile(r'^(?:那|所以|这样|这个|上面|刚才|请再|再补|帮我把|能不能|还要|还有|为什么)|(?:怎么样|怎么处理|怎么办|吗|呢)[？?。]?$')
EDIT_LAST_REPLY = re.compile(r'^(?:请|能不能|帮我)*(?:再)?把(?:上[一条个次轮]*|刚才的|那条|这条|原来的|刚刚的)?'
                             r'(?:回复|结论|答复).{0,12}(?:缩短|改短|简短|精简|润色|再改)')
NEW_CHOICE = re.compile(r'^(?:新开|新任务|新问题|另开)(?:一项|一单|个任务|一项任务|一个任务)?[。！!]?$')
CONTINUE_CHOICE = re.compile(r'^(?:继续|追问|上一单|旧任务)(?:追问|这单|上一单)?[。！!]?$')
GENERIC_CLOSED = re.compile(r'帮我|看一下|看下|再看|查一下|缺少|一下|这边|那边|这个|那个|回复|是否|还要|需要|问题|任务|单据|单号|接口|改一下|改短|简短|为什么|请问|订单|仓库|邮箱|缺失|缺|处理|确认|再查')

def _closed_terms(text, minimum=3):
    text = GENERIC_CLOSED.sub(' ', text).casefold()
    groups = re.findall(r'[a-z][a-z0-9-]{2,}|[\u4e00-\u9fff]{2,}', text)
    terms = {group for group in groups if group.isascii() and len(group) >= minimum}
    terms.update(group[i:i+length] for group in groups if not group.isascii()
                 for length in range(minimum, min(8, len(group)) + 1)
                 for i in range(len(group) - length + 1))
    return terms


def _selection(text, tasks):
    label = re.fullmatch(r'(?:选\s*)?(?:第)?\s*([1-9][0-9]*|[一二三四五六七八九])\s*(?:个|项)?[。！!]?', text)
    if label:
        token = label[1]
        if len(token) > len(str(len(tasks))):
            return None
        index = int(token) if token.isascii() else '一二三四五六七八九'.index(token) + 1
        return tasks[index - 1] if index <= len(tasks) else None
    matches = _named(text, tasks, allow_fragment=True)
    return matches[0] if len(matches) == 1 else None


def _named(text, tasks, allow_fragment=False):
    if not text:
        return []
    normalized = re.sub(r'[\W_]', '', text).casefold()
    terms = set(re.findall(r'[\u4e00-\u9fff]{2,}|[A-Za-z0-9][A-Za-z0-9-]{2,}', text))
    terms |= {normalized} if allow_fragment else set()
    fragment_lengths = (2, 4) if allow_fragment else (3, 6)
    for term in list(terms):
        stripped = re.sub(r'^(?:归入|归到|放到|补给|补充给|给|关于|任务|选|是)+|(?:那个|这单|这条|任务|那件|这个|的补充)+$', '', term)
        if stripped:
            terms.add(stripped)
        if re.fullmatch(r'[\u4e00-\u9fff]+', stripped) and len(stripped) >= fragment_lengths[0]:
            for length in range(fragment_lengths[0], min(fragment_lengths[1], len(stripped)) + 1):
                terms.update(stripped[i:i+length] for i in range(len(stripped)-length+1))
    generic = {'这个', '那个', '任务', '问题', '相关', '补充', '看一下', '帮我', '一下', '这边', '收到了', '缺少',
               '看一下这个', '帮我看看', '验证一下', '再看一下', '补充说明'}
    terms = {term.casefold() for term in terms if term not in generic and len(term) >= fragment_lengths[0]}
    orders = set(ORDER.findall(text.upper()))
    by_order = [task for task in tasks if orders.intersection(task.get('orders', ORDER.findall(task['title'].upper())))]
    if by_order:
        return by_order

    titles = {}
    for task in tasks:
        title = task['title']
        if title == '飞书材料待补充':
            continue
        titles[task['id']] = re.sub(r'[\W_]', '', title).casefold()
    exact = {key for key, value in titles.items() if len(value) >= 3 and value in normalized}
    if exact:
        return [task for task in tasks if task['id'] in exact]
    # 只有区分候选任务的业务片段才能单独定向。命中多个任务就交给澄清。
    matched = set()
    for term in terms:
        owners = [key for key, value in titles.items() if term in value]
        if len(owners) == 1:
            matched.add(owners[0])
    return [task for task in tasks if task['id'] in matched]


def _option_hit(text, question):
    options = json.loads(question['options_json'] or 'null')
    if isinstance(options, dict):
        options = options.get('options', list(options))
    tokens = []
    for option in options if isinstance(options, list) else []:
        if isinstance(option, dict):
            tokens.extend(option.get(key) for key in ('label', 'value', 'text'))
        else:
            tokens.append(option)
    prompt = question['prompt_text']
    tokens += re.findall(r'生产|测试|预发|开发环境|沙箱|正式环境', prompt)
    tokens += re.findall(r'(?<![A-Za-z])[A-Z](?![A-Za-z])', prompt)
    tokens += re.findall(r'《([^》]+)》|“([^”]+)”', prompt)
    for word in tokens:
        if isinstance(word, tuple):
            word = next(filter(None, word), '')
        if isinstance(word, str) and word.strip():
            pattern = re.escape(word.strip())
            if word.isascii():
                pattern = r'(?<![A-Za-z0-9])' + pattern + r'(?![A-Za-z0-9])'
            if re.search(pattern, text, re.I):
                return True
    return False


def _question_about_choice(text):
    return bool(FOLLOWUP.search(text) or re.search(r'[？?]|^(?:为啥|怎么|如何|什么|为何|能否)', text))


def _answer_like(text, question):
    if option_labels(json.loads(question['options_json'] or 'null')) and _question_about_choice(text):
        return False
    # Keep matching replies to previously stored confirmation prompts.
    if question.get('kind') == 'solution_gate' and len(text) <= 500 and re.search(
            r'确认方案|继续.{0,6}PRD|按.{0,12}写.{0,5}PRD|修改.{0,8}(?:方案|边界)|到此.{0,5}收口', text, re.I):
        return True
    return bool(text and not (len(text) > 14 and NEW_REQUEST.search(text)) and len(text) <= 100
                and (_option_hit(text, question) or ANSWER.search(text)))


class FeishuLinker:
    def __init__(self, store, config, parser, *, clock=None, wake=None, can_run=None):
        self.store = store
        self.config = config
        self.account, self.chat = config['account'], config['chat_id']
        self.parser = parser
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._process_lock = Lock()
        self.workspace = workspace_root(store.workspace)
        self.wake = wake or (lambda: None)
        self.can_run = can_run or (lambda: True)
        self.bound_workspace = config.get('workspace')
        self.registry = WorkspaceRegistry(self.workspace, store.data_dir)
        self.pairing_messages = {(row['app_id'], row['chat_id'], row['message_id'])
                                 for row in config.get('pairing_messages', ())}
        self.pairing_references = tuple(mid for app, chat, mid in self.pairing_messages
                                        if app == config.get('expected_app_id') and chat == self.chat)

    def _record(self, raw, *, history=False):
        message, sender_id, sender_type = message_parts(raw)
        mid = message.get('message_id')
        header = raw.get('header')
        app = (header.get('app_id') if isinstance(header, dict) else None) or raw.get('app_id')
        expected = self.config.get('expected_app_id')
        if self.config.get('official_sdk') and not history and app != expected:
            return None
        chat_type = message.get('chat_type') or ('p2p' if history else None)
        if not (isinstance(mid, str) and SAFE_ID.fullmatch(mid) and sender_id
                and sender_id == self.config.get('owner_open_id') and sender_type == 'user'
                and message.get('chat_id') == self.chat and chat_type == 'p2p'
                and not message.get('deleted') and (not app or not expected or app == expected)):
            return None
        if (app or expected, self.chat, mid) in self.pairing_messages:
            return None
        at = self.clock()
        try:
            sent_at = stamp(message['create_time']) if message.get('create_time') else at
        except (ValueError, OverflowError, OSError):
            sent_at = at
        text, _, _ = unpack(message)
        return dict(message_id=mid, account=self.account, app_id=app or expected, chat_id=self.chat,
                    sender_id=sender_id, sender_type=sender_type, parent_id=message.get('parent_id'),
                    root_id=message.get('root_id'), upper_message_id=message.get('upper_message_id'),
                    thread_id=message.get('thread_id'),
                    msg_type=message.get('msg_type') or message.get('message_type'),
                    raw_json=json.dumps(raw, ensure_ascii=False), text_plain=text,
                    sent_at=sent_at.isoformat(), received_at=at.isoformat())

    def record(self, raw, *, history=False, not_before=None):
        row = self._record(raw, history=history)
        if row and (not_before is None or stamp(row['sent_at']) >= not_before):
            with self.store._tx():
                if not self.can_run():
                    return False
                row.update(link_rule='workspace_pending', link_reason=self.bound_workspace)
                self.store._insert('v2_messages', row, ignore=True)
                return bool(self.store.db.execute('SELECT changes()').fetchone()[0])
        return False

    def ingest(self, raw):
        if not self.record(raw):
            return None
        self.process_pending()
        mid = message_parts(raw)[0]['message_id']
        with self.store.lock:
            return self.store._row('SELECT linked_task_id FROM v2_messages WHERE message_id=?',
                                   (mid,))['linked_task_id']

    def process_pending(self):
        result = None
        with self._process_lock:
            while self.can_run():
                with self.store.lock:
                    row = self.store._row(
                        'SELECT * FROM v2_messages WHERE account=? AND chat_id=? AND processed_at IS NULL '
                        'ORDER BY sent_at,rowid LIMIT 1', (self.account, self.chat))
                    if not row:
                        return result
                    refs = tuple(dict.fromkeys(row[key] for key in REFERENCES if row[key]))
                    issue = self._message_workspace_issue(row, refs)
                    known = tuple(ref for ref in refs if not issue and
                                  (self._question_for(ref) or self._task_for(ref) or self._outbox_for(ref)))
                bundle = None if issue else self.parser.parse(json.loads(row['raw_json']),
                    skip_references=(*known, *self.pairing_references), allow_reference=self._allow_reference)
                if not self.can_run():
                    return result
                with self.store._tx():
                    if not self.can_run():
                        return result
                    if self.store._row('SELECT processed_at FROM v2_messages WHERE message_id=?',
                                       (row['message_id'],))['processed_at']:
                        continue
                    own_text = next((item['text_content'] for item in bundle.items
                                     if item['kind'] == 'text' and item['text_content']), '') if bundle else ''
                    if own_text and not row['text_plain']:
                        row['text_plain'] = own_text
                        self.store._update('v2_messages', 'message_id', row['message_id'],
                                           {'text_plain': own_text})
                    self._flush(stamp(row['sent_at']), inclusive=False)
                    if issue := issue or self._message_workspace_issue(row, refs):
                        self._reject_workspace(row, issue)
                        result = None
                    else:
                        result = self._link(row, bundle)
                    self.store._update('v2_messages', 'message_id', row['message_id'],
                                       {'processed_at': self.clock().isoformat()})
                if result:
                    self.wake()
        return result

    def tick(self):
        self._tick()
        self.wake()

    def _tick(self):
        with self.store._tx():
            if not self.can_run():
                return
            pending = self.store._row(
                'SELECT sent_at FROM v2_messages WHERE account=? AND chat_id=? AND processed_at IS NULL '
                'ORDER BY sent_at LIMIT 1', (self.account, self.chat))
            at = self.clock()
            if pending:
                at = min(at, stamp(pending['sent_at']))
            self._flush(at, inclusive=not pending)
            if not pending:
                return
            for row in self.store._rows(
                'SELECT * FROM v2_messages WHERE account=? AND chat_id=? AND processed_at IS NULL '
                "AND received_at<=? AND (parent_id IS NOT NULL OR root_id IS NOT NULL "
                "OR upper_message_id IS NOT NULL OR msg_type<>'text')",
                (self.account, self.chat, (self.clock() - timedelta(seconds=10)).isoformat()),
            ):
                if not self._message_workspace_issue(row, tuple(row[key] for key in REFERENCES if row[key])):
                    self._reply(row, 'material_progress', '收到，正在取引用原文和附件。')

    def _active(self):
        return [task for task in self._channel_tasks('1=1', 'created_at,id')
                if task['status'] not in TERMINAL_TASK_STATES]

    def _channel_tasks(self, condition, order):
        return self.store._rows('SELECT * FROM v2_tasks WHERE origin_account=? AND origin_chat_id=? '
                                f'AND workspace=? AND {condition} ORDER BY {order}',
                                (self.account, self.chat, self.bound_workspace))

    def _questions(self, task):
        return self.store._rows("SELECT * FROM v2_questions WHERE task_id=? AND status='pending'", (task['id'],))

    def _question_for(self, ref):
        return self.store._row('SELECT q.* FROM v2_questions q JOIN v2_tasks t ON q.task_id=t.id '
                               'WHERE feishu_message_id=? AND t.origin_account=? AND t.origin_chat_id=?',
                               (ref, self.account, self.chat))

    def _outbox_for(self, ref):
        return self.store._row('SELECT kind FROM v2_outbox WHERE platform_message_id=? AND account=? AND chat_id=?',
                               (ref, self.account, self.chat))

    def _task_for(self, ref):
        return self.store._row('SELECT t.* FROM v2_tasks t WHERE t.origin_account=? AND t.origin_chat_id=? '
                               'AND (t.id IN (SELECT linked_task_id FROM v2_messages WHERE message_id=?) '
                               'OR t.id IN (SELECT task_id FROM v2_outbox WHERE platform_message_id=?))',
                               (self.account, self.chat, ref, ref))

    def _reply(self, row, kind, text):
        return self.store.enqueue_feishu(kind=kind, account=self.account, chat_id=self.chat, text=text,
                                         source=row['message_id'], reply_to=row['message_id'])

    def _bind(self, row, task, rule, reason):
        self.store._update('v2_messages', 'message_id', row['message_id'],
                           dict(linked_task_id=task['id'], link_rule=rule, link_reason=reason))
        return task['id']

    def _save_materials(self, bundle):
        for item in bundle.items:
            self.store._insert('v2_materials', item)

    def _add_bundle(self, task, *mids):
        task_id = task['id']
        for mid in mids:
            self.store.db.execute('UPDATE v2_materials SET task_id=? WHERE message_id=? AND task_id IS NULL',
                                  (task_id, mid))
        items = self.store._rows('SELECT m.* FROM v2_materials m JOIN v2_messages e ON e.message_id=m.message_id '
                                 'WHERE m.task_id=? ORDER BY e.sent_at,e.rowid,m.item_index', (task_id,))
        bundle = MaterialBundle(items, self.account, task['latest_bundle_version'] + 1)
        routing = json.loads(task['routing_json'])
        encoded = canonical(items)
        self.store._insert('v2_material_bundles', dict(
            id=f'{task_id}-v{bundle.version}', task_id=task_id, version=bundle.version,
            sha256=digest(encoded.encode()), readiness=bundle.readiness, summary=bundle.summary,
            items_json=encoded, source_account=self.account, created_at=self.clock().isoformat(),
        ))
        self.store._bump(task_id, latest_bundle_version=bundle.version, last_activity_source='飞书消息')
        self.store._event(task_id, 'material_bundle_updated', f'已保存材料 v{bundle.version}',
                          detail=dict(version=bundle.version, message_ids=mids, readiness=bundle.readiness))
        self._mark_bundle_origin(task_id, bundle.version, routing)
        return bundle

    def _add(self, row, task, rule, reason, mids=None, *, clarify_question=None):
        if not self._task_workspace_available(task, row):
            return None
        task_id = self._bind(row, task, rule, reason)
        bundle = self._add_bundle(task, *(mids or (row['message_id'],)))
        if clarify_question and task['status'] == 'waiting_user' and not self.store._uncertain(task_id):
            begin_round(self.store, self.store._task(task_id), row['message_id'], clarify_question=clarify_question)
        elif task['status'] in {'delivered', 'completed'}:
            begin_round(self.store, self.store._task(task_id), row['message_id'], hinted=rule == 'R8_recent')
            if rule == 'R8_recent':
                self.store._task_feishu_reply(task, 'continuation_ack', f"（续《{task['title']}》）已开始处理。",
                                              row['message_id'])
        elif task['result_summary'] is not None:
            # 当前回复已经入箱，回执事务会处理后到的追问。
            self.store._event(task_id, 'followup_after_queue', '已保存下一轮追问',
                              detail={'message_id': row['message_id']})
        elif task['status'] in {'material_ready', 'material_partial'}:
            status = 'material_' + bundle.readiness
            self.store._bump(task_id, status=status, status_detail=STATUS_LABELS[status])
        elif task['status'] == 'collecting' or (task['status'] == 'waiting_user' and task['collect_window_seconds']
                                                and not self._questions(task)):
            self._collect(task, row, bundle)
        return task_id

    def _collect(self, task, row, bundle, routing=None):
        window = task['collect_window_seconds']
        text = row['text_plain']
        if window is None:
            has_context = (any(row[key] for key in REFERENCES) or
                           any(item['kind'] in ATTACHMENTS | {'quoted_text', 'forward_item'} for item in bundle.items))
            window = 4 if has_context or (substantive(text) and len(text) >= 10) else 90
        # 短起手语的窗口在取得实质说明后收敛为防抖窗口。
        if window == 90 and substantive(text) and len(text) >= 10 and not ORDER.fullmatch(text):
            window = 4
        due = stamp(row['sent_at']) + timedelta(seconds=window)
        if routing is None:
            routing = json.loads(task['routing_json'])
        self.store._bump(task['id'], status='collecting', status_detail=STATUS_LABELS['collecting'],
                         needs_user=0, needs_user_summary=None, collect_until=due.isoformat(),
                         collect_window_seconds=window, title=bundle.title, title_source='feishu_material',
                         **self._routing_fields(routing))

    def _routing(self, items):
        own = '\n'.join(item['text_content'] for item in items
                        if item['kind'] == 'text' and item['text_content'])
        return route_task(own, self.account, registry=self.registry, default_workspace=self.bound_workspace)

    def _message_workspace_issue(self, row, refs):
        try:
            feishu_workspace(self.registry, self.bound_workspace, text=row['text_plain'] or '')
        except RunnerError as error:
            return str(error)
        if row['link_rule'] == 'workspace_pending' and row['link_reason'] != self.bound_workspace:
            return '通道绑定已改变。请确认当前工作区后重新发出这条消息。'
        if any(self._reference_outside_scope(ref) for ref in refs):
            return FEISHU_SCOPE_HISTORY
        return None

    def _allow_reference(self, ref):
        with self.store.lock:
            return not self._reference_outside_scope(ref)

    def _reference_outside_scope(self, ref):
        question = self._question_for(ref)
        task = self.store._task(question['task_id']) if question else self._task_for(ref)
        if task and task['workspace'] != self.bound_workspace:
            return True
        choice = self.store._row(
            'SELECT d.candidates_json FROM v2_feishu_disambiguations d JOIN v2_outbox o '
            'ON d.outbox_key=o.idempotency_key WHERE d.account=? AND d.chat_id=? AND o.platform_message_id=?',
            (self.account, self.chat, ref))
        return bool(choice and self._choices_outside_scope(choice))

    def _choices_outside_scope(self, record):
        for task_id in json.loads(record['candidates_json']):
            if not self.store._row('SELECT id FROM v2_tasks WHERE id=? AND workspace=? '
                                   'AND origin_account=? AND origin_chat_id=?',
                                   (task_id, self.bound_workspace, self.account, self.chat)):
                return True
        return False

    def _reject_workspace(self, row, text):
        self._reply(row, 'workspace_unavailable', text)
        self.store._update('v2_messages', 'message_id', row['message_id'],
                           dict(link_rule='workspace_rejected', link_reason=text))

    def _task_workspace_available(self, task, row):
        try:
            feishu_workspace(self.registry, self.bound_workspace, inherited=task['workspace'])
        except RunnerError as error:
            self._reject_workspace(row, str(error))
            return False
        if task['legacy_readonly']:
            self._reject_workspace(row, '此任务已归档。请另开任务。')
            return False
        return True

    def _mark_bundle_origin(self, task_id, version, routing):
        self.store._update('v2_material_bundles', 'id', f'{task_id}-v{version}', {
            'source_account': routing.get('source_account', self.account),
            'desensitize_required': int(bool(routing.get('desensitize_required'))),
        })

    @staticmethod
    def _routing_fields(routing):
        return dict(workspace=routing['workspace'], workflow_id=routing['workflow_id'],
                    owner=routing['owner'], owner_source=routing['owner_source'],
                    dual_plan=int(routing['dual_plan']), dual_plan_source=routing['dual_plan_source'],
                    routing_json=canonical(routing))

    def _freeze(self, routing):
        return canonical(build_config_snapshot(self.workspace, routing['workflow_path'], routing))

    def _flush(self, at, *, inclusive=True):
        op = '<=' if inclusive else '<'
        if not self.registry.get(self.bound_workspace):
            return
        rows = self.store._rows('SELECT * FROM v2_tasks WHERE origin_account=? AND origin_chat_id=? '
                                f"AND status='collecting' AND collect_until{op}? AND workspace=?",
                                (self.account, self.chat, at.isoformat(), self.bound_workspace))
        for task in rows:
            task_id = task['id']
            bundle = self.store._row('SELECT * FROM v2_material_bundles WHERE task_id=? AND version=?',
                                     (task_id, task['latest_bundle_version']))
            if bundle is None:
                self._add_bundle(task, task['origin_message_id'])
                bundle = self.store._row('SELECT * FROM v2_material_bundles WHERE task_id=? AND version=1',
                                         (task_id,))
            missing = bundle['readiness'] == 'missing_critical'
            status = 'waiting_user' if missing else 'material_' + bundle['readiness']
            routing = json.loads(task['routing_json'])
            frozen = task['config_snapshot_json']
            if not missing and routing.get('workflow_path') and 'workflow_yaml' not in json.loads(frozen):
                frozen = self._freeze(routing)
            self.store._bump(task_id, status=status, status_detail=STATUS_LABELS[status], needs_user=int(missing),
                             config_snapshot_json=frozen,
                             needs_user_summary=bundle['summary'] if missing else None, collect_until=None,
                             collect_window_seconds=task['collect_window_seconds'] if missing else None)
            if missing:
                text = f"《{task['title']}》还缺关键材料。{bundle['summary']}。"
            else:
                owner = OWNERS.get(task['owner'], task['owner'])
                space = routing.get('workspace_name') or task['workspace']
                text = (f"已收到《{task['title']}》：{bundle['summary']} → {space}，{owner} 负责。"
                        + routing.get('confirmation', ''))
            self.store._task_feishu_reply(task, 'material_missing' if missing else 'confirmation', text,
                                          [task_id, bundle['version']])

    def _answer(self, row, task, question, rule, answer=None):
        if not self._task_workspace_available(task, row):
            return None
        self._bind(row, task, rule, '命中待答问题')
        answer = answer or row['text_plain'] or '已回复附件，请查看随附材料'
        self._add_bundle(task, row['message_id'])
        route = json.loads(task['routing_json'])
        # 解释还在队列中时也要保留这一轮，解释结束后由 _finish_clarification 接续已答选项。
        explaining = (route.get('clarify_question_id') == question['id']
                      and task['status'] in {'dispatched', 'running', 'interrupted'})
        if route.get('chat_mode') and not explaining and not self.store._row(
                "SELECT 1 FROM v2_nodes WHERE task_id=? AND status='running'", (task['id'],)):
            begin_round(self.store, self.store._task(task['id']), row['message_id'], answer_to=question, answer_text=answer)
        self.store.answer_question(task['id'], question['id'], version=question['version'],
                                   answer_text=answer, answer_message_id=row['message_id'])
        self.store._event(task['id'], 'feishu_question_continued', '已收到飞书回答，等待续接', question['node_id'],
                          detail=dict(question_id=question['id'], message_id=row['message_id'],
                                      session_id=question['session_id'], rule=rule))
        self.store._task_feishu_reply(task, 'answer_ack', f"已按《{task['title']}》继续：{answer[:100]}",
                                      row['message_id'])
        return task['id']

    def _clarification(self, row, text, refs):
        records = self.store._rows(
            'SELECT d.*,o.platform_message_id FROM v2_feishu_disambiguations d JOIN v2_outbox o '
            'ON d.outbox_key=o.idempotency_key WHERE d.account=? AND d.chat_id=? AND d.resolved_at IS NULL '
            'ORDER BY d.created_at DESC', (self.account, self.chat))
        addressed = [record for record in records if record['platform_message_id'] in refs
                     or record['message_id'] in refs]
        if refs and not addressed:
            return None
        matches = []
        for record in addressed or records:
            ids = json.loads(record['candidates_json'])
            tasks = [self.store._task(task_id) for task_id in ids]
            if len(tasks) == 1:
                if not addressed and not timedelta(0) <= stamp(row['sent_at']) - stamp(record['created_at']) <= timedelta(minutes=10):
                    continue
                if NEW_CHOICE.fullmatch(text):
                    matches.append((record, None))
                    continue
                task = tasks[0] if CONTINUE_CHOICE.fullmatch(text) else _selection(text, tasks)
            else:
                task = _selection(text, tasks)
            if task:
                matches.append((record, task))
        if len(matches) != 1:
            return None
        record, task = matches[0]
        if self._choices_outside_scope(record):
            self._reject_workspace(row, FEISHU_SCOPE_HISTORY)
            return False
        if task is None:
            original = self.store._row('SELECT * FROM v2_messages WHERE message_id=?', (record['message_id'],))
            items = self.store._rows('SELECT * FROM v2_materials WHERE message_id=? ORDER BY item_index',
                                     (record['message_id'],))
            task_id = self._new_task(original, MaterialBundle(items, self.account))
            self.store._update('v2_feishu_disambiguations', 'message_id', original['message_id'],
                               dict(selected_task_id=task_id, resolved_at=self.clock().isoformat()))
            if task_id is None:
                return False
            return self._bind(row, self.store._task(task_id), 'R6_resolved', '按用户澄清新开任务')
        if not self._task_workspace_available(task, row):
            return False
        self.store._update('v2_feishu_disambiguations', 'message_id', record['message_id'],
                           dict(selected_task_id=task['id'], resolved_at=self.clock().isoformat()))
        self.store._update('v2_messages', 'message_id', record['message_id'],
                           dict(linked_task_id=task['id'], link_rule='R6_resolved', link_reason='按用户澄清归入'))
        return self._add(row, task, 'R6_resolved', '用户选择了候选任务',
                         mids=(record['message_id'], row['message_id']))

    def _override(self, row, refs, active):
        targets = {task['id']: task for ref in refs if (task := self._task_for(ref))}
        if not targets and len(active) == 1:
            task = active[0]
            origin = self.store._row('SELECT sent_at FROM v2_messages WHERE message_id=?',
                                     (task['origin_message_id'],))
            if origin and timedelta(0) <= stamp(row['sent_at']) - stamp(origin['sent_at']) <= timedelta(seconds=90):
                targets = {task['id']: task}
        if len(targets) != 1:
            return None
        task = next(iter(targets.values()))
        if task['status'] in TERMINAL_TASK_STATES:
            return None
        if not self._task_workspace_available(task, row):
            return False
        overrides = explicit_overrides(row['text_plain'])
        task_id = task['id']
        acknowledgement = f"已更新《{task['title']}》"
        try:
            self.store.switch_task_owner(task_id, owner=overrides['owner'], owner_source='feishu_explicit')
        except RunnerError as error:
            self.store._task_feishu_reply(task, 'override_ack', str(error), row['message_id'])
            return self._bind(row, task, 'override', '暂未应用快捷覆盖')
        self.store._event(task_id, 'feishu_override', row['text_plain'])
        self.store._task_feishu_reply(task, 'override_ack', acknowledgement, row['message_id'])
        return self._bind(row, task, 'override', '飞书快捷覆盖')

    def _link(self, row, bundle):
        text, mid = row['text_plain'], row['message_id']
        self._save_materials(bundle)
        active = self._active()
        refs = tuple(dict.fromkeys(row[key] for key in REFERENCES if row[key]))
        resolved = self._clarification(row, text, refs)
        if resolved is not None:
            return resolved or None
        if NEW_TOPIC.search(text):
            return self._new_task(row, bundle)
        if ACTION.fullmatch(text):
            changed = self._override(row, refs, active)
            if changed is not None:
                return changed or None

        # R1 先于 R2；根消息是原请求时，回复的问题仍有优先权。
        for ref in refs:
            if question := self._question_for(ref):
                task = self.store._task(question['task_id'])
                if question['status'] == 'pending' and task['status'] not in TERMINAL_TASK_STATES:
                    return self._address_question(row, task, question, 'R1')
                return self._add(row, task, 'R1', '旧问题的补充材料')
        for ref in refs:
            if task := self._task_for(ref):
                return self._related(row, task, 'R2')

        try:
            selection = explicit_workspace(text, self.registry)
        except RunnerError as error:
            self._reject_workspace(row, str(error))
            return None
        if selection:
            return self._new_task(row, bundle)
        closed = self._channel_tasks("status IN ('delivered','completed') AND legacy_readonly=0",
                                     'delivered_at DESC,updated_at DESC')
        for task in active + closed:
            texts = self.store._rows("SELECT text_content FROM v2_materials WHERE task_id=? AND text_content IS NOT NULL",
                                     (task['id'],))
            task['evidence_text'] = ' '.join([task['title'], *(item['text_content'] for item in texts)])
            task['orders'] = set(ORDER.findall(task['evidence_text'].upper()))
        incoming = set(ORDER.findall(text.upper()))
        if row['msg_type'] == 'merge_forward':
            return self._new_task(row, bundle)
        order_matches = [task for task in active + closed if incoming.intersection(task['orders'])]
        if len(order_matches) == 1 and incoming <= order_matches[0]['orders']:
            return self._related(row, order_matches[0], 'R3_order')
        if incoming and (closed or not active) and not order_matches:
            return self._new_task(row, bundle)
        title_hits = [task for task in closed if _closed_terms(text) & _closed_terms(task['title'])]
        named = _named(text, active)
        if len(title_hits) == 1 and not named and not incoming:
            return self._related(row, title_hits[0], 'R3_title')
        if len(named) == 1 and not title_hits and (not incoming or incoming <= named[0]['orders']):
            return self._related(row, named[0], 'R3')

        collecting = [task for task in active if task['status'] == 'collecting']
        if len(collecting) == 1 and stamp(row['sent_at']) <= stamp(collecting[0]['collect_until']):
            return self._add(row, collecting[0], 'R4', '唯一收集中任务')
        pure_supplement = (row['msg_type'] == 'image' and not substantive(text)) or ORDER.fullmatch(text)
        if len(active) == 1 and pure_supplement and active[0]['status'] in {
            'material_ready', 'material_partial', 'dispatched', 'running', 'waiting_user'
        }:
            previous = self.store._row('SELECT sent_at FROM v2_messages WHERE linked_task_id=? '
                                       'ORDER BY sent_at DESC LIMIT 1', (active[0]['id'],))
            anchor = active[0]['dispatched_at'] or (previous and previous['sent_at'])
            if anchor and timedelta(0) <= stamp(row['sent_at']) - stamp(anchor) <= timedelta(seconds=90):
                return self._add(row, active[0], 'R4', '短时间内的单号或截图补充')

        questions = [(task, question) for task in active for question in self._questions(task)]
        if len(questions) == 1 and NUMBERED_CHOICE.fullmatch(text.strip()):
            task, question = questions[0]
            if option_labels(json.loads(question['options_json'] or 'null')):
                return self._address_question(row, task, question, 'R5')
        matching = [(task, question) for task, question in questions if _answer_like(text, question)]
        if len(questions) > 1:
            matching = [(task, question) for task, question in matching if _option_hit(text, question)]
        if len(matching) == 1:
            task, question = matching[0]
            return self._answer(row, task, question, 'R5')

        recent = [task for task in closed if (at := task['delivered_at'] or task['updated_at']) and
                  timedelta(0) <= stamp(row['sent_at']) - stamp(at) <= timedelta(minutes=10)]
        if len(recent) == 1 and 0 < len(text) <= 80 and not incoming:
            task = recent[0]
            overlap = _closed_terms(text, 2) & _closed_terms(task['evidence_text'], 2)
            if (FOLLOWUP.search(text) and overlap) or EDIT_LAST_REPLY.search(text):
                return self._related(row, task, 'R8_recent')
            if not overlap and not NEW_REQUEST.search(text) and not ACTION.fullmatch(text):
                key = self._reply(row, 'disambiguation', f"这条是继续追问《{task['title']}》，还是新开一项任务？")
                self.store._insert('v2_feishu_disambiguations', dict(
                    message_id=mid, account=self.account, chat_id=self.chat, outbox_key=key,
                    candidates_json=canonical([task['id']]), created_at=self.clock().isoformat()))
                self.store._update('v2_messages', 'message_id', mid, dict(link_rule='R6', link_reason='pending_disambiguation'))
                return None

        if len(active) >= 2 or len(questions) >= 2:
            candidates = named if len(named) >= 2 else active
            names = '还是'.join(f"《{task['title']}》" for task in candidates)
            key = self._reply(row, 'disambiguation', f'这条补充是归入{names}？')
            self.store._insert('v2_feishu_disambiguations', dict(
                message_id=mid, account=self.account, chat_id=self.chat, outbox_key=key,
                candidates_json=canonical([task['id'] for task in candidates]), created_at=self.clock().isoformat(),
            ))
            self.store._update('v2_messages', 'message_id', mid,
                               dict(link_rule='R6', link_reason='pending_disambiguation'))
            return None

        return self._new_task(row, bundle)

    def _new_task(self, row, bundle):
        mid = row['message_id']
        try:
            routing = self._routing(bundle.items)
        except RunnerError as error:
            self._reject_workspace(row, str(error))
            return None
        name = self.config.get('display_name')
        if isinstance(name, str) and (name := name.strip()):
            routing['origin_channel_name'] = name
        task = self.store.open_or_get_task(
            title=bundle.title, title_source='feishu_material', workspace=routing['workspace'],
            workflow_id=routing['workflow_id'], owner=routing['owner'], owner_source=routing['owner_source'],
            entry_type='feishu', origin_chat_id=self.chat, origin_message_id=mid, origin_account=self.account,
        )
        self._bind(row, task, 'R7', '新飞书任务')
        if bundle.readiness == 'missing_critical' and not any(item['status'] == 'failed' for item in bundle.items):
            # 空泛起手语先进入台账，第一份实际材料到达时才固定 v1。
            self.store.db.execute('UPDATE v2_materials SET task_id=? WHERE message_id=?',
                                  (task['id'], mid))
            self._collect(task, row, bundle, routing)
        else:
            self._collect(task, row, self._add_bundle(task, mid), routing)
        return task['id']

    def _address_question(self, row, task, question, rule):
        value = row['text_plain']
        options = option_labels(json.loads(question['options_json'] or 'null'))
        route = json.loads(task['routing_json'])
        if options:
            if selection := NUMBERED_CHOICE.fullmatch(value.strip()):
                token = selection[1]
                if len(token) <= len(str(len(options))) and 1 <= (index := int(token)) <= len(options):
                    return self._answer(row, task, question, rule, options[index - 1])
                if not self._task_workspace_available(task, row):
                    return None
                self.store._task_feishu_reply(task, 'invalid_choice',
                    f'编号超出范围，请回复 1 到 {len(options)} 之间的编号。', row['message_id'])
                return self._bind(row, task, rule, '编号超出选项范围，保留待答问题')
            selected = [label for label in options if re.match(
                rf'^\s*{re.escape(label)}(?:[\s，,。！!]|$)', value)]
            if len(selected) == 1 and not _question_about_choice(value):
                return self._answer(row, task, question, rule)
        if (value and (options or _question_about_choice(value)) and route.get('chat_mode')
                and question['kind'] == 'decision'):
            return self._add(row, task, rule, '追问待确认事项', clarify_question=question)
        if rule == 'R1' or _answer_like(value, question):
            return self._answer(row, task, question, rule)
        return self._add(row, task, rule, '补充已关联任务')

    def _related(self, row, task, rule):
        questions = self._questions(task) if task['status'] not in TERMINAL_TASK_STATES else []
        if len(questions) == 1 and rule == 'R2':
            return self._address_question(row, task, questions[0], rule)
        if len(questions) == 1 and _answer_like(row['text_plain'], questions[0]):
            return self._answer(row, task, questions[0], rule)
        return self._add(row, task, rule, '补充已关联任务')
