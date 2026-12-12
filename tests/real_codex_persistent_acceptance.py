"""隔离的原生 Codex 验收。只允许回环模型，使用给定的模型目录，不读取真实账号。

PYTHONPATH=. python -B tests/real_codex_persistent_acceptance.py --codex ... --catalog ... [--hold 1210]
"""
import argparse
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

from runner.sync import device_identity
from runner.v2.direct_chat import DirectChat
from runner.v2.store_v2 import V2Store


class LocalModel(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def frame(self, kind, **data):
        content = json.dumps({'type': kind, **data})
        self.wfile.write(f'event: {kind}\ndata: {content}\n\n'.encode())
        self.wfile.flush()

    def do_POST(self):
        if self.path != '/v1/responses':
            self.send_error(404)
            return
        raw = self.rfile.read(int(self.headers['Content-Length']))
        if self.headers.get('Content-Encoding') == 'zstd':
            from zstandard import ZstdDecompressor
            raw = ZstdDecompressor().stream_reader(io.BytesIO(raw)).read()
        request = json.loads(raw)
        seq = len(self.server.calls)
        self.server.calls.append((request['model'], request.get('reasoning', {}).get('effort')))
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Connection', 'close')
        self.end_headers()
        response = dict(id='resp_' + uuid4().hex, object='response', created_at=1,
                        model=request['model'], status='in_progress', output=[])
        try:
            self.frame('response.created', response=response)
            item = dict(type='message', role='assistant', id='msg_' + uuid4().hex,
                        status='in_progress', content=[])
            self.frame('response.output_item.added', output_index=0, item=item)
            progress = ''
            if seq == 0 and self.server.hold:
                # 原生客户端的流空闲计时忽略 SSE 注释。按真实输出事件模拟持续执行。
                end = monotonic() + self.server.hold
                while (remaining := end - monotonic()) > 0:
                    if self.server.release.wait(min(15, remaining)):
                        return
                    progress += '·'
                    self.frame('response.output_text.delta', output_index=0, content_index=0,
                               item_id=item['id'], delta='·')
                    if len(progress) % 4 == 0:
                        print('streamed seconds', round(self.server.hold - (end - monotonic())), flush=True)
            if seq == 0 and self.server.gate is not None:
                if not self.server.gate.wait(45):
                    return
            if seq == 2:
                self.server.waiting.set()
                self.server.release.wait(20)
                return
            text = '本机回环验收完成'
            item.update(status='completed', content=[dict(type='output_text', text=progress + text, annotations=[])])
            self.frame('response.output_text.delta', output_index=0, content_index=0, item_id=item['id'], delta=text)
            self.frame('response.output_item.done', output_index=0, item=item)
            self.frame('response.completed', response=dict(response, status='completed', output=[item],
                       usage=dict(input_tokens=8, output_tokens=4, total_tokens=12)))
        except (BrokenPipeError, ConnectionResetError):
            return


def prepare_model(stack, codex, source, hold=0, *, fast=False):
    catalog = json.loads(source.read_bytes())
    selected = next(row for row in catalog['models'] if row.get('visibility') == 'list'
                    and row['slug'] == 'gpt-6.3-astra'
                    and any(item['effort'] == 'persistent' for item in row['supported_reasoning_levels']))
    model = selected['slug']
    gateway = stack.enter_context(ThreadingHTTPServer(('127.0.0.1', 0), LocalModel))
    gateway.gate = None
    gateway.calls, gateway.waiting, gateway.release, gateway.hold = [], Event(), Event(), hold
    Thread(target=gateway.serve_forever, daemon=True).start()
    stack.callback(gateway.shutdown)
    stack.callback(gateway.release.set)
    fixture = json.dumps({'models': [selected]})
    local = {'models': [selected, dict(slug='ordinary-only', visibility='list',
                     supported_reasoning_levels=[dict(effort='medium')], default_reasoning_level='medium')]}
    (codex / 'models_cache.json').write_text(json.dumps(local))
    (codex / 'fixture.json').write_text(fixture)
    tier = 'service_tier="priority"\n' if fast else ''
    (codex / 'config.toml').write_text(
        f'{tier}model="{model}"\nmodel_provider="fixture"\nmodel_reasoning_effort="ultra"\n'
        f'model_catalog_json={json.dumps(str(codex / "fixture.json"))}\n'
        '[model_providers.fixture]\nname="Fixture"\n'
        f'base_url="http://127.0.0.1:{gateway.server_port}/v1"\nwire_api="responses"\n'
        'supports_websockets=false\nrequest_max_retries=0\nstream_max_retries=0\n')
    return gateway, model


def verify(binary, source, hold):
    with ExitStack() as stack:
        root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        home, tmp, codex, cwd, data = (root / name for name in ('home', 'tmp', 'codex', 'project', 'data'))
        for folder in (home, tmp, codex, cwd):
            folder.mkdir()
        stack.enter_context(patch.dict(os.environ, dict(HOME=str(home), TMPDIR=str(tmp), CODEX_HOME=str(codex),
                            PATH='/usr/bin:/bin:/usr/sbin:/sbin', OTEL_SDK_DISABLED='true'), clear=True))
        print(subprocess.check_output([str(binary), '--version'], text=True, cwd=cwd).strip(), flush=True)
        gateway, model = prepare_model(stack, codex, source, hold)
        store = V2Store(data, device_identity(data, 'test'), cwd)
        stack.callback(store.db.close)
        store.migrate_legacy_tasks()
        chat = DirectChat(store, codex=binary, home=home)
        stack.callback(chat.close)
        workspace = chat.registry.bind(str(cwd))['id']
        scope, thread = str(uuid4()), None
        expected = ['persistent', 'ultra', 'persistent']
        for index, effort in enumerate(expected):
            start = monotonic()
            body = dict(workspace=workspace, agent='codex', model=model, effort=effort,
                        permission_mode='read_only', fast_mode=False, text=f'本地测试 {index}')
            if thread:
                body['thread_id'] = thread
            run = chat.send(body, scope)['run_id']
            if index == 2:
                assert gateway.waiting.wait(15), '未开始可中断请求'
                assert chat.stop(run, scope)['stopping']
            with store.changes:
                assert store.changes.wait_for(lambda: any(e['kind'] == 'done' and e['run_id'] == run
                                              for e in chat.events), timeout=(hold if index == 0 else 0) + 30)
                events = [e for e in chat.events if e['run_id'] == run]
            done = events[-1]
            assert done['kind'] == 'done' and not done.get('error'), done
            assert done['cancelled'] == (index == 2), done
            info = next(e for e in events if e['kind'] == 'thread')
            assert thread is None or thread == info['id']
            thread = info['id']
            assert info['effort'] == effort and info['model'] == model
            if index != 2:
                assert any(e['kind'] == 'reply' and '本机回环验收完成' in e['text'] for e in events)
            print(json.dumps(dict(effort=effort, seconds=round(monotonic()-start, 2),
                                  cancelled=done['cancelled'], wire=gateway.calls[-1])), flush=True)
        assert len(gateway.calls) == 3
        assert not store.list_tasks()
        recorded = []
        for path in (codex / 'sessions').rglob('*.jsonl'):
            for line in path.read_text().splitlines():
                entry = json.loads(line)
                if entry['type'] == 'turn_context':
                    recorded.append(entry['payload']['effort'])
        assert recorded == expected, recorded
        print('PASS: one thread, native efforts', recorded, 'no tasks, no real account', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--catalog', type=Path, required=True)
    parser.add_argument('--codex', type=Path, required=True)
    parser.add_argument('--hold', type=int, default=0)
    args = parser.parse_args()
    verify(args.codex.resolve(strict=True), args.catalog, args.hold)
