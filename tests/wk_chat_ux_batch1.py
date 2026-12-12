"""在隔离 Runner 和真实 WKWebView 上验收直接对话交互。"""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import select
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.request import Request, urlopen


APP = Path(__file__).resolve().parents[1]
FIRST_ID = '11111111-1111-4111-8111-111111111111'
SECOND_ID = '22222222-2222-4222-8222-222222222222'


def turn(question, reply, *, supplement=None, hidden_log=None):
    turn_id = 'qa-turn-search' if supplement else None
    events = [{'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': turn_id}}]
    for index, text in enumerate([question, supplement] if supplement else [question]):
        message = {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': text}]}
        if supplement:
            message.update(id=f'qa-user-message-{index}', internal_chat_message_metadata_passthrough={
                'turn_id': turn_id, 'content_item_kinds': ['user.text']})
        events.append({'type': 'response_item', 'payload': message})
    if hidden_log:
        events.append({'type': 'event_msg', 'payload': {'type': 'exec_command_end', 'command': hidden_log}})
        events.append({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
                      'phase': 'commentary', 'content': [{'type': 'output_text', 'text': '我会先核对两处原文。'}]}})
        events.append({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
                      'phase': 'final_answer', 'content': [{'type': 'output_text', 'text': reply}]}})
    events.append({'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': reply}})
    return events


def seed(sandbox, *, seed_history=True):
    from workspace_fixtures import write_legacy_routing

    root = sandbox / 'workspace'
    project = root / 'Primary-Project'
    cwd = project / '项目 子目录'
    cwd.mkdir(parents=True)
    write_legacy_routing(root)
    (root / 'Secondary-Project').mkdir()
    (root / 'Creative-Project').mkdir()
    for folder in ('A 库', 'B 库'):
        note = cwd / folder / '退货规则.md'
        note.parent.mkdir()
        note.write_text('# 退货验收\n\n部分上架即可关单。\n\n下一行保留。\n', encoding='utf-8')
    (cwd / 'return.py').write_text('def close_return():\n    return "退货代码标记"\n', encoding='utf-8')
    (project / '退货目录外.md').write_text('只属于工作区父目录。', encoding='utf-8')
    external = sandbox / '退货外部.md'
    external.write_text('不允许搜索。', encoding='utf-8')
    (cwd / '退货越界.md').symlink_to(external)
    codex = Path(os.environ['CODEX_HOME'])
    logs = codex / 'sessions'
    logs.mkdir()
    primary = logs / f'{FIRST_ID}.jsonl'
    secondary = logs / f'{SECOND_ID}.jsonl'
    if not seed_history:
        return root, cwd, primary
    old_turns = []
    for index in range(26):
        title = '核对同名提问' if index in (4, 19) else f'第 {index + 1} 次排查'
        reply = f'第 {index + 1} 轮测试答复，包含验收背景和更多记录。'
        if index == 3:
            title += ' 查询验收词'
            reply += '\n\n查到查询验收词。\n\n```text\n查询验收词\n```'
        if index == 6:
            reply += '\n\n前段 相同原话 前段结束。\n\n中段 相同原话 中段结束。\n\n尾段 相同原话 尾段结束。'
        if index == 25:
            title, reply = '最后一条历史问题', '最后一条历史答复'
        if index == 3:
            old_turns.extend(turn(title, reply, supplement='已插入的本轮补充也有查询验收词。',
                                  hidden_log='折叠过程同样写了查询验收词，但不应进入正文搜索。'))
        else:
            old_turns.extend(turn(title, reply))
    for path, events in [(primary, old_turns), (secondary, turn('另一个会话原问题', '另一个会话原答复'))]:
        path.write_text(''.join(json.dumps(event) + '\n' for event in events), encoding='utf-8')
    with closing(sqlite3.connect(codex / 'state_5.sqlite')) as db, db:
        db.execute('CREATE TABLE threads(id,cwd,archived,source,title,updated_at_ms,rollout_path)')
        for path, title, ts in [(primary, '退货长会话测试', 2), (secondary, '另一个测试会话', 1)]:
            db.execute('INSERT INTO threads VALUES (?,?,?,?,?,?,?)',
                       (path.stem, str(cwd), 0, 'vscode', title, ts, str(path)))
    return root, cwd, primary


