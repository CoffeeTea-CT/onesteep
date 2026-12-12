"""Production DirectChat + installed Claude CLI against a loopback Messages API mock."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from uuid import uuid4

APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT))
sys.path.insert(0, str(APP_ROOT / 'tests'))

from runner.v2.direct_chat import DirectChat
from runner.v2.store_v2 import V2Store
from runner.util import RunnerError


class MockState:
    def __init__(self):
        self.mode = 'tool'
        self.first_request = Event()
        self.final_text_ended = Event()
        self.release_final = Event()
        self.second_request = Event()
        self.calls = []
        self.call_times = []
        self.auxiliary_paths = []


def sse(name, payload):
    return f"event: {name}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()


class ClaudeSteerAcceptance(unittest.TestCase):
    def setUp(self):
        self.claude_binary = os.environ.get('STEEP_CLAUDE_EXECUTABLE') or shutil.which('claude')
        if not self.claude_binary:
            self.skipTest('installed Claude Code CLI is required for this acceptance')
        self.temporary = TemporaryDirectory(prefix='coffee-claude-steer-')
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.home = self.base / 'home'
        self.root = self.base / 'workspace'
        self.pm = self.root / 'Primary-Project'
        self.claude_config = self.home / '.claude'
        self.tmp = self.base / 'tmp'
        for folder in (self.home, self.root, self.pm, self.claude_config, self.tmp,
                       self.home / '.codex'):
            folder.mkdir(parents=True, exist_ok=True)
        self.environment = patch.dict(os.environ, {
            'PATH': '/usr/bin:/bin:/usr/sbin:/sbin',
            'HOME': str(self.home),
            'CLAUDE_CONFIG_DIR': str(self.claude_config),
            'TMPDIR': str(self.tmp),
            'CODEX_HOME': str(self.home / '.codex'),
            'ANTHROPIC_API_KEY': 'mock-only',
            'ANTHROPIC_BASE_URL': 'http://127.0.0.1',
            'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1',
            'CLAUDE_CODE_ENABLE_TELEMETRY': '0',
            'DISABLE_AUTOUPDATER': '1',
            'DISABLE_ERROR_REPORTING': '1',
            'TERM': 'dumb',
            'LANG': 'en_US.UTF-8',
        }, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.api = MockState()
        state = self.api

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.0'

            def log_message(self, format, *args):
                pass

            def do_POST(handler):
                path = handler.path.split('?', 1)[0]
                size = int(handler.headers.get('content-length', '0'))
                raw = handler.rfile.read(size)
                if path.endswith('/messages/count_tokens'):
                    state.auxiliary_paths.append(path)
                    payload = json.dumps({'input_tokens': 12}).encode()
                    handler.send_response(200)
                    handler.send_header('Content-Type', 'application/json')
                    handler.send_header('Content-Length', str(len(payload)))
                    handler.end_headers()
                    handler.wfile.write(payload)
                    return
                if not path.endswith('/messages'):
                    state.auxiliary_paths.append(path)
                    handler.send_error(404)
                    return
                request = json.loads(raw)
                index = len(state.calls)
                state.calls.append(request)
                state.call_times.append(monotonic())
                handler.send_response(200)
                handler.send_header('Content-Type', 'text/event-stream')
                handler.send_header('Cache-Control', 'no-cache')
                handler.end_headers()
                if index == 0:
                    state.first_request.set()
                    if state.mode == 'final_text':
                        chunks = [
                            sse('message_start', {'type':'message_start','message':{
                                'id':'msg_mock_text','type':'message','role':'assistant','model':'mock-sonnet',
                                'content':[],'stop_reason':None,'usage':{'input_tokens':8,'output_tokens':1}}}),
                            sse('content_block_start', {'type':'content_block_start','index':0,
                                'content_block':{'type':'text','text':''}}),
                            sse('content_block_delta', {'type':'content_block_delta','index':0,
                                'delta':{'type':'text_delta','text':'The final text stream has ended.'}}),
                            sse('content_block_stop', {'type':'content_block_stop','index':0}),
                            sse('message_delta', {'type':'message_delta',
                                'delta':{'stop_reason':'end_turn','stop_sequence':None},'usage':{'output_tokens':1}}),
                            sse('message_stop', {'type':'message_stop'}),
                        ]
                    else:
                        chunks = [
                            sse('message_start', {'type':'message_start','message':{
                                'id':'msg_mock_tool','type':'message','role':'assistant','model':'mock-sonnet',
                                'content':[],'stop_reason':None,'usage':{'input_tokens':8,'output_tokens':1}}}),
                            sse('content_block_start', {'type':'content_block_start','index':0,
                                'content_block':{'type':'tool_use','id':'toolu_mock_sleep','name':'Bash','input':{}}}),
                            sse('content_block_delta', {'type':'content_block_delta','index':0,
                                'delta':{'type':'input_json_delta',
                                         'partial_json':'{"command":"sleep 2","description":"loopback mock turn"}'}}),
                            sse('content_block_stop', {'type':'content_block_stop','index':0}),
                            sse('message_delta', {'type':'message_delta',
                                'delta':{'stop_reason':'tool_use','stop_sequence':None},'usage':{'output_tokens':1}}),
                            sse('message_stop', {'type':'message_stop'}),
                        ]
                else:
                    state.second_request.set()
                    chunks = [
                        sse('message_start', {'type':'message_start','message':{
                            'id':'msg_mock_final','type':'message','role':'assistant','model':'mock-sonnet',
                            'content':[],'stop_reason':None,'usage':{'input_tokens':16,'output_tokens':2}}}),
                        sse('content_block_start', {'type':'content_block_start','index':0,
                            'content_block':{'type':'text','text':''}}),
                        sse('content_block_delta', {'type':'content_block_delta','index':0,
                            'delta':{'type':'text_delta','text':'Mock final accepted'}}),
                        sse('content_block_stop', {'type':'content_block_stop','index':0}),
                        sse('message_delta', {'type':'message_delta',
                            'delta':{'stop_reason':'end_turn','stop_sequence':None},'usage':{'output_tokens':2}}),
                        sse('message_stop', {'type':'message_stop'}),
                    ]
                try:
                    for index, chunk in enumerate(chunks):
                        handler.wfile.write(chunk)
                        handler.wfile.flush()
                        sleep(.01)
                        if state.mode == 'final_text' and index == len(chunks) - 2:
                            state.final_text_ended.set()
                            state.release_final.wait(8)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(self.server.server_close)
        self.server_thread = Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()
        self.addCleanup(self.server.shutdown)
        os.environ['ANTHROPIC_BASE_URL'] = f'http://127.0.0.1:{self.server.server_port}'

        data = self.home / 'runner-data'
        data.mkdir()
        self.store = V2Store(data, 'claude-steer-acceptance', self.root)
        self.addCleanup(self.store.db.close)
        self.store.migrate_legacy_tasks()
        self.direct = DirectChat(self.store, claude=self.claude_binary, home=self.home)
        self.addCleanup(self.direct.close)
        self.workspace_id = self.direct.registry.bind(str(self.pm))['id']
        self.scope = str(uuid4())
        self.model_catalog = {'claude_code': {
            'available': True, 'default_model': 'follow_client', 'default_effort': None, 'fast_mode': False,
            'models': [],
        }}

    def wait_for_event(self, run_id, predicate, timeout=15):
        deadline = monotonic() + timeout
        cursor = 0
        while monotonic() < deadline:
            for event in self.direct.events_since(cursor):
                cursor = max(cursor, event['cursor'])
                if event['run_id'] == run_id and predicate(event):
                    return event
            sleep(.025)
        self.fail('等待 DirectChat 事件超时；最近事件=' +
                  json.dumps(self.direct.events_since(0)[-20:], ensure_ascii=False))

    def test_same_run_steer_receipt_and_history(self):
        request_id = str(uuid4())
        supplement = '插话标记 STEER-DIRECT-7F3A：睡眠工具返回后列出校验结果。'
        body = dict(agent='claude_code', workspace=self.workspace_id, text='开始本机 mock 验收。',
                    permission_mode='full_access', model='follow_client')
        with patch('runner.v2.direct_chat.local_models', return_value=self.model_catalog):
            issued = self.direct.send(body, self.scope, window_handoff=True)
        run_id = issued['run_id']

        thread = self.wait_for_event(run_id, lambda event: event['kind'] == 'thread')
        self.wait_for_event(run_id, lambda event: event['kind'] == 'steer_ready' and event.get('enabled') is True)
        if not self.api.first_request.wait(10):
            raise AssertionError('Claude 没有访问 loopback mock API；DirectChat events=' +
                                 json.dumps(self.direct.events_since(0)[-12:], ensure_ascii=False) +
                                 ' auxiliary paths=' + repr(self.api.auxiliary_paths))
        active_tool = self.wait_for_event(run_id, lambda event: event['kind'] == 'step' and event.get('running'))
        self.assertEqual(active_tool['step']['label'], 'Bash')
        thread_id = thread['id']
        steer_body = dict(run_id=run_id, thread_id=thread_id, request_id=request_id, text=supplement)
        cursor = self.direct.cursor
        receipt = self.direct.steer(steer_body, self.scope)
        self.assertEqual(receipt, dict(accepted=False, pending=True, run_id=run_id,
                                       thread_id=thread_id, request_id=request_id))
        unconfirmed = next(event for event in self.direct.events_since(cursor)
                           if event['kind'] == 'steer_status' and event['request_id'] == request_id)
        self.assertEqual(unconfirmed['state'], 'unconfirmed')

        accepted = self.wait_for_event(run_id, lambda event: event['kind'] == 'steer_status' and
                                       event.get('request_id') == request_id and
                                       event.get('state') == 'accepted', timeout=12)
        self.assertEqual(accepted['state'], 'accepted')
        self.assertTrue(self.api.second_request.wait(8), '插话后没有出现同一 CLI session 的下一次模型请求')
        finished = self.wait_for_event(run_id, lambda event: event['kind'] == 'done', timeout=10)
        self.assertFalse(finished['cancelled'])
        self.assertIsNone(finished['error'])

        self.assertEqual(len(self.api.calls), 2)
        second_messages = json.dumps(self.api.calls[1].get('messages', []), ensure_ascii=False)
        self.assertIn(supplement, second_messages)
        self.assertIn('tool_result', second_messages)
        self.assertEqual(accepted['thread_id'], thread_id)

        detail = self.direct.detail('claude_code', thread_id)
        self.assertEqual(len(detail['turns']), 1)
        self.assertEqual(detail['turns'][0]['text'], '开始本机 mock 验收。')
        if detail['turns'][0].get('supplements') != [supplement]:
            paths = list(self.direct._claude_candidates(thread_id))
            rows = []
            if paths:
                for line in paths[0][0].read_text(encoding='utf-8').splitlines():
                    row = json.loads(line)
                    if row.get('type') in ('queue-operation', 'attachment', 'user', 'assistant'):
                        message = row.get('message') or {}
                        attachment = row.get('attachment') or {}
                        rows.append({
                            'type':row.get('type'), 'uuid':row.get('uuid'), 'parentUuid':row.get('parentUuid'),
                            'sessionId':row.get('sessionId'), 'operation':row.get('operation'),
                            'reason':row.get('reason'), 'commandUuid':row.get('commandUuid'),
                            'toolResult':any(block.get('type')=='tool_result' for block in message.get('content',[])
                                             if isinstance(block,dict)),
                            'attachmentType':attachment.get('type'), 'sourceUuid':attachment.get('source_uuid'),
                            'hostsOwnTurn':attachment.get('hostsOwnTurn'), 'prompt':attachment.get('prompt'),
                        })
            self.fail('history did not restore absorbed supplement: ' + json.dumps(rows[-16:], ensure_ascii=False))
        self.assertEqual(detail['turns'][0]['supplements'], [supplement])
        self.assertIn('Mock final accepted', detail['turns'][0]['reply'])

    def test_text_after_final_chunk_is_never_claimed_absorbed_without_native_receipt(self):
        self.api.mode = 'final_text'
        request_id = str(uuid4())
        supplement = '纯文本结尾边界补充 FINAL-EDGE-25C1。'
        body = dict(agent='claude_code', workspace=self.workspace_id, text='生成最后一段纯文本。',
                    permission_mode='full_access', model='follow_client')
        with patch('runner.v2.direct_chat.local_models', return_value=self.model_catalog):
            issued = self.direct.send(body, self.scope, window_handoff=True)
        run_id = issued['run_id']
        thread = self.wait_for_event(run_id, lambda event: event['kind'] == 'thread')
        self.assertTrue(self.api.first_request.wait(10), 'Claude 没有访问 loopback mock API')
        self.wait_for_event(run_id, lambda event: event['kind'] == 'delta' and
                            event.get('text') == 'The final text stream has ended.')
        self.assertTrue(self.api.final_text_ended.wait(3))
        steer_body = dict(run_id=run_id, thread_id=thread['id'], request_id=request_id, text=supplement)
        with self.assertRaisesRegex(RunnerError, '活动轮'):
            self.direct.steer(steer_body, self.scope)
        self.api.release_final.set()
        finished = self.wait_for_event(run_id, lambda event: event['kind'] == 'done', timeout=10)
        self.assertFalse(finished['cancelled'])
        self.assertEqual(len(self.api.calls), 1)
        self.assertFalse(self.api.second_request.is_set())
        self.assertFalse(any(event['kind'] == 'steer_status' and event.get('request_id') == request_id
                             for event in self.direct.events_since(0)))
        print(json.dumps({
            'boundary':'after message_delta end_turn, before message_stop',
            'input_write':'rejected before stdin write',
            'steer_status':'none because there was no eligible active tool window',
            'model_request_count':len(self.api.calls),
            'done_error':finished['error'],
        }, ensure_ascii=False))

    def _session_text(self, thread_id):
        rows = list(self.direct._claude_candidates(thread_id))
        if not rows:
            return ''
        return rows[0][0].read_text(encoding='utf-8')


if __name__ == '__main__':
    unittest.main()
