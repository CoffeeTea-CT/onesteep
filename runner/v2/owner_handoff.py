"""任务主会话实际读到的材料版本与对话位置。独立 Bot 使用自己的 Brief。"""
import json
from .adaptive_workflow import structured


def prepare_owner_input(store, ctx, node, resume):
    """在领取节点的事务内固定本次输入范围，运行期间到达的材料留给下一次。"""
    task_id = node['task_id']
    end = store._row(
        'SELECT (SELECT COALESCE(MAX(rowid),0) FROM v2_messages WHERE linked_task_id=?) AS message_rowid,'
        '(SELECT COALESCE(MAX(id),0) FROM v2_chat_replies WHERE task_id=?) AS reply_id', (task_id, task_id))
    if ctx.get('message_limit') is not None:
        end['message_rowid'] = ctx['message_limit']
    node['owner_cursor'] = dict(end, bundle_version=ctx['material']['version'], node_seq=node['seq'])
    if 'handoff_after_seq' not in ctx['routing']:
        return
    start = store._row(
        'SELECT * FROM v2_owner_cursors WHERE task_id=? AND actor=? AND session_id=? AND node_seq>?',
        (task_id, node['actor'], node['session_id'], ctx['routing'].get('after_node_seq', 0))) if resume else None
    previous = store._row('SELECT items_json FROM v2_material_bundles WHERE task_id=? AND version=?',
                          (task_id, start['bundle_version'])) if start else None
    if not previous:
        start = None
    known = {item['id']: item for item in json.loads(previous['items_json'])} if previous else {}
    items = [item for item in ctx['material']['items'] if known.get(item['id']) != item]
    messages = store._rows(
        'SELECT rowid,message_id,text_plain,sent_at FROM v2_messages '
        'WHERE linked_task_id=? AND rowid<=? ORDER BY sent_at,rowid',
        (task_id, end['message_rowid']))
    known_messages = {item['message_id'] for item in known.values()}
    added_messages = {item['message_id'] for item in items} - known_messages
    messages = [msg for msg in messages if not start or msg['rowid'] > start['message_rowid']
                or msg['message_id'] in added_messages]
    texts = {m['message_id']: m['text_plain'] for m in messages if m['text_plain']}
    replies = store._rows(
        'SELECT r.node_id,r.round_no,r.at,r.text,n.session_id,n.actor FROM v2_chat_replies r '
        'LEFT JOIN v2_nodes n ON n.id=r.node_id WHERE r.task_id=? AND r.id>? AND r.id<=? ORDER BY r.id',
        (task_id, start['reply_id'] if start else 0, end['reply_id']))
    replies = [row for row in replies if not start or
               (row['actor'], row['session_id']) != (node['actor'], node['session_id'])]
    current_mid = ctx['routing'].get('round_message_id') or (messages[-1]['message_id'] if messages else None)
    ctx['owner_input'] = {
        'incremental': bool(start),
        'items': items,
        'context': {
            '用户消息': [{'id': m['message_id'], '时间': m['sent_at'], '正文': m['text_plain'],
                      '本轮': m['message_id'] == current_mid} for m in messages],
            '材料': [item for item in items if not (item['kind'] in {'own_text', 'text'}
                     and item['text_content'] == texts.get(item['message_id']))],
            '历史回复': [{'轮次': r['round_no'], '时间': r['at'], '主 Agent': r['actor'], '正文': r['text']}
                     for r in replies],
            '已答问题': _answered_questions(store, node, start, messages, texts, replies,
                                       ctx['routing'].get('clarify_question_id')),
            '阶段产出': _stage_outputs(ctx['nodes'], node, start, replies),
        },
    }


def _answered_questions(store, node, start, messages, texts, replies, deferred_question):
    questions = store._rows(
        'SELECT q.node_id,q.prompt_text,q.answer_text,q.answer_message_id,n.seq,n.session_id,n.actor FROM v2_questions q '
        "LEFT JOIN v2_nodes n ON n.id=q.node_id WHERE q.task_id=? AND q.status='answered' "
        "AND q.id IS NOT ? ORDER BY q.rowid", (node['task_id'], deferred_question))
    answers = []
    message_ids = {m['message_id'] for m in messages}
    replies_by_node = {r['node_id']: r for r in replies}
    for q in questions:
        if start and q['answer_message_id'] not in message_ids and (q['seq'] or 0) <= start['node_seq']:
            continue
        # 飞书的“选 2”只在原题中有意义，接手者还需要实际选择的内容。
        raw = texts.get(q['answer_message_id'])
        if (start and q['seq'] and q['seq'] <= start['node_seq'] and raw == q['answer_text']
                and (q['actor'], q['session_id']) == (node['actor'], node['session_id'])):
            continue
        reply = replies_by_node.get(q['node_id'])
        answer = ({'问题所在回复轮次': reply['round_no']} if reply and reply['text'] == q['prompt_text']
                  else {'问题': q['prompt_text']})
        if raw is not None:
            answer['答复消息'] = q['answer_message_id']
        if raw != q['answer_text']:
            answer['答复'] = q['answer_text']
        answers.append(answer)
    return answers


def _stage_outputs(nodes, node, start, replies):
    stages = []
    replied_nodes = {r['node_id']: r['text'] for r in replies}
    for n in nodes:
        if (n['status'] != 'succeeded' or n['parent_node_id'] or
                (start and n['seq'] <= start['node_seq']) or
                n['external_call_id'] != 's4:' + n['node_key'] or not n['output_text']):
            continue
        if n['role'] == 'independent_plan' and node['node_key'] not in {'decide', 'specs', 'verify', 'deliver'}:
            continue
        if start and (n['actor'], n['session_id']) == (node['actor'], node['session_id']):
            continue
        output = n['output_text']
        if n['id'] in replied_nodes:
            # 用户看到的回复可能只是一句摘要，保留方案决定和取证结论中的结构化字段。
            data = structured(output)
            output = {k: data[k] for k in ('verdict', 'five_questions', 'baseline', 'divergences',
                                           'adoption_basis', 'final_plan') if k in data and
                      data[k] != replied_nodes[n['id']]}
        artifacts = json.loads(n['artifacts_json'] or '[]')
        if output or artifacts:
            stages.append({'阶段': n['node_key'], '产出': output, '附件': artifacts})
    return stages


def acknowledge_owner_input(store, node, session_id):
    cursor = node.get('owner_cursor')
    if cursor and session_id:
        store.db.execute(
            'INSERT INTO v2_owner_cursors(task_id,actor,session_id,node_seq,bundle_version,message_rowid,reply_id) '
            'VALUES(?,?,?,?,?,?,?) ON CONFLICT(task_id,actor,session_id) DO UPDATE SET '
            'node_seq=excluded.node_seq,bundle_version=excluded.bundle_version,'
            'message_rowid=excluded.message_rowid,reply_id=excluded.reply_id '
            'WHERE excluded.node_seq>=v2_owner_cursors.node_seq',
            (node['task_id'], node['actor'], session_id, cursor['node_seq'], cursor['bundle_version'],
             cursor['message_rowid'], cursor['reply_id']))
