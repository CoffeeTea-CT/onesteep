"""工作区文件菜单只读取已核验的本机对象元数据。"""
from http.client import HTTPConnection
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import quote
from uuid import uuid4

from runner import RunnerError
from runner.server import App
from runner.store import Store
from runner.sync import device_identity
from runner.v2.workspace_files import MAX_DOCUMENT, WorkspaceFiles
from runner.v2.workspace_registry import WorkspaceRegistry


MENU = '/api/v2/files/menu-target'


class FileMenuTargetTests(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory(prefix='file-menu-target-'))).resolve()
        self.root = self.base / 'registry-root'
        self.project = self.base / 'project'
        self.other = self.base / 'other-project'
        self.inbox = self.base / 'Desktop'
        self.data = self.base / 'runner-data'
        for path in (self.root, self.project, self.other, self.inbox, self.data, self.base / 'home'):
            path.mkdir()
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.base / 'home'), 'TMPDIR': str(self.base),
                                                 'CODEX_HOME': str(self.base / 'codex')}, clear=True))
        self.registry = WorkspaceRegistry(self.root, self.data)
        self.registry.bind(str(self.project))
        self.registry.bind(str(self.other))
        self.files = WorkspaceFiles(self.root, registry=self.registry)

    def assert_metadata(self, result, path, *, kind, allowed, can_copy_text):
        info = path.stat()
        self.assertEqual(result, dict(path=str(path.resolve()), kind=kind, allowed=allowed,
                                      can_copy_text=can_copy_text, dev=info.st_dev, ino=info.st_ino))
        self.assertIs(type(result['dev']), int)
        self.assertIs(type(result['ino']), int)

    def test_bound_relative_file_urls_and_size_heuristic_without_reading_or_launching(self):
        notes = self.project / '材料 复核.md'
        notes.write_bytes(b'\xff\x00')
        folder = self.project / 'nested'
        folder.mkdir()
        large = self.project / 'large.txt'
        with large.open('wb') as stream:
            stream.truncate(MAX_DOCUMENT + 1)
        with (patch.object(WorkspaceFiles, '_bytes', side_effect=AssertionError('不读取文件内容')),
              patch('runner.v2.workspace_files.subprocess.run', side_effect=AssertionError('不启动程序'))):
            relative = self.files.menu_target(dict(path='../材料 复核.md', cwd=str(folder)))
            self.assert_metadata(relative, notes, kind='file', allowed=True, can_copy_text=True)
            self.assertEqual(self.files.menu_target(dict(path=notes.as_uri())), relative)
            self.assert_metadata(self.files.menu_target(dict(path=str(folder))), folder,
                                 kind='dir', allowed=True, can_copy_text=False)
            self.assertFalse(self.files.menu_target(dict(path=str(large)))['can_copy_text'])
        self.assertEqual(self.files.allowed_roots, {})

    def test_external_screenshot_zip_and_directory_are_candidates_without_persistent_grant(self):
        with TemporaryDirectory(prefix='file-menu-screenshot-', dir='/tmp') as folder:
            screenshot = Path(folder) / 'screenshot.png'
            screenshot.write_bytes(b'fixture image')
            for path in (str(screenshot), screenshot.as_uri()):
                self.assert_metadata(self.files.menu_target(dict(path=path)), screenshot,
                                     kind='file', allowed=False, can_copy_text=False)
        archive = self.inbox / 'download.zip'
        archive.touch()
        self.assert_metadata(self.files.menu_target(dict(path=str(archive))), archive,
                             kind='file', allowed=False, can_copy_text=False)
        self.assert_metadata(self.files.menu_target(dict(path=str(self.inbox))), self.inbox,
                             kind='dir', allowed=False, can_copy_text=False)
        self.assertEqual(self.files.allowed_roots, {})

    def test_relative_non_markdown_links_keep_workspace_and_unicode_paths(self):
        cwd = self.project / '会话目录'
        cwd.mkdir()
        folder = self.project / '中文 附件'
        folder.mkdir()
        for suffix in ('xlsx', 'xls', 'csv', 'pdf', 'docx', 'pptx'):
            with self.subTest(suffix=suffix):
                file = folder / f'日报.{suffix}'
                file.touch()
                relative = f'../{folder.name}/{file.name}'
                expected = self.files.menu_target(dict(path=file.as_uri()))
                self.assert_metadata(expected, file, kind='file', allowed=True, can_copy_text=suffix == 'csv')
                for raw in (relative, quote(relative)):
                    self.assertEqual(self.files.menu_target(dict(path=raw, cwd=str(cwd))), expected)

    def test_existing_drag_scope_is_preserved_but_metadata_cannot_grant_read_permission(self):
        text = self.inbox / 'note.txt'
        text.write_text('夹具文本')
        scope = str(uuid4())
        self.assertFalse(self.files.menu_target(dict(path=str(text), scope=scope))['allowed'])
        with self.assertRaisesRegex(RunnerError, 'Finder'):
            self.files.read(str(text), scope)
        self.files.authorize(scope, [str(text)])
        saved = self.files.allowed_roots.copy()
        self.assertTrue(self.files.menu_target(dict(path='note.txt', cwd=str(self.inbox), scope=scope))['allowed'])
        self.assertEqual(self.files.read(str(text), scope)['content'], '夹具文本')
        self.assertFalse(self.files.menu_target(dict(path=str(text), scope=str(uuid4())))['allowed'])
        self.assertEqual(self.files.allowed_roots, saved)

    def test_relative_cross_scope_or_unbound_cwd_can_never_get_external_candidate(self):
        outside = self.inbox / 'private.txt'
        outside.touch()
        other = self.other / 'valid-file.txt'
        other.touch()
        (self.project / 'notes.txt').touch()
        with self.assertRaisesRegex(RunnerError, '相对链接'):
            self.files.menu_target(dict(path='../Desktop/private.txt', cwd=str(self.project)))
        with self.assertRaisesRegex(RunnerError, '授权范围'):
            self.files.menu_target(dict(path='../other-project/valid-file.txt', cwd=str(self.project)))
        with self.assertRaises(RunnerError):
            self.files.menu_target(dict(path='private.txt', cwd=str(self.inbox)))
        with self.assertRaises(RunnerError):
            self.files.menu_target(dict(path='../project/notes.txt'))
        self.assertTrue(self.files.menu_target(dict(path=str(other)))['allowed'])

    def test_protected_packages_symlinks_hardlinks_and_special_files_are_rejected(self):
        hidden = self.project / '.agent/private'
        hidden.mkdir(parents=True)
        secret = hidden / 'private.txt'
        secret.touch()
        private_db = self.data / 'runner.db'
        private_db.touch()
        package = self.inbox / 'Executable.app/Contents'
        package.mkdir(parents=True)
        bundle_item = package / 'sample.txt'
        bundle_item.touch()
        external = self.inbox / 'ordinary.md'
        external.touch()
        alias = self.inbox / 'alias.md'
        alias.symlink_to(external)
        protected_alias = self.project / 'unsafe.md'
        protected_alias.symlink_to(secret)
        safe_in_workspace = self.project / 'safe.md'
        safe_in_workspace.touch()
        package_alias = package / 'alias.md'
        package_alias.symlink_to(safe_in_workspace)
        encoded_package_alias = str(package_alias).replace('.app', '%2eapp')
        linked = self.project / 'hard.md'
        os.link(secret, linked)
        pipe = self.project / 'my-fifo'
        os.mkfifo(pipe)
        for path in (secret, private_db, self.data, self.data.parent, package.parent, bundle_item, alias,
                     protected_alias, package_alias, encoded_package_alias, linked, pipe, self.inbox / 'missing'):
            with self.subTest(path=path.name if isinstance(path, Path) else 'encoded package'), self.assertRaises(RunnerError):
                self.files.menu_target(dict(path=str(path)))
        self.assertEqual(self.files.allowed_roots, {})

    def test_remote_url_noncanonical_fallback_and_unsafe_scope_are_rejected(self):
        file = self.inbox / 'candidate.txt'
        file.touch()
        for body in (dict(path='file://otherhost/tmp/candidate.txt'), dict(path='file:///tmp/%00'),
                     dict(path=str(file), scope='not-a-window'),
                     dict(path=str(self.inbox / '..' / self.inbox.name / file.name)),
                     dict(path=str(file), mode='run')):
            with self.subTest(body=body), self.assertRaises(RunnerError):
                self.files.menu_target(body)