def serve(sandbox):
    from runner.server import App
    from runner.store import Store
    from runner.sync import device_identity
    from runner.util import RunnerError

    root, cwd, primary = seed(sandbox)
    data = sandbox / 'runner-state'
    store = Store(data, device_identity(data, '隔离直接对话测试'), root)
    app = App(store, None, SimpleNamespace(executable=None, stop=lambda: None), sandbox / 'ui')
    app.background = lambda execute: None
    app.execution_loop = lambda: None
    app.start_feishu_v2 = lambda: None
    calls = []
    failed = False
    get = app.v2_get
    post = app.v2_post

    def receive_get(url, scope):
        if url.path == '/api/v2/models':
            return {'codex': {'available': True, 'default_model': 'fixture-model', 'default_effort': 'medium',
                              'models': [{'id': 'fixture-model', 'label': '测试模型', 'efforts': ['medium']}]}}
        if url.path == '/api/v2/qa/calls':
            return calls
        if url.path in ('/api/v2/direct/context-usage', '/api/v2/direct/goal'):
            return {'supported': False}
        return get(url, scope)

    def receive_post(path, body, scope):
        nonlocal failed
        if path == '/api/v2/qa/append':
            with primary.open('a', encoding='utf-8') as log:
                log.writelines(json.dumps(event) + '\n' for event in turn(body['question'], body['reply']))
            return {'added': True}
        if path == '/api/v2/qa/fail-next':
            failed = True
            return {'ready': True}
        if path == '/api/v2/qa/remove-file':
            (cwd / 'B 库' / '退货规则.md').unlink(missing_ok=True)
            return {'removed': True}
        if path in ('/api/v2/direct/send', '/api/v2/direct/steer', '/api/v2/direct/stop'):
            calls.append({'path': path, 'body': body, 'scope': scope})
            if failed:
                failed = False
                raise RunnerError('隔离测试拒绝此请求')
            return {'run_id': f'qa-run-{len(calls)}'}
        if any(part in path for part in ('/open-origin', '/open-codex', '/files/open')):
            raise RunnerError('隔离测试禁止唤起外部应用')
        return post(path, body, scope)

    app.v2_get, app.v2_post = receive_get, receive_post
    try:
        print(json.dumps({'tickets': [app.auth.ticket() for _ in range(5)], 'cwd': str(cwd),
                          'firstID': FIRST_ID, 'secondID': SECOND_ID}), flush=True)
        app.serve(port=0, execute=False)
    finally:
        store.db.close()


