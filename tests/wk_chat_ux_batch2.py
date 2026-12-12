"""第二批会话管理 WKWebView 验收使用原生格式的隔离历史。"""

import argparse
import base64
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import Event
from time import time
from types import SimpleNamespace
from urllib.parse import parse_qs
from uuid import UUID, uuid4

from wk_chat_ux_batch1 import FIRST_ID, SECOND_ID, acceptance, seed, turn


PIN_ID = '44444444-4444-4444-8444-444444444444'
OLD_ID = '55555555-5555-4555-8555-555555555555'
SAME_ID = '66666666-6666-4666-8666-666666666666'
MISSING_ID = '77777777-7777-4777-8777-777777777777'
OTHER_ID = '88888888-8888-4888-8888-888888888888'
TIMELINE_ID = '33333333-3333-4333-8333-333333333333'
ANCIENT = [str(UUID(int=0x92000000000040008000000000000000 + offset)) for offset in range(22)]
MODEL = {'available': True, 'default_model': 'fixture-model', 'default_effort': 'medium', 'fast_mode': False,
         'models': [{'id': 'fixture-model', 'label': '测试模型', 'efforts': ['medium'], 'default_effort': 'medium'}]}
CATALOG = {agent: MODEL for agent in ('codex', 'claude_code', 'dsh', 'antigravity')}
CATALOG['claude_code'] = dict(MODEL, models=[dict(MODEL['models'][0], label='Claude Code · Claude Sonnet 5.5')])


def write_jsonl(path, rows, *, append=False):
    with path.open('a' if append else 'w', encoding='utf-8') as file:
        file.writelines(json.dumps(row, ensure_ascii=False) + '\n' for row in rows)


def claude_history(path, cwd, answer):
    write_jsonl(path, [
        dict(type='user', cwd=str(cwd), customTitle='同名来源对话',
             message={'content': 'Claude 独有问题。'}),
        dict(type='assistant', message={'model': 'fixture-model', 'content': answer}),
    ])


def timeline_history(sandbox, cwd):
    picture = cwd / '侧栏截图.png'
    picture.write_bytes((sandbox / 'ui/app-icon.png').read_bytes())
    inline = 'data:image/png;base64,' + base64.b64encode(picture.read_bytes()).decode()
    rows = [dict(type='event_msg', payload=dict(type='task_started', turn_id=TIMELINE_ID))]

    def input_message(number, text, attach=False):
        body = (f'# Files mentioned by the user:\n\n## 侧栏截图.png: {picture}\nImage attachment: true\n'
                f'\n## My request:\n{text}' if attach else text)
        blocks = [dict(type='input_text', text=body)]
        echo = [dict(type='text', text=body)]
        if attach:
            blocks += [dict(type='input_text', text=f'<image name=[Image #1] path="{picture}">'),
                       dict(type='input_image', image_url=inline), dict(type='input_text', text='</image>')]
            echo.append(dict(type='local_image', path=str(picture)))
        rows.extend([
            dict(type='response_item', payload=dict(type='message', role='user', id='msg-' + number, content=blocks,
                 internal_chat_message_metadata_passthrough=dict(turn_id=TIMELINE_ID, content_item_kinds=['user.text']))),
            dict(type='event_msg', payload=dict(type='item_completed', turn_id=TIMELINE_ID,
                 item=dict(type='UserMessage', id='input-' + number, client_id=number, content=echo))),
        ])

    def assistant(number, text, phase):
        rows.append(dict(type='response_item', payload=dict(type='message', role='assistant', id='answer-' + number,
                    phase=phase, content=[dict(type='output_text', text=text)])))

    input_message('1', '把这张图里的侧栏整理一下。', True)
    assistant('1', '我先核对侧栏里的置顶会话。', 'commentary')
    input_message('2', '改名也要同步。')
    assistant('2', '已经读回了原生会话的新标题。', 'commentary')
    input_message('3', '再看一下我重新发的这张图。', True)
    assistant('3', '两张附件分别属于首条消息和最后一次追问。', 'final_answer')
    rows.append(dict(type='event_msg', payload=dict(type='task_complete', turn_id=TIMELINE_ID)))
    return rows


