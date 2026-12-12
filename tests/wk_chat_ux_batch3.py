"""用隔离模型网关、原生会话和真实 Runner 验收高级对话操作。"""

import argparse
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

from wk_chat_ux_batch1 import FIRST_ID, SECOND_ID, acceptance, seed, turn
from wk_chat_ux_batch2 import CATALOG, write_jsonl


CODEX = Path('/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex')
QA_TURN = 'a1111111-1111-4111-8111-111111111111'
QA_PATCH = '\n'.join(['diff --git a/qa-review.txt b/qa-review.txt', '--- a/qa-review.txt', '+++ b/qa-review.txt',
                       '@@ -1,3 +1,3 @@', '-仓库旧口径', '+仓库初审口径', ' 中间原话', '-末尾旧说明', '+替换后末尾说明'])


class Model(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get('content-length', 0)))
        self.server.requests += 1
        answer = '隔离原生回复。'
        item = {'type': 'message', 'id': 'msg_' + uuid4().hex, 'role': 'assistant', 'status': 'completed',
                'content': [{'type': 'output_text', 'text': answer, 'annotations': []}]}
        response = {'id': 'resp_' + uuid4().hex, 'object': 'response', 'created_at': 1, 'status': 'completed',
                    'model': 'gpt-5.4', 'output': [item],
                    'usage': {'input_tokens': 8, 'output_tokens': 4, 'total_tokens': 12}}
        frames = [
            {'type': 'response.created', 'response': {**response, 'status': 'in_progress', 'output': []}},
            {'type': 'response.output_item.added', 'output_index': 0, 'item': {**item, 'status': 'in_progress', 'content': []}},
            {'type': 'response.output_text.delta', 'output_index': 0, 'content_index': 0,
             'item_id': item['id'], 'delta': answer},
            {'type': 'response.output_item.done', 'output_index': 0, 'item': item},
            {'type': 'response.completed', 'response': response},
        ]
        output = ''.join(f"event: {frame['type']}\ndata: {json.dumps(frame)}\n\n" for frame in frames).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(output)))
        self.end_headers()
        self.wfile.write(output)


@contextmanager
def model_gateway(needed):
    if not needed:
        yield None
        return
    with ThreadingHTTPServer(('127.0.0.1', 0), Model) as model:
        model.requests = 0
        worker = Thread(target=model.serve_forever, daemon=True)
        worker.start()
        try:
            yield model
        finally:
            model.shutdown()
            worker.join(3)


def seed_original_fork(codex, cwd, model):
    from runner.codex_appserver import CodexAppServer

    env = dict(os.environ, OTEL_SDK_DISABLED='true')
    config = Path(env['CODEX_HOME']) / 'config.toml'
    config.write_text('model="gpt-5.4"\nmodel_provider="fixture"\n[model_providers.fixture]\n'
                      f'name="Fixture"\nbase_url="http://127.0.0.1:{model.server_port}/v1"\n'
                      'wire_api="responses"\nsupports_websockets=false\n', encoding='utf-8')
    with CodexAppServer(str(codex), cwd, None, env=env) as server:
        direct = server.request('thread/start', dict(cwd=str(cwd), sandbox='read-only', approvalPolicy='never'))['thread']
        source = direct['id']
        ids = []
        for prompt in ('选中轮的继承标记 INCLUDED_MARKER', '后一轮不继承标记 EXCLUDED_MARKER'):
            target = server.request('turn/start', {'threadId': source, 'input': [{'type': 'text', 'text': prompt}]})['turn']['id']
            until = monotonic() + 20
            while monotonic() < until:
                fresh = server.request('thread/read', {'threadId': source, 'includeTurns': True})['thread']
                received = next((item for item in fresh['turns'] if item['id'] == target), None)
                if received and received['status'] in ('completed', 'failed', 'interrupted'):
                    break
                sleep(.15)
            if not received or received['status'] != 'completed':
                raise RuntimeError('真实 Codex 未在回环模拟网关完成夹具轮次')
            ids.append(target)
    if model.requests != 2:
        raise RuntimeError('创建原生夹具会话须只请求本机模型两次')
    return {'fork': source, 'firstTurn': ids[0], 'secondTurn': ids[1]}


