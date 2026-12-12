"""隔离 WKWebView → Steep HTTP → 真实 Codex → 回环模型的持续模式验收。"""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
from threading import Event
from types import SimpleNamespace

from real_codex_persistent_acceptance import prepare_model
from runner.server import App
from runner.store import Store
from runner.sync import device_identity
from wk_chat_ux_batch1 import acceptance


def serve(root, binary, catalog):
    assert root == Path(os.environ['HOME']).parent == Path(os.environ['CODEX_HOME']).parent
    with ExitStack() as stack:
        os.environ['OTEL_SDK_DISABLED'] = 'true'
        gateway, model = prepare_model(stack, Path(os.environ['CODEX_HOME']), catalog, fast=True)
        # 模拟另一版 CLI 更新共享文件，桌面实际可用的默认模型只在原生 model/list 中。
        cache_path = Path(os.environ['CODEX_HOME']) / 'models_cache.json'
        cache = json.loads(cache_path.read_bytes())
        cache['models'] = [item for item in cache['models'] if item['slug'] != model]
        cache_path.write_text(json.dumps(cache))
        gateway.gate = Event()
        stack.callback(gateway.gate.set)
        data, work = root / 'runner-state', root / 'project'
        work.mkdir()
        store = Store(data, device_identity(data, 'WK 持续模式验收'), work)
        stack.callback(store.db.close)
        app = App(store, None, SimpleNamespace(executable=binary, stop=lambda: None), root / 'ui')
        app.background = lambda execute: None
        app.feishu_channels.allowed = False
        app.direct.registry.bind(str(work))
        calls, refreshes = [], []
        old_get, old_post = app.v2_get, app.v2_post

        def get(url, scope):
            if url.path == '/api/v2/models' and url.query == 'refresh=codex':
                refreshes.append(True)
            if url.path == '/api/v2/qa/persistent':
                return dict(calls=calls, refreshes=len(refreshes), wire=gateway.calls, waiting=gateway.waiting.is_set(),
                            tasks=len(app.v2.list_tasks()))
            return old_get(url, scope)

        def post(path, body, scope):
            if path == '/api/v2/qa/release':
                gateway.gate.set()
                return {}
            if path in ('/api/v2/direct/goal', '/api/v2/direct/send'):
                calls.append(dict(path=path, body=body))
            return old_post(path, body, scope)

        app.v2_get, app.v2_post = get, post
        print(json.dumps(dict(tickets=[app.auth.ticket()], cwd=str(work), firstID='', secondID='',
                              nativeIDs={'model':model})), flush=True)
        app.serve(port=0, execute=False)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--serve', type=Path)
    parser.add_argument('--codex', required=True, type=Path)
    parser.add_argument('--catalog', required=True, type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.serve:
        serve(args.serve, args.codex, args.catalog)
    else:
        acceptance(args.output.resolve(), ['persistent'], fixture_entry=__file__,
                   test_script='wk_codex_persistent.js', serve_options=[
                       '--codex', str(args.codex.resolve()), '--catalog', str(args.catalog.resolve())])