def seed_library(sandbox):
    root, cwd, primary = seed(sandbox)
    logs = primary.parent
    cosmos = Path(os.environ['HOME']) / '.claude' / 'projects' / re.sub(r'[^A-Za-z0-9-]', '-', str(cwd))
    cosmos.mkdir(parents=True)
    claude = cosmos / f'{SAME_ID}.jsonl'
    claude_history(claude, cwd, 'Claude 唯一材料。请保留这句 @Claude Code，不要触发搭档。')
    lookup = {'codex': logs / f'{SAME_ID}.jsonl', 'claude_code': claude}
    now_ms = int(time() * 1000)
    os.utime(claude, ((now_ms - 3000) / 1000,) * 2)
    db = logs.parent / 'state_5.sqlite'

    with closing(sqlite3.connect(db)) as connection, connection:
        for offset, identifier in enumerate((FIRST_ID, SECOND_ID)):
            connection.execute('UPDATE threads SET updated_at_ms=? WHERE id=?', (now_ms - offset, identifier))
        rows = [
            (TIMELINE_ID, '侧栏联调的消息顺序', cwd, now_ms - 9, timeline_history(sandbox, cwd)),
            (PIN_ID, '用于置顶的会话', cwd, now_ms + 1,
             turn('置顶原始问题。', '置顶原始回复。')),
            (SAME_ID, '同名来源对话', cwd, now_ms - 3000,
             turn('Codex 独有问题。', 'Codex 唯一材料。请核对退货样本。')),
            (OLD_ID, '早期仓储讨论', cwd, 1,
             turn('讨论物流补录流程。', '早期历史里确认了鹭港退件专线，编号内只出现一次。')),
            (MISSING_ID, '正文暂未下载', cwd, now_ms - 2, None),
            (OTHER_ID, '其他工作区隔离', root / 'Secondary-Project', now_ms - 5,
             turn('另一区测试问题。', '其他区的鹭港退件专线必须对 PM 搜索不可见。')),
        ]
        for offset in range(68):
            identifier = str(UUID(int=0x91000000000040008000000000000000 + offset))
            rows.append((identifier, f'最近会话补足样本 {offset + 1:02}', cwd, now_ms - (4000 + offset),
                         turn('常规话题。', '常规回复。')))
        for offset, identifier in enumerate(ANCIENT):
            rows.append((identifier, f'较早的创作会话 {offset + 1:02}', root / 'Creative-Project', 200 - offset,
                         turn('早期写作的独立关键词：旧草稿回访。', '早期写作内容。')))
        for identifier, title, directory, timestamp, transcript in rows:
            path = logs / f'{identifier}.jsonl'
            if transcript:
                write_jsonl(path, transcript)
            connection.execute('INSERT INTO threads VALUES (?,?,?,?,?,?,?)',
                               (identifier, str(directory), 0, 'vscode', title, timestamp, str(path)))
    return root, cwd, db, logs, lookup