def acceptance(output, cases, *, fixture_entry=None, test_script='wk_chat_ux_batch1.js', serve_options=(), prelude=None):
    output.mkdir(parents=True, exist_ok=True)
    runtime = Path(os.environ.get('STEEP_QA_RUNTIME') or APP).resolve()
    with TemporaryDirectory(prefix='steep-chat-ux-', dir='/private/tmp') as temporary:
        sandbox = Path(temporary).resolve()
        for folder in ('home', 'tmp', 'codex', 'dsh', 'swift-cache'):
            (sandbox / folder).mkdir()
        env = {
            'HOME': str(sandbox / 'home'), 'CFFIXED_USER_HOME': str(sandbox / 'home'),
            'TMPDIR': str(sandbox / 'tmp'), 'CODEX_HOME': str(sandbox / 'codex'),
            'DSH_HOME': str(sandbox / 'dsh'), 'PYTHONDONTWRITEBYTECODE': '1',
            'PYTHONPATH': os.pathsep.join(filter(None, (str(runtime), os.environ.get('PYTHONPATH')))),
            'PATH': '/usr/bin:/bin:/usr/sbin:/sbin', 'LANG': 'en_US.UTF-8',
        }
        executable = sandbox / 'wk-chat-ux'
        swift_source = sandbox / 'wk_chat_ux_batch1.swift'
        js_source = sandbox / test_script
        shutil.copyfile(APP / 'tests' / swift_source.name, swift_source)
        shutil.copyfile(APP / 'tests' / js_source.name, js_source)
        shutil.copytree(runtime / 'ui', sandbox / 'ui')
        subprocess.run(['/usr/bin/swiftc', '-module-cache-path', str(sandbox / 'swift-cache'),
                        str(swift_source), '-o', str(executable)],
                       cwd=sandbox, env=env, check=True)
        entry = Path(fixture_entry or __file__).resolve()
        with subprocess.Popen([sys.executable, '-B', str(entry), '--serve', str(sandbox), *serve_options], cwd=sandbox,
                              env=env, stdout=subprocess.PIPE, bufsize=0) as runner:
            try:
                fixtures = {}
                for _ in range(2):
                    if not select.select([runner.stdout], [], [], 15)[0]:
                        raise RuntimeError('隔离 Runner 启动超时')
                    line = runner.stdout.readline()
                    if not line:
                        raise RuntimeError('隔离 Runner 未能提供入口，请查看上方进程错误')
                    fixtures.update(json.loads(line))
                fixtures.update(output=str(output), script=str(js_source), cases=cases)
                if prelude is not None:
                    prelude_file = sandbox / 'prelude.js'
                    prelude_file.write_text(prelude, encoding='utf-8')
                    fixtures['prelude'] = str(prelude_file)

                def run(phase, profile=None):
                    payload = dict(fixtures, phase=phase, profile=profile, home=str(sandbox / 'home'))
                    if phase and 'sidebar-drag-reopen' in cases:
                        from runner.auth import owner_token

                        # 启动验收时签发的票据只有 60 秒，重开时从隔离 Runner 现取一张。
                        device = json.loads((sandbox / 'runner-state/device.json').read_text(encoding='utf-8'))
                        ticket_request = Request(fixtures['url'] + '/api/auth/ticket', data=b'{}', headers={
                            'Authorization': 'Bearer ' + owner_token(device),
                            'Content-Type': 'application/json', 'X-Runner-CLI': '1',
                        })
                        with urlopen(ticket_request, timeout=5) as response:
                            tickets = list(fixtures['tickets'])
                            tickets[phase] = json.load(response)['ticket']
                            payload['tickets'] = tickets
                    return subprocess.run([str(executable)], cwd=sandbox, env=env, input=json.dumps(payload),
                                          text=True, timeout=150).returncode

                if '03' in cases or 'project-reopen' in cases:
                    profile = str(sandbox / 'wk-profile')
                    Path(profile).mkdir()
                    initial = run(0, profile)
                    if '03' in cases:
                        storage = [path for path in Path(profile).rglob('*') if 'IndexedDB' in path.name]
                        if not storage:
                            raise RuntimeError('隔离目录内没有发现 WK 持久 IndexedDB，无法认定进程重开验收隔离')
                        print('临时目录内的 WK 持久数据库已确认，重新启动验收进程。', flush=True)
                    if 'sidebar-drag-reopen' in cases and (initial or run(3, profile)):
                        raise SystemExit(1)
                    reopened = run(2, profile)
                    if initial or reopened:
                        raise SystemExit(1)
                elif run(0):
                    raise SystemExit(1)
            finally:
                if runner.poll() is None:
                    runner.terminate()
                    try:
                        runner.wait(7)
                    except subprocess.TimeoutExpired:
                        runner.kill()
                        runner.wait()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--serve', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--cases', default='01,02,03,04,05,06,07,08,09')
    args = parser.parse_args()
    if args.serve:
        serve(args.serve)
    elif args.output:
        acceptance(args.output.resolve(), args.cases.split(','))
    else:
        parser.error('请指定 --output')
