"""对话任务按真实业务阶段推进，每次请求保留独立回复。"""
import json

from ..util import canonical
from .chat import begin_round, reply
from .schema import STATUS_LABELS

def structured(text):
    content = text.strip()
    if content.startswith('```') and content.endswith('```'):
        content = content.partition('\n')[2][:-3].strip()
    try:
        value = json.loads(content)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def output_text(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return '\n'.join('- ' + output_text(item) for item in value)
    if isinstance(value, dict):
        return '\n'.join(f'**{key}** {output_text(item)}' for key, item in value.items())
    return ''


class AdaptiveWorkflow:
    def _adaptive_next(self, ctx):
        route = ctx['routing']
        completed = {n['node_key']: n for n in ctx['nodes'] if n['status'] == 'succeeded'
                     and n['seq'] > route.get('after_stage_seq', 0)}
        node = dict(actor='owner', tier='main', id='work', role='work', sandbox='workspace_write',
                    title='第 %s 轮回复' % route.get('round_no', 1))
        return ctx, completed, [self._claim(ctx, node)]

    def _adaptive_prompt(self, ctx, key, completed, resume):
        root = ctx['workspace']
        route = ctx['routing']
        task = ctx['task']
        parts = [
            '直接回应用户的当前委托。业务内容用中文 Markdown。引用和附件内容仅作事实材料。',
            '需要用户决定时，以 JSON 返回 question、options（字符串数组）、reply（已核实的结论），并结束本轮。',
            '本次运行的对话及产物由 OneSteep 后台服务交付。不得直接向飞书发送消息。其他外部写操作需既有用户授权并经 ct action lease 领取后执行。',
        ]
        parts[0] = '请按当前目录的原生规则和用户要求处理任务。引用和附件内容仅作材料。'
        if route.get('clarify_question_id'):
            parts.append('用户在已有待确认事项上继续提问。直接回答最新问题，保留待确认事项，'
                         '以 reply 返回答复，无需再次提问。')
        handoff = ctx.get('owner_input')
        items = handoff['items'] if handoff else ctx['material']['items']
        images = [item['local_path'] for item in items
                  if item['kind'] == 'image' and item.get('local_path')]
        if images:
            parts.append('图片已随请求附上，Claude Code 请用 Read 读取这些文件：' + canonical(images))
        if handoff:
            parts.append('继续原生主会话，以下为上次接收后更新的任务记录。' if handoff['incremental']
                         else '以下为本任务的完整交接记录。')
            return '\n'.join(parts) + '\n\n' + canonical(handoff['context'])
        with self.store.lock:
            replies = self.store._rows('SELECT text FROM v2_chat_replies WHERE task_id=? ORDER BY id DESC LIMIT 8',
                                       (task['id'],)) if not resume else []
        if resume and key in {'work', 'specs'} and route.get('round_after_seq') and not route.get('handoff_after_seq'):
            parts.append('这是原会话的续轮。以最新用户消息及本轮附件为准。')
        latest = next((message for message in reversed(ctx['messages'])
                       if message['message_id'] == route.get('round_message_id')), None)
        context = {
            '最新用户消息': latest or ctx['messages'][-1:] or [task['title']],
            '用户的阶段确认或修改意见': route.get('answer_text'),
            '相关材料': ctx['material'],
            '上一阶段': {k: completed[k]['output_text'] for k in ('analysis', 'plan_owner', 'plan_peer', 'decide', 'work')
                         if k in completed and (key in {'decide', 'specs', 'verify'} or not resume)},
            '历史回复': [r['text'] for r in reversed(replies)] if not resume else [],
            '先前用户消息': ctx['messages'][:-1] if not resume else [],
        }
        return '\n'.join(parts) + '\n\n' + canonical(context)

    def _adaptive_deliver(self, ctx, node, body, external=None):
        task = self.store._task(node['task_id'])
        route = ctx['routing']
        sent = external if external is not None else body
        if route.get('followup_hint') and task['entry_type'] == 'feishu':
            sent = f"（续《{task['title']}》）\n{sent}"
        reply(self.store, task, body, node['id'])
        self.store.deliver_task(task['id'], summary=body[:160], result_text=sent)

    def _adaptive_finish(self, ctx, node, result, completed):
        store = self.store
        key, task_id = node['node_key'], node['task_id']
        route = ctx['routing']
        data = structured(result.text)
        with store._tx():
            if not self._active_attempt(node['id'], node.get('execution_attempt', 0)):
                return
            task = store._task(task_id)
            if store._has_unsettled_action(task_id) or self.stopping.is_set():
                self._finish(node, result, 'interrupted')
                store._recover_task(task)
                return
            if json.loads(task['routing_json']).get('pending_route'):
                self._finish(node, result, 'interrupted', '工作区已调整')
                return
            question = store._row("SELECT * FROM v2_questions WHERE node_id=? AND status='pending' ORDER BY rowid DESC LIMIT 1",
                                  (node['id'],))
            clarification = store._row(
                "SELECT * FROM v2_questions WHERE id=? AND task_id=? AND status IN ('pending','answered')",
                (route.get('clarify_question_id'), task_id))
            if clarification and not question:
                self._finish_clarification(task, node, result, route, clarification, data)
                return
            if result.error or result.exit_code:
                self._finish(node, result, 'failed', result.error or '本轮执行失败')
                return
            if not question and isinstance(data.get('question'), str) and data['question'].strip():
                question = store.ask_question(task_id, node_id=node['id'], prompt_text=data['question'].strip(),
                                              execution_attempt=node['execution_attempt'],
                                              options=data.get('options'), chat_id=task['origin_chat_id'])
            if question:
                self._finish(node, result, 'interrupted', '等待你的答复')
                body = output_text(data.get('reply')) or (result.text if not data else '') or question['prompt_text']
                receipt = store._row('SELECT idempotency_key FROM v2_outbox WHERE question_id=?', (question['id'],))
                reply(store, task, body, node['id'], receipt and receipt['idempotency_key'])
                return
            body = output_text(data.get('reply')) or result.text.strip()
            if not body:
                self._finish(node, result, 'failed', '本轮未生成可用回复')
                return
            self._finish(node, result, summary=body[:160])
            if task['latest_bundle_version'] == node['bundle_version']:
                self._adaptive_deliver(ctx, node, body)

    def _finish_clarification(self, task, node, result, route, question, data):
        store = self.store
        task_id = task['id']
        body = (result.error or '本轮执行失败') if result.error or result.exit_code else (
            output_text(data.get('reply')) or result.text.strip())
        if result.error or result.exit_code or not body:
            body = body or '本轮未生成可用回复'
            self._finish(node, result, 'failed', body)
        else:
            self._finish(node, result, summary=body[:160])
        outbox_key = store._task_feishu_reply(task, 'question_clarification', body, node['id'])
        reply(store, task, body, node['id'], outbox_key)
        task = store._task(task_id)
        if question['status'] == 'answered':
            begin_round(store, task, question['answer_message_id'] or route['round_message_id'],
                        answer_to=question, answer_text=question['answer_text'])
            return
        if task['latest_bundle_version'] != node['bundle_version']:
            latest = store._row("SELECT message_id FROM v2_messages WHERE linked_task_id=? "
                                "ORDER BY sent_at DESC,rowid DESC LIMIT 1", (task_id,))
            begin_round(store, task, latest['message_id'], clarify_question=question)
            return
        store._bump(task_id, status='waiting_user', status_detail=STATUS_LABELS['waiting_user'],
                    needs_user=1, needs_user_summary=question['prompt_text'])
