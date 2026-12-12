"""使用隔离 Codex 线程索引和真实 WKWebView 验收子 Agent。"""
import argparse
import json
import os
from pathlib import Path
from types import SimpleNamespace

from wk_chat_ux_batch1 import FIRST_ID, SECOND_ID, acceptance, seed
from wk_chat_ux_batch2 import CATALOG, write_jsonl


def serve(sandbox):
    from test_direct_subagents import CHILD_A, CHILD_B, CHILD_FOREIGN, CHILD_MISMATCH, finish, row, seed_children

    from runner.server import App
    from runner.store import Store
    from runner.sync import device_identity
    from runner.util import RunnerError
    from runner.v2 import direct_chat

    root, cwd, primary = seed(sandbox)
    database = Path(os.environ['CODEX_HOME']) / 'state_5.sqlite'
    children = seed_children(database, primary.parent, cwd, root / 'Secondary-Project')
    # 下列两行分别复现历史中的 task_name 回执和结构化子线程活动项。
    lines = [json.loads(line) for line in primary.read_text().splitlines()]
    lines[-1:-1] = [
        row('response_item', type='function_call', namespace='collaboration', name='spawn_agent',
            call_id='qa-child-a', arguments='{"task_name":"alpha","message":"私有派工指令"}'),
        row('response_item', type='function_call_output', call_id='qa-child-a', output='{"task_name":"/root/alpha"}'),
        row('event_msg', type='item_completed',
            item={'type': 'SubAgentActivity', 'id': 'qa-child-b', 'kind': 'started',
                  'agent_thread_id': CHILD_B, 'agent_path': '/root/beta'}),
    ]
    write_jsonl(primary, lines)
    data = sandbox / 'runner-state'
    store = Store(data, device_identity(data, '隔离子 Agent 验收'), root)
    direct_chat.local_models = lambda *args, **kwargs: CATALOG
    app = App(store, None, SimpleNamespace(executable=None, cancel=None, stop=lambda: None), sandbox / 'ui')
    app.background = lambda execute: None
    app.execution_loop = lambda: None
    app.start_feishu_v2 = lambda: None

    get, post = app.v2_get, app.v2_post
    fail_once = False

    def receive_get(url, scope):
        nonlocal fail_once
        if url.path == '/api/v2/direct/subagents' and fail_once:
            fail_once = False
            raise RunnerError('隔离验证的临时读取错误')
        result = get(url, scope)
        if url.path == '/api/v2/direct/subagents' and result.get('child', {}).get('events'):
            result['child']['shortened'] = True
        return result

    def receive_post(path, body, scope):
        nonlocal fail_once
        if path == '/api/v2/qa/subagents-finish':
            finish(children)
            return {'updated': True}
        if path == '/api/v2/qa/subagents-fail-once':
            fail_once = True
            return {'updated': True}
        if path == '/api/v2/direct/send':
            raise RunnerError('此隔离验收禁止向模型发送消息')
        return post(path, body, scope)

    app.v2_get, app.v2_post = receive_get, receive_post
    try:
        print(json.dumps({'tickets': [app.auth.ticket() for _ in range(5)], 'cwd': str(cwd),
                          'firstID': FIRST_ID, 'secondID': SECOND_ID, 'nativeIDs': {
                              'alpha': CHILD_A, 'beta': CHILD_B, 'foreign': CHILD_FOREIGN,
                              'mismatch': CHILD_MISMATCH}}), flush=True)
        app.serve(port=0, execute=False)
    finally:
        store.db.close()


if __name__ == '__main__':
    cli = argparse.ArgumentParser()
    cli.add_argument('--serve', type=Path)
    cli.add_argument('--output', type=Path)
    args = cli.parse_args()
    if args.serve:
        serve(args.serve)
    elif args.output:
        acceptance(args.output.resolve(), ['subagents'], fixture_entry=__file__, test_script='wk_direct_subagents.js')
    else:
        cli.error('请指定 --output')
