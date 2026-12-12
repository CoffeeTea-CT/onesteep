"""End-to-end DSH native steer through the normal Steep App HTTP routes.

Run from Agent-Automation-App with the packaged Python and an optional DSH
executable path. HOME, DSH_HOME, TMPDIR and CODEX_HOME are isolated, and every
model request goes only to the in-process loopback fixture.
"""
import argparse
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from urllib.parse import quote
from unittest.mock import Mock, patch
from uuid import uuid4

APP_ROOT = Path(__file__).resolve().parents[1]
TESTS_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_ROOT))
sys.path.insert(0, str(TESTS_ROOT))

from dsh_steer_fixture import (FIXTURE_KEY_ENV, FIXTURE_MODEL_ID, LoopbackChatCompletions,
                               write_profile)
from runner.server import App
from runner.store import Store
from runner.sync import device_identity
from runner.v2.direct_chat import dsh_turns
from runner.v2.dsh_runtime import dsh_executable
from runner.v2.dsh_sessions import _records, dsh_history, dsh_session_path
from workspace_fixtures import write_legacy_routing


INITIAL_PROMPT = '请检查隔离工作区中的库存状态。'
SUPPLEMENT = '请把第二步重点放在库存占用与释放时序。'


def _contains(value, expected):
    if isinstance(value, str):
        return expected in value
    if isinstance(value, dict):
        return any(_contains(item, expected) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains(item, expected) for item in value)
    return False


def _http(port, token, csrf, path, *, body=None, scope=None):
    connection = HTTPConnection('127.0.0.1', port, timeout=20)
    headers = {'Authorization': 'Bearer ' + token, 'Origin': f'http://127.0.0.1:{port}'}
    if scope is not None:
        headers['X-Runner-Window'] = scope
    if body is not None:
        headers.update({'Content-Type': 'application/json', 'X-Runner-CSRF': csrf})
    try:
        payload = None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8')
        connection.request('GET' if body is None else 'POST', path, payload, headers)
        response = connection.getresponse()
        raw = response.read()
        payload = json.loads(raw) if response.getheader('Content-Type', '').startswith('application/json') else raw
        return response.status, payload
    finally:
        connection.close()


def _wait_event(app, run_id, predicate, timeout=30):
    deadline = monotonic() + timeout
    cursor = 0
    while monotonic() < deadline:
        for event in app.direct.events_since(cursor):
            cursor = max(cursor, event['cursor'])
            if event.get('run_id') == run_id and predicate(event):
                return event
        with app.v2.changes:
            app.v2.changes.wait_for(
                lambda: app.direct.cursor > cursor or app.stop_event.is_set(),
                timeout=min(.2, max(0, deadline - monotonic())))
    raise AssertionError('等待 DirectChat 事件超时')


