"""对话轮次、附件和阶段确认的共享事务。"""
import base64
import binascii
import json
import mimetypes
from pathlib import Path

from ..util import RunnerError, atomic, canonical, digest, now, uid
from .feishu_materials import MaterialBundle
from .schema import TERMINAL_TASK_STATES
from .session_open import INLINE_IMAGE_TYPES

MAX_UPLOAD = 20 * 1024 * 1024


def upload(store, body):
    name = Path(body.get('name', '')).name
    raw = body.get('data')
    if not name or len(name) > 255 or any(ord(char) < 32 for char in name) or not isinstance(raw, str):
        raise RunnerError('附件名称或内容无效')
    try:
        content = base64.b64decode(raw, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise RunnerError('附件编码无效') from exc
    if not 0 < len(content) <= MAX_UPLOAD:
        raise RunnerError('单个附件须大于 0 且不超过 20 MB')
    mid = uid()
    directory = store.data_dir / 'materials' / 'app-uploads'
    suffix = Path(name).suffix.lower()
    path = directory / (mid + (suffix if suffix.isascii() and suffix[1:].isalnum() else ''))
    mime = mimetypes.guess_type(name)[0] or 'application/octet-stream'
    kind = 'image' if mime in INLINE_IMAGE_TYPES else 'file'
    atomic(path, content)
    with store._tx():
        store._insert('v2_materials', dict(
            id=mid, message_id='upload:' + mid, item_index=0, kind=kind, title=name,
            mime_type=mime, local_path=str(path), size_bytes=len(content), sha256=digest(content),
            status='ready', created_at=now()))
    return dict(id=mid, title=name, kind=kind, mime_type=mime, size_bytes=len(content))


def attachment_ids(body):
    ids = body.get('attachments', [])
    if (not isinstance(ids, list) or len(ids) > 12
            or any(not isinstance(item, str) or len(item) != 32 for item in ids)
            or len(set(ids)) != len(ids)):
        raise RunnerError('每条消息最多选择 12 个附件')
    return ids


def add_app_message(store, task, text, ids):
    task_id, mid, at = task['id'], 'app:' + uid(), now()
    store._insert('v2_messages', dict(
        message_id=mid, account='app', msg_type='text', sender_type='user', raw_json='{}',
        text_plain=text, sent_at=at, received_at=at, processed_at=at, linked_task_id=task_id, link_rule='app_chat'))
    if text:
        store._insert('v2_materials', dict(
            id=uid(), task_id=task_id, message_id=mid, item_index=0, kind='own_text',
            text_content=text, status='ready', created_at=at))
    for index, aid in enumerate(ids, 1):
        item = store.material_record(aid)
        if not item or item['task_id'] or item['message_id'] != 'upload:' + aid:
            raise RunnerError('附件无效或已经发送，请重新添加')
        store._update('v2_materials', 'id', aid, dict(task_id=task_id, message_id=mid, item_index=index))
    items = store._rows('SELECT * FROM v2_materials WHERE task_id=? ORDER BY created_at,item_index,id', (task_id,))
    version = task['latest_bundle_version'] + 1
    encoded = canonical(items)
    route = json.loads(task['routing_json'])
    store._insert('v2_material_bundles', dict(
        id=f'{task_id}-v{version}', task_id=task_id, version=version, summary=MaterialBundle(items, 'app').summary,
        readiness='ready', items_json=encoded, sha256=digest(encoded.encode()), created_at=at,
        source_account=task['origin_account'], desensitize_required=int(bool(route.get('desensitize_required')))))
    store._event(task_id, 'material_bundle_updated', '已保存对话消息', detail={'message_ids': [mid]})
    return mid, store._bump(task_id, latest_bundle_version=version, last_activity_source='App')


def reply(store, task, text, node_id=None, outbox_key=None):
    if text and text.strip():
        route = json.loads(task['routing_json'])
        store._insert('v2_chat_replies', dict(
            task_id=task['id'], node_id=node_id, round_no=route.get('round_no', 1),
            text=text.strip(), at=now(), outbox_key=outbox_key))


def option_labels(options):
    if isinstance(options, dict):
        options = options.get('options', list(options))
    labels = []
    for option in options if isinstance(options, list) else []:
        label = (option.get('label') or option.get('text') or option.get('value')
                 if isinstance(option, dict) else option)
        if isinstance(label, str) and label.strip():
            labels.append(label.strip())
    return labels


def begin_round(store, task, mid, *, answer_to=None, answer_text=None, owner=None, hinted=False,
                clarify_question=None):
    task_id = task['id']
    if store._uncertain(task_id):
        raise RunnerError('请先核查外部动作，再继续对话')
    if store._row("SELECT id FROM v2_nodes WHERE task_id=? AND status='running'", (task_id,)):
        raise RunnerError('当前轮还在运行，请等待完成或先停止')
    if task['result_summary'] is not None and task['status'] not in TERMINAL_TASK_STATES:
        raise RunnerError('当前回复正在发送，请等待飞书回执')
    route = json.loads(task['routing_json'])
    round_no = route.get('round_no', 1) + 1
    after = store._row('SELECT COALESCE(MAX(seq),0) AS seq FROM v2_nodes WHERE task_id=?', (task_id,))['seq']
    if not route.get('chat_mode'):
        from .routing import adaptive_route
        adaptive_route(route, 'auto', '', continuation=True)
        route['after_stage_seq'] = after
    if task['result_text'] and not store._row('SELECT id FROM v2_chat_replies WHERE task_id=?', (task_id,)):
        receipt = store._row("SELECT idempotency_key,created_at FROM v2_outbox WHERE task_id=? AND kind='result' "
                             "ORDER BY created_at DESC LIMIT 1", (task_id,))
        store._insert('v2_chat_replies', dict(
            task_id=task_id, round_no=round_no - 1, text=task['result_text'],
            at=(receipt or {}).get('created_at') or task['updated_at'],
            outbox_key=(receipt or {}).get('idempotency_key')))
    if not answer_to and task['status'] in {'completed', 'delivered'} and route.get('chat_mode') == 'requirements':
        # 完成后的自由追问维持同一主会话，并保留已确认的规格。
        route.update(chat_mode='direct')
    route.update(round_no=round_no, round_after_seq=after, round_message_id=mid, followup_hint=hinted)
    route['clarify_question_id'] = clarify_question and clarify_question['id']
    if clarify_question:
        route['clarify_bundle_version'] = task['latest_bundle_version']
    else:
        route.pop('clarify_bundle_version', None)
    if answer_to:
        route.update(answer_kind=answer_to['kind'], answer_text=answer_text)
    else:
        route.update(answer_kind=None, answer_text=None)
    route['answer_node_key'] = (store._node(answer_to['node_id'])['node_key']
                                if answer_to and answer_to['node_id'] else None)
    if owner and owner != task['owner']:
        from .workflows import handoff_config
        route['owner_handoff_config'] = handoff_config(json.loads(task['config_snapshot_json']), owner, store.workspace)
        route.update(owner=owner, owner_source='app_explicit', handoff_after_seq=after)
        store._event(task_id, 'owner_switched', '已转交本轮对话')
    return store._bump(
        task_id, routing_json=canonical(route), owner=route.get('owner', task['owner']),
        owner_source=route.get('owner_source', task['owner_source']), status='dispatched',
        status_detail='等待开始本轮回复', needs_user=0, needs_user_summary=None,
        result_summary=None, result_text=None, delivery_receipt_json=None)
