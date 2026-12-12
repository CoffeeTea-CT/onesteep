"""统一的 HTTP 上报与本机 WAL 补写。"""
from contextlib import closing
import errno
from http.client import IncompleteRead, RemoteDisconnected
import json
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import ProxyHandler, Request, build_opener

from ..auth import owner_token
from ..util import RunnerError, uid
from .store_v2 import V2Store

DEFAULT_DATA_DIR = Path.home() / 'Library/Application Support/Steep/Runner'
BASE_URL = 'http://127.0.0.1:8769'
MAX_REPORT_BYTES = 8 * 1024 * 1024


def _connection_lost(error):
    return isinstance(error, (TimeoutError, RemoteDisconnected, IncompleteRead)) or (
        isinstance(error, OSError) and error.errno in {
            errno.ECONNREFUSED, errno.ECONNRESET, errno.ETIMEDOUT, errno.EPIPE,
        })


class CTClient:
    def __init__(self, data_dir, workspace):
        self.data_dir = Path(data_dir).resolve()
        self.workspace = Path(workspace).resolve()
        try:
            self.device = json.loads((self.data_dir / 'device.json').read_text(encoding='utf-8'))
        except FileNotFoundError as exc:
            raise RunnerError('请先打开 OneSteep 注册本机设备') from exc
        self.headers = {'Authorization': 'Bearer ' + owner_token(self.device), 'X-Runner-CLI': '1'}
        self.opener = build_opener(ProxyHandler({}))

    def _http(self, path, body=None):
        request = Request(BASE_URL + path, data=body, headers=self.headers)
        if body is not None:
            request.add_header('Content-Type', 'application/json')
        try:
            with self.opener.open(request, timeout=2) as response:
                return json.load(response)
        except HTTPError as exc:
            with closing(exc):
                try:
                    message = json.load(exc).get('error') or f'HTTP {exc.code}'
                except (ValueError, AttributeError):
                    message = f'HTTP {exc.code}'
            raise RunnerError(message) from exc

    def _local(self, handler):
        store = V2Store(self.data_dir, self.device, self.workspace)
        with closing(store.db):
            store.migrate_legacy_tasks()
            return handler(store)

    def _request(self, path, fallback, body=None):
        try:
            return self._http(path, body)
        except URLError as exc:
            if not _connection_lost(exc.reason):
                raise
        except (OSError, IncompleteRead) as exc:
            if not _connection_lost(exc):
                raise
        return self._local(fallback)

    def report(self, operation, *, report_id=None, **arguments):
        request_id = report_id or uid()
        body = json.dumps(dict(operation=operation, arguments=arguments, request_id=request_id),
                          ensure_ascii=False).encode()
        if len(body) > MAX_REPORT_BYTES:
            raise RunnerError('上报 JSON 超过 8 MiB')
        return self._request('/api/v2/report', lambda store: store.report(operation, arguments, request_id), body)

    def status(self):
        return self._request('/api/v2/state', lambda store: dict(
            service_ready=False, transport='sqlite', schema_version=2, device_id=self.device['id'],
            tasks=store.list_tasks(),
        ))

    def doctor(self):
        state = self.status()
        return {'service_ready': state['service_ready'], 'transport': state['transport'],
                'data_dir': str(self.data_dir), 'device_id': self.device['id'],
                'database_exists': (self.data_dir / 'runner.db').is_file(),
                'workspace_entry_readable': (self.workspace / '.agent/workspace-entry.md').is_file(),
                'schema_version': state['schema_version']}

    def tasks(self, limit=None):
        suffix = '?' + urlencode({'limit': limit}) if limit is not None else ''
        return self._request('/api/v2/tasks' + suffix, lambda store: store.list_tasks(limit))

    def show(self, task_id):
        return self._request('/api/v2/tasks/' + quote(task_id, safe=''), lambda store: store.get_task_detail(task_id))