def _run_acceptance(requested_binary=None):
    with TemporaryDirectory(prefix='ct-dsh-route-', dir='/private/tmp') as temporary:
        root = Path(temporary).resolve()
        home, tmp, codex = root / 'home', root / 'tmp', root / 'codex'
        workspace, data = root / 'workspace', root / 'runner'
        pm = workspace / 'Primary-Project'
        for directory in (home, tmp, codex, pm):
            directory.mkdir(parents=True, exist_ok=True)
        dsh_home = home / '.dsh'
        binary = str(Path(requested_binary).resolve()) if requested_binary else dsh_executable(home)
        if not binary or not Path(binary).is_file():
            raise AssertionError('隔离应用配置下找不到 DSH CLI')
        env = {
            'PATH': '/usr/bin:/bin:/usr/sbin:/sbin',
            'LANG': 'en_US.UTF-8',
            'HOME': str(home),
            'TMPDIR': str(tmp),
            'DSH_HOME': str(dsh_home),
            'CODEX_HOME': str(codex),
            FIXTURE_KEY_ENV: 'fictional-loopback-only',
        }
        write_legacy_routing(workspace)

        with patch.dict(os.environ, env, clear=True), LoopbackChatCompletions() as model:
            write_profile(dsh_home, model.base_url)
            store = Store(data, device_identity(data, 'isolated DSH steer route acceptance'), workspace)
            app = App(store, Mock(), Mock(executable=None), APP_ROOT / 'ui')
            app.background = lambda _execute: None
            app.execution_loop = lambda: None
            app.workflow_engine.run = lambda: None
            app.direct.dsh.binary = binary

            serve_thread = Thread(target=app.serve, kwargs={'port': 0}, daemon=True)
            serve_thread.start()
            run_id = None
            scope = str(uuid4())
            try:
                deadline = monotonic() + 5
                while app.http_server is None and serve_thread.is_alive() and monotonic() < deadline:
                    sleep(.01)
                if app.http_server is None:
                    raise AssertionError('隔离 Runner HTTP 服务未启动')
                port = app.http_server.server_port
                token = app.auth.exchange(app.auth.ticket())
                with patch('runner.v2.dsh_runtime.dsh_executable', return_value=binary):
                    status, sent = _http(port, token, app.csrf, '/api/v2/direct/send',
                        body=dict(agent='dsh', workspace='pm', text=INITIAL_PROMPT,
                                  model=FIXTURE_MODEL_ID, effort='high', permission_mode='read_only'),
                        scope=scope)
                    if status != 200 or not isinstance(sent, dict) or not sent.get('run_id'):
                        raise AssertionError(f'DSH 初始发送未受理：HTTP {status} {sent!r}')
                    run_id = sent['run_id']

                    if not model.wait_for_first(30):
                        raise AssertionError('真实 DSH 未向 loopback 模型发出第一条请求')
                    thread_event = _wait_event(
                        app, run_id, lambda event: event.get('kind') == 'thread')
                    thread_id = thread_event.get('id')
                    if not isinstance(thread_id, str):
                        raise AssertionError('Steep 没有绑定 DSH 原生 session id')
                    _wait_event(app, run_id, lambda event: event.get('kind') == 'steer_ready'
                                and event.get('enabled') is True)

                    request_id = str(uuid4())
                    steer_body = dict(run_id=run_id, thread_id=thread_id,
                                      request_id=request_id, text=SUPPLEMENT)
                    wrong_scope_status, _ = _http(
                        port, token, app.csrf, '/api/v2/direct/steer',
                        body=dict(steer_body, request_id=str(uuid4())), scope=str(uuid4()))
                    if wrong_scope_status != 409:
                        raise AssertionError(f'其他窗口 steer 未被拒绝：HTTP {wrong_scope_status}')

                    steer_status, pending = _http(
                        port, token, app.csrf, '/api/v2/direct/steer',
                        body=steer_body, scope=scope)
                    if steer_status != 200 or pending.get('accepted') is not False or pending.get('pending') is not True:
                        raise AssertionError(f'DSH 写入待确认回执异常：HTTP {steer_status} {pending!r}')
                    duplicated_status, duplicated = _http(
                        port, token, app.csrf, '/api/v2/direct/steer',
                        body=steer_body, scope=scope)
                    if duplicated_status != 200 or duplicated != pending:
                        raise AssertionError(f'相同 request_id 未幂等返回：{duplicated!r}')
                    changed_status, _ = _http(
                        port, token, app.csrf, '/api/v2/direct/steer',
                        body=dict(steer_body, text='改写后的文字'), scope=scope)
                    if changed_status != 409:
                        raise AssertionError(f'同一 request_id 替换正文未被拒绝：HTTP {changed_status}')

                    model.release_first.set()
                    if not model.wait_for_second(30):
                        raise AssertionError('同一 DSH session 未发出插入后的第二条模型请求')
                    second_request = model.requests[1]
                    if not _contains(second_request.get('messages', []), SUPPLEMENT):
                        raise AssertionError('第二条模型请求没有包含原始补充文字')
                    accepted = _wait_event(app, run_id, lambda event: (
                        event.get('kind') == 'steer_status' and event.get('request_id') == request_id
                        and event.get('state') == 'accepted'), timeout=20)
                    if accepted.get('thread_id') != thread_id:
                        raise AssertionError('原生 accepted 回执的 session id 与 run 不一致')

                    done = _wait_event(app, run_id, lambda event: event.get('kind') == 'done', timeout=30)
                    if done.get('cancelled') is not False or done.get('error') is not None:
                        raise AssertionError(f'DSH run 被取消或失败：{done!r}')
                    if len(model.requests) != 2:
                        raise AssertionError(f'预期两次模型请求，实际 {len(model.requests)}')

                    transcript = dsh_session_path(thread_id, home)
                    if transcript is None:
                        raise AssertionError('隔离 DSH_HOME 中找不到原生会话日志')
                    records = list(_records(Path(transcript)))
                    turn_starts = [row for row in records if row.get('type') == 'turn/start']
                    if len(turn_starts) != 1:
                        raise AssertionError(f'插话被错误地分成新 turn：turn/start 数量 {len(turn_starts)}')

                    detail_status, detail = _http(
                        port, token, app.csrf,
                        '/api/v2/direct/threads/dsh/' + quote(thread_id, safe=''))
                    if detail_status != 200 or detail.get('id') != thread_id:
                        raise AssertionError(f'原 session 详情不可读取：HTTP {detail_status}')
                    turns = [turn for turn in detail.get('turns', [])
                             if turn.get('text') == INITIAL_PROMPT]
                    if len(turns) != 1 or turns[0].get('supplements') != [SUPPLEMENT]:
                        raise AssertionError(f'同 turn supplements 未恢复：{turns!r}')

                    late_status, _ = _http(
                        port, token, app.csrf, '/api/v2/direct/steer',
                        body=dict(run_id=run_id, thread_id=thread_id,
                                  request_id=str(uuid4()), text=SUPPLEMENT), scope=scope)
                    if late_status != 409 or len(model.requests) != 2:
                        raise AssertionError('run done 后的迟到 steer 被投递或启动了额外请求')

                    result = {
                        'dsh': Path(binary).name,
                        'run_id': run_id,
                        'thread_id': thread_id,
                        'turn_starts': len(turn_starts),
                        'model_requests': len(model.requests),
                        'same_session_second_request_contains_supplement': True,
                        'steer_status': ['unconfirmed', 'accepted'],
                        'direct_detail_supplements': turns[0]['supplements'],
                        'cancelled': done['cancelled'],
                        'late_steer_http': late_status,
                    }
                    print(json.dumps(result, ensure_ascii=False))
            finally:
                model.release_first.set()
                if run_id:
                    app.direct.stop(run_id, scope)
                if app.http_server is not None:
                    app.http_server.shutdown()
                serve_thread.join(timeout=10)
                store.db.close()
                if serve_thread.is_alive():
                    raise AssertionError('隔离 Runner HTTP 服务未收尾')


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--dsh', default=os.environ.get('DSH_TEST_BIN'),
                        help='installed DSH executable; no DSH credentials are read')
    args = parser.parse_args(argv)
    if args.dsh and not Path(args.dsh).is_file():
        raise SystemExit('找不到指定的 DSH CLI')
    _run_acceptance(args.dsh)


if __name__ == '__main__':
    main()