def serve(sandbox):
    from runner.server import App
    from runner.store import Store
    from runner.sync import device_identity
    from runner.util import RunnerError
    from runner.v2 import direct_chat

    root, cwd, db, logs, lookup = seed_library(sandbox)
    data = sandbox / 'runner-state'
    store = Store(data, device_identity(data, '隔离会话管理验收'), root)
    # 保留真实的校验、事件、状态与权限链，只有模型目录和 Agent 执行替换成夹具。
    direct_chat.local_models = lambda *args, **kwargs: CATALOG
    app = App(store, None, SimpleNamespace(executable=None, cancel=None, stop=lambda: None), sandbox / 'ui')
    app.background = lambda execute: None
    app.execution_loop = lambda: None
    app.start_feishu_v2 = lambda: None
    metrics = {'accepted': [], 'model_jobs': [], 'model_cwd': {}, 'uploads': [], 'partners': [], 'projects': []}

    def simulate(job):
        job['qa_wake'] = Event()
        metrics['model_jobs'].append(job['id'])
        metrics['model_cwd'][job['id']] = str(job['cwd'])
        if not job['thread_id'] and job['agent'] == 'codex':
            identifier = str(uuid4())
            path = logs / f'{identifier}.jsonl'
            path.touch()
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.execute('INSERT INTO threads VALUES (?,?,?,?,?,?,?)',
                                   (identifier, str(job['cwd']), 0, 'vscode', job['text'], int(time() * 1000), str(path)))
            app.direct._bind(job, identifier)
        else:
            app.direct._bind(job, job['thread_id'])
        app.direct._emit(job, 'started')
        while not job['qa_wake'].wait(0.1):
            if app.stop_event.is_set() or job['cancel'].is_set():
                return
        reply = job['qa_reply']
        if job['agent'] == 'codex' and job['thread_id']:
            transcript = logs / f"{job['thread_id']}.jsonl"
            write_jsonl(transcript, turn(job['qa_text'], reply), append=True)
        app.direct._emit(job, 'reply', text=reply)

    def reject_partner(job):
        metrics['partners'].append(job['id'])
        raise RunnerError('隔离验收禁止委派任何 Agent')

    app.direct._run_codex = app.direct._run_claude = app.direct._run_dsh = app.direct._run_agy = simulate
    app.direct._collect_partners = reject_partner
    get = app.v2_get
    post = app.v2_post

    def receive_get(url, scope):
        if url.path == '/api/v2/models':
            return CATALOG
        if url.path in ('/api/v2/direct/context-usage', '/api/v2/direct/goal'):
            return {'supported': False}
        if url.path == '/api/v2/qa/metrics':
            return metrics
        if url.path == '/api/v2/direct/project-threads':
            query = parse_qs(url.query)
            metrics['projects'].append({key: query[key][0] for key in ('workspace', 'agent', 'cursor') if key in query})
        if url.path == '/api/v2/qa/native-title':
            lines = lookup['claude_code'].read_bytes().splitlines(keepends=True)
            records = [json.loads(line) for line in lines]
            messages = b''.join(line for line, record in zip(lines, records) if record.get('type') != 'custom-title')
            return {'title': next(row['customTitle'] for row in reversed(records) if row.get('customTitle')),
                    'messages': sha256(messages).hexdigest()}
        if url.path == '/api/v2/qa/events':
            return [{key: event.get(key) for key in ('run_id', 'kind', 'cursor')} for event in app.direct.events_since(0)]
        if url.path == '/api/v2/qa/raw-pin':
            with closing(sqlite3.connect(db)) as connection:
                row = connection.execute('SELECT title, archived FROM threads WHERE id=?', (PIN_ID,)).fetchone()
            return {'title': row[0], 'archived': row[1], 'transcript': sha256((logs / f'{PIN_ID}.jsonl').read_bytes()).hexdigest()}
        return get(url, scope)

    def receive_post(path, body, scope):
        if path == '/api/v2/qa/external-title':
            write_jsonl(lookup['claude_code'], [dict(type='custom-title', sessionId=SAME_ID, customTitle=body['title'])],
                        append=True)
            return {'changed': True}
        if path == '/api/v2/qa/age-pinned':
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.execute('UPDATE threads SET updated_at_ms=2 WHERE id=?', (PIN_ID,))
            return {'changed': True}
        if path == '/api/v2/qa/rewrite-source':
            claude_history(lookup['claude_code'], cwd, 'Claude 的源原文已经替换。')
            return {'changed': True}
        if path == '/api/v2/qa/append-first':
            write_jsonl(logs / f'{FIRST_ID}.jsonl', turn('外部历史改动。', '新的独立历史。'), append=True)
            return {'added': True}
        if path == '/api/v2/qa/job-status':
            run = body.get('run_id')
            action = body.get('action')
            with app.direct.lock:
                job = app.direct.jobs.get(run)
                if not job or 'qa_wake' not in job:
                    raise RunnerError('隔离模型尚未收到对应运行')
                if action == 'pending':
                    job['pending_question'] = {'request_id': 'qa-question', 'questions': ['是否接受夹具选项？']}
                elif action == 'resolved':
                    job['pending_question'] = None
                elif action == 'finish':
                    job['qa_text'] = next(row['body']['text'] for row in metrics['accepted'] if row['run_id'] == run)
                    job['qa_reply'] = body.get('reply') or '测试模型已经完成。'
                    job['qa_wake'].set()
                elif action == 'usage':
                    app.direct._set_context_usage(job, body['usage'])
                else:
                    raise RunnerError('未知夹具状态')
            if action in ('pending', 'resolved'):
                app.direct._emit(job, 'question' if action == 'pending' else 'question_resolved')
            return {'updated': True}
        if path == '/api/v2/direct/codex-fast-mode':
            enabled = body.get('fast_mode')
            if type(enabled) is not bool:
                raise RunnerError('请提供布尔类型的 fast_mode')
            CATALOG['codex']['fast_mode'] = enabled
            CATALOG['codex']['service_tier'] = 'priority' if enabled else None
            return {'fast_mode': enabled, 'service_tier': CATALOG['codex']['service_tier']}
        if path in ('/api/v2/direct/open-origin', '/api/v2/direct/open-codex', '/api/v2/files/open'):
            raise RunnerError('隔离验收禁止唤起本机外部应用')
        result = post(path, body, scope)
        if path == '/api/v2/direct/send':
            metrics['accepted'].append({'run_id': result['run_id'], 'body': body})
        elif path == '/api/v2/attachments':
            metrics['uploads'].append({'id': result['id'], 'body': body})
        return result

    app.v2_get, app.v2_post = receive_get, receive_post
    try:
        print(json.dumps({'tickets': [app.auth.ticket() for _ in range(5)], 'cwd': str(cwd),
                          'firstID': FIRST_ID, 'secondID': SECOND_ID, 'nativeIDs': {
                              'pin': PIN_ID, 'old': OLD_ID, 'same': SAME_ID, 'missing': MISSING_ID, 'other': OTHER_ID,
                              'timeline': TIMELINE_ID, 'ancient': ANCIENT[0]}}),
              flush=True)
        app.serve(port=0, execute=False)
    finally:
        store.db.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--serve', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--cases', default='projects,sidebar-refresh,new-chat,search-scope,10,rename,timeline,11,12,13,14,15,composer-refresh,sidebar-drag-reopen,project-reopen')
    args = parser.parse_args()
    if args.serve:
        serve(args.serve)
    elif args.output:
        acceptance(args.output.resolve(), args.cases.split(','), fixture_entry=__file__, test_script='wk_chat_ux_batch2.js')
    else:
        parser.error('请指定 --output')