def serve(sandbox, cases, codex):
    from runner.server import App
    from runner.store import Store
    from runner.sync import device_identity
    from runner.util import RunnerError
    from runner.v2 import direct_chat

    root, cwd, primary = seed(sandbox, seed_history='18' not in cases)
    (cwd / 'qa-review.txt').write_text('仓库旧口径\n中间原话\n末尾旧说明\n', encoding='utf-8')
    (cwd / 'qa-other-window.md').write_text('另一窗口独立保存前。\n', encoding='utf-8')
    data = sandbox / 'runner-state'
    store = Store(data, device_identity(data, '隔离高级会话验收'), root)
    direct_chat.local_models = lambda *args, **kwargs: CATALOG
    state = {'accepted': [], 'wire': [], 'partners': [], 'forks': []}
    aside_waiting = Event()
    aside_release = Event()

    with model_gateway('18' in cases) as model:
        native_ids = seed_original_fork(codex, cwd, model) if model else {}
        app = App(store, None, SimpleNamespace(executable=str(codex), stop=lambda: None), sandbox / 'ui')
        app.background = lambda execute: None
        app.execution_loop = lambda: None
        app.start_feishu_v2 = lambda: None

        def simulate(job):
            job['qa_wake'] = Event()
            job['question_turn_id'] = job['turn_id'] = QA_TURN
            # 旁问创建独立会话 ID。仿真使用真实 Runner 的活动映射与事件传送。
            native = job['thread_id'] or str(uuid4())
            if job.get('aside') and not job['thread_id']:
                child_log = primary.parent / f'{native}.jsonl'
                child_log.touch()
                index = primary.parent.parent / 'state_5.sqlite'
                with closing(sqlite3.connect(index)) as connection, connection:
                    connection.execute('INSERT INTO threads VALUES(?,?,?,?,?,?,?)',
                                       (native, str(job['cwd']), 0, 'vscode', '隔离旁问会话', 3, str(child_log)))
            app.direct._bind(job, native)
            app.direct._emit(job, 'started')
            while not job['qa_wake'].wait(.1):
                if app.stop_event.is_set() or job['cancel'].is_set():
                    return
            reply = job['qa_reply']
            app.direct.questions.close(job, cancel=False)
            body = next(row['body'] for row in state['accepted'] if row['run_id'] == job['id'])
            if native in (FIRST_ID, SECOND_ID) or job.get('aside'):
                write_jsonl(primary.parent / f'{native}.jsonl', turn(body['text'], reply), append=True)
            app.direct._emit(job, 'reply', text=reply)

        def reject_partner(job):
            state['partners'].append(job['id'])
            raise RunnerError('隔离验收禁止委派其他 Agent')

        app.direct._run_codex = app.direct._run_claude = app.direct._run_dsh = app.direct._run_agy = simulate
        app.direct._collect_partners = reject_partner
        get = app.v2_get
        post = app.v2_post

        def receive_get(url, scope):
            if url.path == '/api/v2/models':
                result = {key: value.copy() for key, value in CATALOG.items()}
                # 功能位若由真实模型接口附加，按当前正式能力入口读回，而非自行臆造。
                direct_caps = getattr(app.direct, 'capabilities', None)
                if callable(direct_caps):
                    result.update(direct_caps())
                return result
            if url.path in ('/api/v2/direct/context-usage', '/api/v2/direct/goal'):
                return {'supported': False}
            if url.path == '/api/v2/qa/state':
                return {**state, 'model_requests': model.requests if model else 0}
            if url.path == '/api/v2/qa/events':
                return app.direct.events_since(0)
            return get(url, scope)

        def receive_post(path, body, scope):
            if path == '/api/v2/qa/release-aside':
                aside_release.set()
                return {'waiting': aside_waiting.is_set()}
            if path == '/api/v2/qa/run':
                with app.direct.lock:
                    job = app.direct.jobs.get(body.get('run_id'))
                    if not job or 'qa_wake' not in job:
                        raise RunnerError('隔离 Agent 尚未收到本次运行')
                action = body.get('action')
                if action == 'question':
                    details = {'threadId': job['thread_id'], 'turnId': QA_TURN, 'itemId': 'qa-question-item',
                               'isBlocking': bool(body.get('blocking')),
                               'questions': [
                                   {'id': 'pick', 'header': '选择校验', 'question': '需要检查哪个样本？',
                                    'options': [{'label': '样本甲', 'description': '基于入库记录'}, {'label': '样本乙'}]},
                                   {'id': 'more', 'header': '补充说明', 'question': '补充本次核对条件。', 'isOther': True},
                               ]}
                    def respond(wire):
                        state['wire'].append({'run_id': job['id'], 'turn_id': QA_TURN, 'value': wire})
                    app.direct.questions.offer(job, 'item/tool/requestUserInput', details, 'qa-' + uuid4().hex, respond)
                    pending = job.get('pending_question', {})
                    return {'run_id': job['id'], 'thread_id': job['thread_id'], 'turn_id': QA_TURN,
                            'request_id': pending.get('request_id')}
                if action == 'delta':
                    app.direct._emit(job, 'delta', text='等待答复期间仍然生成的内容。')
                elif action == 'review':
                    from runner.v2.turn_review import CodexTurnDiff

                    (cwd / 'qa-review.txt').write_text('仓库初审口径\n中间原话\n替换后末尾说明\n', encoding='utf-8')
                    collector = CodexTurnDiff()
                    collector.observe(job['thread_id'], {'threadId': job['thread_id'], 'turnId': QA_TURN, 'diff': QA_PATCH})
                    collector.observe(job['thread_id'], {'threadId': str(uuid4()), 'turnId': QA_TURN, 'diff': '不属于本会话'})
                    job['review_changes'] = collector.changes(app.direct, job, {
                        'thread_id': job['thread_id'], 'turn_id': QA_TURN, 'status': 'completed'})
                    app.direct._emit(job, 'file_updated', path=str(cwd / 'qa-review.txt'), scope=job['window_scope'])
                    app.direct._emit(job, 'step', step={'id': 'qa-path-only', 'label': '已保存',
                        'detail': '仅提供路径的原生事件', 'writes': [str(cwd / 'qa-other-window.md')]}, running=False)
                elif action == 'finish':
                    job['qa_reply'] = body.get('reply') or '隔离 Agent 正常结束。'
                    job['qa_wake'].set()
                else:
                    raise RunnerError('未知隔离测试动作')
                return {'updated': True}
            if path == '/api/v2/qa/other-window-save':
                (cwd / 'qa-other-window.md').write_text('另一窗口正在并行保存的内容。\n', encoding='utf-8')
                if body.get('same_file'):
                    (cwd / 'qa-review.txt').write_text('另一窗口对同一文件追加的内容。\n', encoding='utf-8')
                return {'saved': True}
            if path in ('/api/v2/direct/open-origin', '/api/v2/direct/open-codex', '/api/v2/files/open'):
                raise RunnerError('隔离验收禁止唤起其他应用')
            result = post(path, body, scope)
            key = {'/api/v2/direct/send': 'accepted', '/api/v2/direct/fork': 'forks'}.get(path)
            if key:
                state[key].append({**result, 'body': body, 'scope': scope})
            if path == '/api/v2/direct/send' and body.get('aside_parent') and not body.get('thread_id') and not aside_waiting.is_set():
                aside_waiting.set()
                if not aside_release.wait(10):
                    raise RunnerError('隔离验收未释放首轮旁问回执')
            return result

        app.v2_get, app.v2_post = receive_get, receive_post
        try:
            print(json.dumps({'tickets': [app.auth.ticket() for _ in range(5)], 'cwd': str(cwd),
                              'firstID': FIRST_ID, 'secondID': SECOND_ID, 'nativeIDs': native_ids}), flush=True)
            app.serve(port=0, execute=False)
        finally:
            store.db.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--serve', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--codex', type=Path, default=CODEX)
    parser.add_argument('--cases', default='16,17,18,19')
    args = parser.parse_args()
    cases = args.cases.split(',')
    if args.serve:
        serve(args.serve, cases, args.codex)
    elif args.output:
        # 真实 Codex 自己创建和迁移 SQLite。另三个用例独立使用人工原生格式的会话样本。
        groups = [[case for case in cases if case != '18'], [case for case in cases if case == '18']]
        failures = 0
        for group in groups:
            if group:
                try:
                    acceptance(args.output.resolve(), group, fixture_entry=__file__, test_script='wk_chat_ux_batch3.js',
                               serve_options=('--cases', ','.join(group), '--codex', str(args.codex)))
                except SystemExit as result:
                    failures += int(bool(result.code))
        if failures:
            raise SystemExit(1)
    else:
        parser.error('请指定 --output')
