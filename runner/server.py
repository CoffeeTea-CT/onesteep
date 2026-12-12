"""只监听loopback；浏览器写操作验证Host/Origin/CSRF。"""
import gzip
import json
import mimetypes
import secrets
import signal
import threading
import time
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .util import RunnerError, tree_size
from .storage import cleanup, cleanup_plan
from .archive import compact
from .auth import LocalAuth, consume_mention_grant
from .power import PowerMonitor
from .v2.chat import MAX_UPLOAD
from .v2.direct_chat import DirectChat, direct_permission_requires_window
from .v2.feishu_channels import FeishuChannels
from .v2.foreground_delegation import ForegroundDelegations, PATH as FOREGROUND_PATH
from .v2.workspace_files import FileConflict, MAX_DOCUMENT
from .v2.client import MAX_REPORT_BYTES
from .v2.api import api_get, api_post
from .v2.store_v2 import V2Store
from .v2.workflow_engine import WorkflowEngine


class App:
    def __init__(self, store, sync, engine, ui, feishu=None, power=None, *, legacy_root=None):
        self.s, self.sync, self.engine = store, sync, engine
        self.legacy_root = legacy_root
        self.v2 = V2Store(self.s)
        self.direct = DirectChat(self.v2, codex=getattr(engine, 'executable', None), legacy_root=legacy_root)
        self.foreground = ForegroundDelegations(self.v2, self.direct.registry, self.direct.run_foreground_agy)
        self.settings_lock = threading.Lock()
        self.ui = Path(ui)
        self.csrf = secrets.token_urlsafe(32)
        self.auth = LocalAuth(store.device)
        self.power = power or PowerMonitor()
        self.stop_event = threading.Event()
        self.thread = None
        self.execution_enabled = False
        self.http_server = None
        from .v2.legacy_channel import migrate_feishu_channels
        migrate_feishu_channels(self.v2, self.direct.registry, legacy_root=legacy_root)
        self.workflow_thread = None
        self.feishu_channels = FeishuChannels(
            self.v2, registry=lambda: self.direct.registry, ready=lambda: self.bootstrap_ready,
            can_run=lambda: not self.stop_event.is_set() and self.s.owner()['can_execute'],
            wake=lambda: self.workflow_engine.wake.set())
        self.workflow_engine = WorkflowEngine(self.v2, channels=self.feishu_channels, can_run=lambda: (
            self.bootstrap_ready and self.execution_enabled and not self.stop_event.is_set()
            and self.s.owner()['can_execute'] and not self.s.meta('paused', False)))
        self.runtime_error = None
        self.sync_runtime_error = None
        self.cloud_state = None
        self.bootstrap = None
        self.bootstrap_ready = True
        self._state_worker = None
        self._state_cache = None
        self._state_cache_at = 0
        self._state_gate = threading.Lock()

    def state(self):
        # One bounded refresh worker: an unavailable cloud directory must not block HTTP.
        def refresh():
            try:
                value = self._full_state()
                self._state_cache = value
                self._state_cache_at = time.monotonic()
            except Exception:
                pass
        with self._state_gate:
            if self._state_worker is None or not self._state_worker.is_alive():
                self._state_worker = threading.Thread(target=refresh, daemon=True)
                self._state_worker.start()
        self._state_worker.join(timeout=0.05)
        if self._state_cache and time.monotonic() - self._state_cache_at < 10:
            return self._state_cache
        uri = (self.s.directory / 'runner.db').as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            db.execute('BEGIN')
            meta = {k: json.loads(v) for k, v in db.execute('SELECT key,value FROM meta')}
            tasks = sorted((json.loads(r[0]) for r in db.execute('SELECT body FROM tasks')), key=lambda t:t.get('updated_at') or '', reverse=True)
        owner = dict(meta.get('ownership') or {'owner':None,'epoch':0})
        owner['can_execute'] = False
        return {'device':self.sync.public_device(), 'ownership':owner,
                'paused':meta.get('paused',False), 'execution_enabled':False,
                'takeover':{'can_switch':False,'reason':'同步信息尚未就绪，请稍后重试'},
                'sync_waiting':True, 'sync':meta.get('sync',{}), 'runtime_error':'后台状态读取未完成，当前展示本机已保存的任务。',
                'power':self.power.state(), 'cloud':self.cloud_state,
                'execution_thread_alive':bool(self.workflow_thread and self.workflow_thread.is_alive()),
                'storage':{'local_bytes':tree_size(self.s.directory), 'shared_bytes':None,
                    'quota_bytes':self.sync.quota,'local_quota_bytes':self.engine.local_quota,'log_limit_bytes':self.engine.log_limit},
                'workspaces': self.direct.registry.list(),
                'devices':(self._state_cache or {}).get('devices',[self.sync.public_device()]),
                'tasks':tasks,'conflicts':[], 'pending_requests':list(meta.get('pending_requests',{}).values()),
                'capability':{'codex':bool(self.engine.executable),'mode':'workspace_agent','executors':['codex-appserver'],'feishu':False}}

    def _full_state(self):
        with self.s.lock:
            return {'device': self.sync.public_device(), 'ownership': self.s.owner(), 'paused': self.s.meta('paused', False), 'execution_enabled': self.execution_enabled,
                    'takeover': self.sync.takeover_state(),
                    'sync': {**self.s.meta('sync', {}), 'progress_at':self.s.meta('progress_at'), 'received_at':self.s.meta('progress_received_at')},
                    'runtime_error': self.runtime_error or self.sync_runtime_error,
                    'power':self.power.state(),
                    'cloud':self.cloud_state,
                    'execution_thread_alive': bool(self.workflow_thread and self.workflow_thread.is_alive()),
                    'storage': {'local_bytes': tree_size(self.s.directory),
                        'shared_bytes': tree_size(self.sync.shared), 'quota_bytes': self.sync.quota,
                        'local_quota_bytes': self.engine.local_quota, 'log_limit_bytes': self.engine.log_limit,
                        'warning': self.s.meta('resource_warning') or self.s.meta('storage_warning')},
                    'workspaces': self.direct.registry.list(),
                    'devices': list(self.sync.devices().values()), 'tasks': self.s.tasks(),
                    'conflicts': [],
                    'pending_requests': list(self.s.meta('pending_requests', {}).values()),
                    'capability': {'codex': bool(self.engine.executable), 'mode': 'workspace_agent', 'executors':['codex-appserver'],
                                   'external_writes': '按既有工具授权与原生批准处理',
                                   'feishu': bool(self.feishu_states())}}

    def post(self, path, data):
        if path == '/api/takeover':
            return self.sync.takeover(data.get('request_id'), data.get('expected_token'))
        elif path == '/api/sync':
            if self.s.owner()['can_execute'] and not self.s.meta('sync', {}).get('errors'):
                self.sync.publish()
            return self.sync.sync()
        elif path == '/api/pause':
            if type(data.get('paused')) is not bool:
                raise RunnerError('paused必须为布尔值')
            with self.s.tx():
                self.s.guard()
                self.s.setmeta('paused', data['paused'])
                self.s.setmeta('dirty', True)
            result = {'paused': data['paused']}
        elif path == '/api/handoff':
            self.sync.publish(target=data['target'])
            return {'ownership': self.s.owner()}
        elif path == '/api/storage/cleanup':
            return cleanup(self.s, data.get('days', 14))
        elif path == '/api/storage/compact':
            return compact(self.sync)
        elif path == '/api/shutdown':
            self.stop_event.set()
            if self.http_server:
                threading.Thread(target=self.http_server.shutdown, daemon=True).start()
            return {'stopping': True, 'message': '正在停止 OneSteep 后台服务，任务记录保留'}
        elif path == '/api/device-name':
            return self.sync.rename_device(data.get('name'))
        else:
            raise RunnerError('未知接口')
        # 本地操作已提交，发布失败单独报告，不能诱导用户重复业务操作。
        try:
            self.sync.publish()
        except Exception as e:
            with self.s.tx():
                self.s.setmeta('sync', {'errors': [str(e)], 'last_at': self.s.meta('sync', {}).get('last_at')})
        return result

    def background(self, execute):
        if self.bootstrap:
            while not self.stop_event.is_set():
                try:
                    self.bootstrap()
                    self.bootstrap_ready = True
                    self.feishu_channels.start()
                    break
                except Exception as error:
                    self.sync_runtime_error = str(error)
                    self.stop_event.wait(10)
            if self.stop_event.is_set():
                return
        history_head = None
        maintenance_at = 0.0
        cloud_check_at = 0.0
        while not self.stop_event.is_set():
            try:
                self.feishu_channels.reconcile()
                self.power.refresh()
                self.sync.sync()
                if self.s.owner()['can_execute'] and not self.s.meta('sync', {}).get('errors'):
                    self.sync.publish()
                self.sync.sync()
                current_head = self.s.meta('head')
                if current_head != history_head:
                    self.migrate_history()
                    history_head = current_head
                if self.s.owner()['can_execute'] and not self.s.meta('sync', {}).get('errors') and time.monotonic() - maintenance_at > 3600:
                    try:
                        compact(self.sync)
                        cleanup(self.s, 14)
                        maintenance_at = time.monotonic()
                    except Exception as maintenance_error:
                        with self.s.tx():
                            self.s.setmeta('storage_warning', str(maintenance_error))
                        maintenance_at = time.monotonic()
            except Exception as e:
                self.sync_runtime_error = str(e)
                try:
                    with self.s.tx():
                        self.s.setmeta('sync', {'errors': [str(e)]})
                except Exception:
                    pass  # 磁盘故障时仍保留内存故障状态，不让调度线程静默消失。
            else:
                self.sync_runtime_error = None
            if time.monotonic()-cloud_check_at>30:
                from .cloud import bridge
                head=self.s.meta('head')
                if head:
                    self.cloud_state=bridge(self.sync.shared/'bundles'/(head+'.bundle'))
                cloud_check_at=time.monotonic()
            self.stop_event.wait(30 if self.s.meta('sync', {}).get('errors') else 3)

    def v2_get(self, url, scope=None):
        return api_get(self, url, scope)

    def v2_post(self, path, body, scope=None):
        return api_post(self, path, body, scope)

    def migrate_history(self):
        from .v2.legacy_workspaces import migrate_workspace_references

        self.v2.migrate_legacy_tasks()
        migrate_workspace_references(self.v2, self.direct.registry)

    def serve(self, port=8769, execute=False):
        app = self
        self.execution_enabled = execute
        self.migrate_history()
        from .v2.legacy_roles import migrate_legacy_roles

        migrate_legacy_roles(self.direct.registry, self.legacy_root)
        self.v2.recover_on_boot()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def allowed(self, write=False):
                if self.headers.get('Host') != '127.0.0.1:%d' % self.server.server_port:
                    return False
                origin = self.headers.get('Origin')
                if origin and origin != 'http://127.0.0.1:%d' % self.server.server_port:
                    return False
                if self.headers.get('Sec-Fetch-Site') == 'cross-site':
                    return False
                if not write:
                    return True
                if (self.headers.get('X-Runner-CLI') == '1' and
                        app.auth.authorized(self.headers.get('Authorization', ''), owner_only=True)):
                    return True
                return secrets.compare_digest(self.headers.get('X-Runner-CSRF', ''), app.csrf)

            def send(self, code, data, content_type='application/json; charset=utf-8', *, gzip_encoded=False):
                if not isinstance(data, bytes):
                    data = json.dumps(data, ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header('Content-Type', content_type)
                if gzip_encoded:
                    self.send_header('Content-Encoding', 'gzip')
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Referrer-Policy', 'no-referrer')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
                self.end_headers()
                self.wfile.write(data)

            def stream_v2(self, url):
                from urllib.parse import parse_qs

                try:
                    query = parse_qs(url.query)
                    direct_cursor = max(0, min(app.direct.cursor, int(query.get("direct_after", ["0"])[0])))
                except ValueError:
                    return self.send(400, {"error": "无效的事件位置"})
                finish_on_done = query.get('finish_on_done') == ['1']
                # 单独为 HTTP/1.1 流式响应分块，让 WebKit 可以立即读到单条短事件。
                chunked = self.request_version == 'HTTP/1.1'
                if chunked:
                    self.protocol_version = 'HTTP/1.1'
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Accel-Buffering', 'no')
                if chunked:
                    self.send_header('Transfer-Encoding', 'chunked')
                    self.send_header('Connection', 'close')
                self.end_headers()
                self.connection.settimeout(10)

                def frame(data):
                    self.wfile.write(f'{len(data):x}\r\n'.encode() + data + b'\r\n' if chunked else data)
                    self.wfile.flush()

                revision = -1
                try:
                    while not app.stop_event.is_set() and app.auth.authorized(self.headers.get('Authorization', '')):
                        with app.v2.changes:
                            app.v2.changes.wait_for(
                                lambda: (app.v2.revision != revision or app.direct.cursor != direct_cursor
                                         or app.stop_event.is_set()), timeout=15)
                            latest = app.v2.revision
                            direct_events = app.direct.events_since(direct_cursor)
                        if app.stop_event.is_set():
                            return
                        changed = latest != revision
                        if changed:
                            frame(f'id: {latest}\nevent: change\ndata: {latest}\n\n'.encode())
                            revision = latest
                        for event in direct_events:
                            direct_cursor = event['cursor']
                            if event.get('kind') == 'file_updated':
                                public = {k: v for k, v in event.items() if k != 'scope'}
                                if event.get('scope') not in (None, self.headers.get('X-Runner-Window')):
                                    public.pop('path', None)
                                payload = json.dumps(public, ensure_ascii=False)
                                frame(f'event: file_updated\ndata: {payload}\n\n'.encode())
                            else:
                                payload = json.dumps(event, ensure_ascii=False)
                                frame(f'event: direct\ndata: {payload}\n\n'.encode())
                        # WebKit 偶尔会一直缓冲最后一个短帧。先写完本批次，再结束响应，
                        # 让窗口立即收到轮次终态并按最后游标续订其他活动轮。
                        if finish_on_done and any(event.get('kind') == 'done' for event in direct_events):
                            return
                        if not direct_events and not changed:
                            frame(b': keepalive\n\n')
                except (OSError, TimeoutError):
                    return
                finally:
                    if chunked:
                        try:
                            self.wfile.write(b'0\r\n\r\n')
                            self.wfile.flush()
                        except OSError:
                            pass

            def do_GET(self):
                if not self.allowed():
                    return self.send(403, {'error': '请求来源不允许'})
                url = urlsplit(self.path)
                p = url.path
                if p.startswith('/api/') and not app.auth.authorized(self.headers.get('Authorization', '')):
                    return self.send(401, {'error': '请从Mac App打开任务总览以建立本机会话'})
                if p == '/api/v2/stream':
                    return self.stream_v2(url)
                try:
                    if p == FOREGROUND_PATH:
                        if app.auth.authorized(self.headers.get('Authorization', ''), owner_only=True):
                            return self.send(403, {'error': '请在 OneSteep 中查看前台协作待办'})
                        return self.send(200, app.foreground.list())
                    if p.startswith(FOREGROUND_PATH + '/'):
                        if not app.auth.authorized(self.headers.get('Authorization', ''), owner_only=True):
                            return self.send(403, {'error': '仅原调用者可读取此协作结果'})
                        identifier = p.removeprefix(FOREGROUND_PATH + '/')
                        return self.send(200, app.foreground.get(identifier, self.headers.get('X-Runner-Delegation')))
                    if p.startswith('/api/v2/'):
                        result = app.v2_get(url, self.headers.get("X-Runner-Window"))
                        if isinstance(result, tuple):
                            content, content_type = result
                            return self.send(200, content, content_type)
                        return self.send(200, result)
                    if p == '/api/session':
                        return self.send(200, {'csrf': app.csrf, 'device_id': app.s.device['id']})
                    if p == '/api/state':
                        return self.send(200, app.state())
                    if p == '/api/storage':
                        return self.send(200, cleanup_plan(app.s))
                    files = {'/': 'index.html', '/index.html': 'index.html', '/app.js': 'app.js', '/style.css': 'style.css',
                             '/theme-boot.js': 'theme-boot.js',
                             '/vendor-editor.js': 'vendor-editor.js', '/documents.js': 'documents.js',
                             '/workspace-collaboration.js': 'workspace-collaboration.js', '/feishu-settings.js': 'feishu-settings.js',
                             '/role-workflows.js': 'role-workflows.js', '/role-workflows.css': 'role-workflows.css',
                             '/direct-context.js': 'direct-context.js', '/native-goals.js': 'native-goals.js',
                             '/direct-reading.js': 'direct-reading.js', '/direct-reading.css': 'direct-reading.css',
                             '/direct-aside.js': 'direct-aside.js', '/direct-aside.css': 'direct-aside.css',
                             '/direct-subagents.js': 'direct-subagents.js', '/direct-subagents.css': 'direct-subagents.css',
                             '/direct-library.js': 'direct-library.js', '/direct-library.css': 'direct-library.css',
                             '/direct-questions.js': 'direct-questions.js', '/direct-questions.css': 'direct-questions.css',
                             '/direct-session-sources.js': 'direct-session-sources.js',
                             '/direct-session-sources.css': 'direct-session-sources.css',
                             '/turn-review.js': 'turn-review.js', '/turn-review.css': 'turn-review.css',
                             '/app-icon.png': 'app-icon.png'}
                    if p not in files:
                        return self.send(404, {'error': '页面不存在'})
                    f = app.ui / files[p]
                    if p == '/vendor-editor.js' and (packed := f.with_suffix('.js.gz')).is_file():
                        raw = packed.read_bytes()
                        encodings = self.headers.get('Accept-Encoding', '').lower().split(',')
                        # 仅在明确接受无参数 gzip 时走直传；其他客户端读回同一份 JS。
                        encoded = any(item.strip() == 'gzip' for item in encodings)
                        return self.send(200, raw if encoded else gzip.decompress(raw),
                                         'text/javascript; charset=utf-8', gzip_encoded=encoded)
                    return self.send(200, f.read_bytes(), (mimetypes.guess_type(f.name)[0] or 'application/octet-stream') + '; charset=utf-8')
                except (RunnerError, ValueError) as e:
                    self.send(409, {'error': str(e)})
                except Exception:
                    self.send(500, {'error': '读取失败，请查看本机状态'})

            def do_POST(self):
                path = urlsplit(self.path).path
                exchange = path == '/api/auth/exchange'
                if not self.allowed(write=not exchange):
                    return self.send(403, {'error': '请求来源或本机会话失效，请刷新'})
                owner_endpoints = ('/api/auth/ticket', '/api/v2/files/authorize',
                                   '/api/v2/files/menu-target', '/api/v2/workspaces/bind')
                if not exchange and not app.auth.authorized(self.headers.get('Authorization', ''), owner_only=path in owner_endpoints):
                    return self.send(401, {'error': '本机认证失效，请从Mac App重新打开任务总览'})
                if path == '/api/tasks' or path.startswith(('/api/tasks/', '/api/archive-recovery/', '/api/conflicts/')):
                    return self.send(404, {'error': '未知接口'})
                try:
                    length = int(self.headers.get('Content-Length', '0'))
                    limit = MAX_REPORT_BYTES if path == '/api/v2/report' else 128 * 1024
                    if path in ('/api/v2/files/write', '/api/v2/role-workflows', '/api/v2/workspaces/role-rules'):
                        limit = MAX_DOCUMENT * 6 + 8192
                    if path == '/api/v2/attachments':
                        limit = ((MAX_UPLOAD + 2) // 3) * 4 + 4096
                    if path in ('/api/v2/workspace-collaboration', '/api/v2/settings', '/api/v2/roles'):
                        from .v2.workspace_collaboration import COLLABORATION_CONFIG_LIMIT

                        limit = COLLABORATION_CONFIG_LIMIT + 8192
                    if not 0 < length <= limit or self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                        return self.send(400, {'error': '需要有效大小的JSON请求'})
                    raw = self.rfile.read(length)
                    body = json.loads(raw)
                    if not isinstance(body, dict):
                        raise RunnerError('JSON请求必须是对象')
                    if exchange:
                        return self.send(200, {'token': app.auth.exchange(body.get('ticket'))})
                    if path == '/api/auth/ticket':
                        return self.send(200, {'ticket': app.auth.ticket()})
                    if path == '/api/v2/files/menu-target':
                        return self.send(200, app.direct.files.menu_target(body))
                    if path == '/api/v2/direct/send' and (body.get('collaboration_targets')
                                                          or direct_permission_requires_window(
                                                              body.get('agent'), body.get('permission_mode'))):
                        scope = self.headers.get('X-Runner-Window', '')
                        if (app.auth.authorized(self.headers.get('Authorization', ''), owner_only=True)
                                or self.headers.get('Origin') != f'http://127.0.0.1:{self.server.server_port}'
                                or not consume_mention_grant(app.v2.data_dir, self.headers.get('X-Runner-Mention-Grant', ''), scope, raw)):
                            return self.send(403, {'error': '本机窗口的本次发送凭据无效，请重新发送。'})
                        return self.send(200, app.direct.send(body, scope, window_handoff=True))
                    if path == FOREGROUND_PATH or path.startswith(FOREGROUND_PATH + '/'):
                        owner = app.auth.authorized(self.headers.get('Authorization', ''), owner_only=True)
                        if path == FOREGROUND_PATH:
                            if not owner:
                                return self.send(403, {'error': '此入口只接受本机委派调用者'})
                            return self.send(200, app.foreground.create(body))
                        rest = path.removeprefix(FOREGROUND_PATH + '/')
                        identifier, _, action = rest.partition('/')
                        if body:
                            raise RunnerError('协作状态和取消不接受额外参数')
                        if action == 'confirm':
                            if not owner:
                                return self.send(403, {'error': '此兼容接口只接受本机委派凭据'})
                            return self.send(200, app.foreground.legacy_confirmation_status(identifier))
                        if action == 'cancel':
                            token = self.headers.get('X-Runner-Delegation')
                            return self.send(200, app.foreground.cancel(identifier, token, caller=owner))
                        raise RunnerError('未知前台协作操作')
                    if path.startswith('/api/v2/'):
                        return self.send(200, app.v2_post(path, body, self.headers.get("X-Runner-Window")))
                    if path == '/api/shutdown':
                        return self.send(200, app.post(path, body))
                    if not app.s.lock.acquire(timeout=1):
                        return self.send(503, {'error':'同步正在等待文件，本次操作尚未执行，请稍后重试'})
                    try:
                        self.send(200, app.post(path, body))
                    finally:
                        app.s.lock.release()
                except FileConflict as e:
                    self.send(409, {'error': str(e), 'disk': e.disk})
                except (RunnerError, KeyError, ValueError, TypeError) as e:
                    self.send(409, {'error': str(e)})
                except Exception:
                    self.send(500, {'error': '操作未完成，请刷新状态后核查'})

        server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
        self.http_server = server
        self.thread = threading.Thread(target=self.background, args=(execute,), daemon=True)
        self.thread.start()
        self.workflow_thread = threading.Thread(target=self.workflow_engine.run, daemon=True)
        self.workflow_thread.start()
        if not self.bootstrap:
            self.feishu_channels.start()
        previous = {}
        if threading.current_thread() is threading.main_thread():
            def request_stop(signum, frame):
                self.stop_event.set()
                threading.Thread(target=server.shutdown, daemon=True).start()
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous[sig] = signal.signal(sig, request_stop)
        print(json.dumps({'url': 'http://127.0.0.1:%d' % server.server_port, 'execute': execute}), flush=True)
        try:
            server.serve_forever(poll_interval=0.3)
        finally:
            self.stop_event.set()
            with self.v2.changes:
                self.v2.changes.notify_all()
            self.foreground.close()
            self.direct.close()
            self.workflow_engine.stop()
            self.workflow_thread.join(timeout=5)
            self.thread.join(timeout=10)
            self.feishu_channels.close()
            server.server_close()
            for sig, handler in previous.items():
                signal.signal(sig, handler)

    def feishu_states(self):
        return self.feishu_channels.state()['channels']
