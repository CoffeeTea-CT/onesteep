"""Local OpenAI-compatible DSH model fixture for native-steer acceptance."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Event, Lock, Thread
import time


FIXTURE_KEY_ENV = 'STEEP_DSH_FIXTURE_KEY'
FIXTURE_PROVIDER = 'steep-loopback'
FIXTURE_MODEL = 'x/mock-model'
FIXTURE_MODEL_ID = f'{FIXTURE_PROVIDER}/{FIXTURE_MODEL}'


def write_profile(dsh_home, base_url):
    """Write a temporary-only route; the API key value stays in the process env."""
    path = Path(dsh_home) / 'profiles' / 'desktop' / 'cordis.patch.yml'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"""
- id: agent-default-model
  config: {{provider: {FIXTURE_PROVIDER}, model: {FIXTURE_MODEL}, reasoningEffort: high}}
- id: llm-pi-ai
  config:
    providers:
      {FIXTURE_PROVIDER}:
        api: openai-completions
        apiKeyEnv: {FIXTURE_KEY_ENV}
        baseURL: {base_url}
        models:
          - id: {FIXTURE_MODEL}
            name: Steep local fixture
            contextWindow: 32768
            maxTokens: 512
            reasoningEfforts: {{high: high}}
            input: [text]
""".lstrip(), encoding='utf-8')
    path.chmod(0o600)
    return path


def _collect_text(value):
    found = []
    if isinstance(value, dict):
        for key, child in value.items():
            if key in ('text', 'content') and isinstance(child, str):
                found.append(child)
            elif key not in ('text', 'content'):
                found.extend(_collect_text(child))
    elif isinstance(value, list):
        for child in value:
            found.extend(_collect_text(child))
    return found


class LoopbackChatCompletions:
    """Pause the first upstream response until the caller explicitly releases it."""

    def __init__(self, *, first_text='第一段回复', final_text='已读取本轮插入内容'):
        self.first_text = first_text
        self.final_text = final_text
        self.first_request = Event()
        self.second_request = Event()
        self.release_first = Event()
        self._lock = Lock()
        self.requests = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *_args):
                return

            def do_GET(self):
                if self.path.endswith('/models'):
                    body = json.dumps({'data': [{'id': FIXTURE_MODEL, 'object': 'model'}]}).encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_error(404)

            def do_POST(self):
                if not self.path.endswith('/chat/completions'):
                    self.send_error(404)
                    return
                try:
                    length = int(self.headers.get('Content-Length', '0'))
                    request = json.loads(self.rfile.read(length))
                except (TypeError, ValueError):
                    self.send_error(400)
                    return
                with owner._lock:
                    owner.requests.append(request)
                    ordinal = len(owner.requests)
                if ordinal == 1:
                    owner.first_request.set()
                    if not owner.release_first.wait(30):
                        self.send_error(504)
                        return
                    response_text = owner.first_text
                else:
                    if ordinal == 2:
                        owner.second_request.set()
                    response_text = owner.final_text
                model = request.get('model') if isinstance(request.get('model'), str) else FIXTURE_MODEL
                chunks = (
                    {'id': f'chatcmpl-fixture-{ordinal}', 'object': 'chat.completion.chunk',
                     'created': int(time.time()), 'model': model,
                     'choices': [{'index': 0, 'delta': {'role': 'assistant'}, 'finish_reason': None}]},
                    {'id': f'chatcmpl-fixture-{ordinal}', 'object': 'chat.completion.chunk',
                     'created': int(time.time()), 'model': model,
                     'choices': [{'index': 0, 'delta': {'content': response_text}, 'finish_reason': None}]},
                    {'id': f'chatcmpl-fixture-{ordinal}', 'object': 'chat.completion.chunk',
                     'created': int(time.time()), 'model': model,
                     'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]},
                )
                body = ''.join('data: ' + json.dumps(chunk, ensure_ascii=False) + '\n\n'
                               for chunk in chunks) + 'data: [DONE]\n\n'
                raw = body.encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('Connection', 'close')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                self.wfile.flush()
                self.close_connection = True

        self._server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self._server.daemon_threads = True
        host, port = self._server.server_address
        self.base_url = f'http://{host}:{port}/v1'
        self._thread = Thread(target=self._server.serve_forever, name='ct-dsh-loopback-model', daemon=True)
        self._thread.start()

    def wait_for_first(self, timeout=30):
        return self.first_request.wait(timeout)

    def wait_for_second(self, timeout=30):
        return self.second_request.wait(timeout)

    def second_contains(self, text):
        with self._lock:
            if len(self.requests) < 2:
                return False
            second = self.requests[1]
        return text in _collect_text(second.get('messages', []))

    def close(self):
        self.release_first.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