class FileMenuTargetHTTPTests(TestCase):
    def test_route_requires_owner_and_existing_origin_and_csrf_protection(self):
        base = Path(self.enterContext(TemporaryDirectory(prefix='file-menu-http-'))).resolve()
        root, data, home = base / 'root', base / 'runner-data', base / 'home'
        root.mkdir()
        data.mkdir()
        home.mkdir()
        self.enterContext(patch.dict(os.environ, {'HOME': str(home), 'TMPDIR': str(base),
                                                 'CODEX_HOME': str(base / 'codex')}, clear=True))
        file = base / 'external.zip'
        file.touch()
        store = Store(data, device_identity(data, 'file-menu-test'), root)
        self.addCleanup(store.db.close)
        app = App(store, Mock(), Mock(executable=None), root)
        app.background = lambda execute: None
        app.execution_loop = lambda: None
        thread = Thread(target=app.serve, kwargs={'port': 0}, daemon=True)
        thread.start()
        deadline = monotonic() + 5
        while app.http_server is None and monotonic() < deadline:
            sleep(.02)
        self.assertIsNotNone(app.http_server)
        self.addCleanup(thread.join, 5)
        self.addCleanup(app.http_server.shutdown)
        port = app.http_server.server_port

        def post(path, auth, body, headers=None):
            client = HTTPConnection('127.0.0.1', port, timeout=5)
            metadata = {'Content-Type': 'application/json'}
            if auth:
                metadata['Authorization'] = f'Bearer {auth}'
            metadata.update(headers or {})
            try:
                client.request('POST', path, json.dumps(body), metadata)
                response = client.getresponse()
                return response.status, json.loads(response.read())
            finally:
                client.close()

        owner = app.auth.owner
        csrf = {'X-Runner-CSRF': app.csrf}
        status, issued = post('/api/auth/ticket', owner, {}, csrf)
        self.assertEqual(status, 200, issued)
        status, window = post('/api/auth/exchange', None, issued)
        self.assertEqual(status, 200, window)
        body = dict(path=str(file))
        self.assertEqual(post(MENU, window['token'], body, csrf)[0], 401)
        self.assertEqual(post(MENU, owner, body)[0], 403)
        self.assertEqual(post(MENU, owner, body, {**csrf, 'Origin': 'https://fixture.invalid'})[0], 403)
        self.assertEqual(post(MENU, owner, body, {**csrf, 'Host': 'fixture.invalid'})[0], 403)
        status, result = post(MENU, owner, body, {'X-Runner-CLI': '1'})
        self.assertEqual(status, 200, result)
        self.assertEqual(result, dict(path=str(file), kind='file', can_copy_text=False, allowed=False,
                                      dev=file.stat().st_dev, ino=file.stat().st_ino))
        self.assertEqual(app.direct.files.allowed_roots, {})
