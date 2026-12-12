"""本机文档接口。外部授权只由原生 Finder 路径登记，并按直接对话隔离。"""
import base64
from collections import deque
from contextlib import contextmanager
import hashlib
import mimetypes
import os
from pathlib import Path
import re
import stat
import subprocess
import unicodedata
from uuid import uuid4
from threading import Lock
from urllib.parse import unquote, urlsplit

from ..util import RunnerError

MAX_DOCUMENT = 4 * 1024 * 1024
MARKDOWN = {'.md', '.markdown'}
TEXT = MARKDOWN | {'.txt', '.text', '.log', '.csv', '.tsv', '.json', '.yaml', '.yml',
                   '.toml', '.xml', '.html', '.css', '.scss', '.less', '.js', '.ts', '.py', '.sh',
                   '.sql', '.mmd', '.go', '.tsx', '.jsx', '.mjs', '.cjs', '.vue', '.svelte',
                   '.java', '.kt', '.kts', '.rs', '.swift', '.c', '.cc', '.cpp', '.h', '.hpp',
                   '.cs', '.rb', '.php', '.proto', '.graphql', '.gql', '.ini', '.conf',
                   '.dockerfile', '.lock', '.jsonl', '.lua', '.r', '.tf', '.gradle', '.properties'}
SCOPE = re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')
SECRET = re.compile(r'(?:^|[._-])(?:credentials?|secrets?|tokens?|passwords?|keychain|api[_-]?keys?)(?:[._-]|$)')
MENU_PACKAGES = ('.app', '.appex', '.bundle', '.framework', '.kext', '.plugin', '.xpc',
                 '.prefpane', '.qlgenerator', '.mdimporter', '.systemextension', '.service',
                 '.workflow', '.rtfd', '.pages', '.numbers', '.key', '.xcworkspace', '.xcodeproj', '.xcarchive')
_MAC_PATH_ALIASES = ((Path('/tmp'), Path('/private/tmp')), (Path('/var'), Path('/private/var')))


class FileConflict(RunnerError):
    def __init__(self, disk):
        super().__init__('磁盘文件已更新')
        self.disk = disk


class _PathAuthorizationRequired(RunnerError):
    def __init__(self, path, canonical):
        super().__init__('请先从 Finder 拖入外部文件或目录')
        self.path, self.canonical = path, canonical


def protected(path):
    parts = [part.casefold() for part in path.parts]
    return (any(a == '.agent' and b == 'private' for a, b in zip(parts, parts[1:]))
            or any(part in {'runner-sync', '.git', '.ssh', '.aws', '.gnupg', '.gemini', '.codex',
                        '.claude', '.dsh', '.antigravity_cockpit', '.netrc', '.npmrc', '.pypirc', 'auth.json', 'oauth.json', 'htpasswd', '.htpasswd', 'keychains', 'keyrings',
                        'id_rsa', 'id_ed25519', 'id_ecdsa', 'authorized_keys', 'keychain'}
               or part.startswith('.env') or SECRET.search(part)
               or part.endswith(('.pem', '.p12', '.pfx', '.key', '.keychain-db'))
               for part in parts))


class WorkspaceFiles:
    def __init__(self, root, notify=None, *, registry=None):
        self.root = Path(root).resolve()
        self.notify = notify
        self.registry = registry
        self.sync_directory = getattr(registry, 'sync_directory', None)
        self.allowed_roots = {}
        self.lock = Lock()

    @staticmethod
    def _path(raw):
        if not isinstance(raw, str) or not raw or len(raw) > 8192 or '\0' in raw:
            raise RunnerError('文件路径无效')
        if raw.startswith('file://'):
            url = urlsplit(raw)
            if url.netloc not in ('', 'localhost'):
                raise RunnerError('只接受本机文件路径')
            raw = unquote(url.path)
        return Path(raw).expanduser()

    def _protected(self, path):
        return protected(path) or (self.sync_directory is not None and path.is_relative_to(self.sync_directory))

    def _resolve(self, raw, scope=None, cwd=None, *, include_lexical=False):
        path = self._path(raw)
        if not path.is_absolute():
            base = self._resolve(cwd, scope) if cwd else self.root
            path = base / path
        canonical = path.resolve()
        if not canonical.exists() and '%' in str(path):
            decoded = Path(unquote(str(path)))
            if decoded.exists():
                path, canonical = decoded, decoded.resolve()
        if self._protected(path) or self._protected(canonical):
            raise RunnerError('此路径包含受保护的目录或文件')
        if self.registry and canonical.is_relative_to(self.registry.data_dir):
            raise RunnerError('此路径属于 App 私有数据')
        roots = self.allowed_roots.get(scope, ()) if isinstance(scope, str) else ()
        if self._workspace_root(path if self.registry else canonical) is None and not any(canonical.is_relative_to(root) for root in roots):
            raise _PathAuthorizationRequired(path, canonical)
        return (path, canonical) if include_lexical else canonical

    def _workspace_root(self, path):
        if self.registry is None:
            return self.root if path.is_relative_to(self.root) else None
        workspace = self.registry.for_path(path)
        return Path(workspace['path']) if workspace else None

    def _menu_root(self, path, scope):
        root = self._workspace_root(path)
        if root is not None:
            return root
        roots = self.allowed_roots.get(scope, ()) if scope else ()
        return max((root for root in roots if path.is_relative_to(root)),
                   key=lambda root: len(root.parts), default=None)

    @staticmethod
    def _menu_check_package(path):
        if any(part.casefold().endswith(MENU_PACKAGES) for part in path.parts):
            raise RunnerError('不能将应用或文档包及其内部路径用作菜单目标')

    @staticmethod
    def _menu_literal(path, canonical):
        if '..' in path.parts:
            return False
        if path == canonical:
            return True
        return any(path.is_relative_to(alias) and alias.resolve() == destination
                   and destination / path.relative_to(alias) == canonical
                   for alias, destination in _MAC_PATH_ALIASES)

    def menu_target(self, body):
        """只检查目标身份。调用方以原生选择器另行确认未授权的绝对路径。"""
        if not isinstance(body, dict) or set(body) - {'path', 'cwd', 'scope'}:
            raise RunnerError('菜单目标参数无效')
        scope, cwd = body.get('scope'), body.get('cwd')
        if scope not in (None, '') and (not isinstance(scope, str) or not SCOPE.fullmatch(scope)):
            raise RunnerError('菜单目标的窗口标识无效')
        if cwd is not None and cwd != '':
            self._path(cwd)
        raw = body.get('path')
        original = self._path(raw)
        relative = not original.is_absolute()
        allowed = True
        try:
            if relative:
                base = self._resolve(cwd or str(self.root), scope)
                base_root = self._menu_root(base, scope)
                if not base.is_dir() or base_root is None:
                    raise RunnerError('相对链接需要已授权的工作目录')
                original = base / original
                raw = str(original)
            try:
                lexical, path = self._resolve(raw, scope, include_lexical=True)
            except _PathAuthorizationRequired as request:
                if relative:
                    raise RunnerError('相对链接超出已授权的工作目录') from None
                if not self._menu_literal(request.path, request.canonical):
                    raise RunnerError('未授权的链接或非规范路径不能用作菜单目标') from None
                lexical, path = request.path, request.canonical
                allowed = False
            if relative and not path.exists():
                path = self._resolve_agent_reference(body['path'], lexical, path, scope)
            if relative and self._menu_root(path, scope) != base_root:
                raise RunnerError('相对链接超出当前工作目录的授权范围')
            self._menu_check_package(original)
            self._menu_check_package(lexical)
            self._menu_check_package(path)
            if path == Path(path.anchor):
                raise RunnerError('文件系统根目录不能用作菜单目标')
            with self._parent(path) as parent:
                info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                if self.registry and self.registry.data_dir.is_relative_to(path):
                    raise RunnerError('此目录包含 App 私有数据')
                kind = 'dir'
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                kind = 'file'
            else:
                raise RunnerError('仅支持普通文件或目录，链接及特殊文件不可用')
        except (OSError, RuntimeError, ValueError):
            raise RunnerError('菜单目标不存在、已变更或无法访问') from None
        return dict(path=str(path), kind=kind,
                    can_copy_text=kind == 'file' and self._editable(path) and info.st_size <= MAX_DOCUMENT,
                    allowed=allowed, dev=int(info.st_dev), ino=int(info.st_ino))

    def authorize(self, scope, paths):
        if not isinstance(scope, str) or not SCOPE.fullmatch(scope) or not isinstance(paths, list) or len(paths) > 32:
            raise RunnerError('原生拖拽登记无效')
        items, roots = [], set()
        for raw in paths:
            path = self._path(raw)
            if not path.is_absolute() or self._protected(path):
                raise RunnerError('无法授权受保护路径')
            canonical = path.resolve()
            if self._protected(canonical) or not (canonical.is_dir() or canonical.is_file()):
                raise RunnerError('无法授权此路径')
            if self.registry and (canonical.is_relative_to(self.registry.data_dir) or
                                  self.registry.data_dir.is_relative_to(canonical)
                                  or (self.sync_directory is not None and self.sync_directory.is_relative_to(canonical))):
                raise RunnerError('无法授权包含 App 私有数据的路径')
            kind = 'dir' if canonical.is_dir() else 'file'
            root = canonical if kind == 'dir' else canonical.parent
            if self._workspace_root(root) is None:
                roots.add(root)
            items.append(dict(path=str(canonical), name=canonical.name, kind=kind))
        with self.lock:
            if scope not in self.allowed_roots and len(self.allowed_roots) >= 128:
                self.allowed_roots.pop(next(iter(self.allowed_roots)))
            self.allowed_roots[scope] = frozenset((*self.allowed_roots.get(scope, ()), *roots))
        return items

    def forget_workspace(self, workspace):
        with self.lock:
            for scope, roots in self.allowed_roots.items():
                self.allowed_roots[scope] = frozenset(root for root in roots
                    if not (root.is_relative_to(workspace) or workspace.is_relative_to(root)))

    def context(self, paths, scope=None, *, project_cwd=None, workspace_root=None, workspace=None):
        if not isinstance(paths, list) or len(paths) > 32:
            raise RunnerError('每轮最多附加 32 个文件或目录')
        values = {}
        for item in paths:
            if not isinstance(item, dict) or item.get('kind') not in ('dir', 'file'):
                raise RunnerError('附加路径类型无效')
            path = self._resolve(item.get('path'), scope)
            kind = item['kind']
            if not (path.is_dir() if kind == 'dir' else path.is_file()):
                raise RunnerError('附加路径不存在或类型已变化')
            if item.get('project_workspace') is not None or item.get('project_identity') is not None:
                self._project_attachment(item, path, project_cwd, workspace_root, workspace)
            values[path] = kind
        return list(values.items())

    def _project_attachment(self, item, path, cwd, root, workspace):
        try:
            info = path.stat(follow_symlinks=False)
        except OSError:
            raise RunnerError('项目文件已移动或更换，请重新选择') from None
        if (not stat.S_ISREG(info.st_mode) or item.get('kind') != 'file' or path != self._path(item.get('path'))
                or f'{info.st_dev}:{info.st_ino}' != item.get('project_identity')
                or (cwd is not None and not path.is_relative_to(Path(cwd)))
                or (root is not None and self._workspace_root(path) != Path(root))
                or (workspace is not None and item.get('project_workspace') != workspace)):
            raise RunnerError('项目文件已移动、替换或不在当前会话目录，请重新选择')

    def search_project(self, cwd, workspace_root, query):
        cwd, workspace_root = Path(cwd).resolve(), Path(workspace_root).resolve()
        if not cwd.is_dir() or not cwd.is_relative_to(workspace_root) or self._protected(cwd):
            return []
        def normalize(value):
            return unicodedata.normalize('NFC', value).casefold()
        term = normalize(query.strip()).removeprefix('./')
        if not term or len(term) > 120:
            return []
        skipped = {'node_modules', 'vendor', '__pycache__', 'dist', 'build', 'target'}
        boundaries = set(self.registry.descendant_boundaries(cwd)) if self.registry else set()
        directories = deque([cwd])
        matches = []
        inspected = 0
        while directories and inspected < 6000:
            directory = directories.popleft()
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        inspected += 1
                        if inspected > 6000:
                            break
                        if entry.name.startswith('.') or entry.name in skipped or entry.is_symlink():
                            continue
                        candidate = Path(entry.path)
                        if candidate in boundaries or self._protected(candidate) or (
                                self.registry and candidate.is_relative_to(self.registry.data_dir)):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            directories.append(candidate)
                        elif entry.is_file(follow_symlinks=False):
                            relative = candidate.relative_to(cwd).as_posix()
                            name = normalize(entry.name)
                            if term in normalize(relative):
                                order = 0 if name.startswith(term) else 1 if term in name else 2
                                matches.append((order, relative, candidate))
            except OSError:
                continue
        result = []
        for _, relative, candidate in sorted(matches):
            try:
                path = self._resolve(str(candidate))
                if path != candidate or not path.is_file():
                    continue
                if self.registry and self._workspace_root(path) != workspace_root:
                    continue
            except (OSError, RuntimeError, RunnerError):
                continue
            try:
                info = path.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    continue
            except OSError:
                continue
            result.append(dict(kind='file', path=str(path), name=path.name, relative=relative,
                               identity=f'{info.st_dev}:{info.st_ino}'))
            if len(result) == 12:
                break
        return result

    def validate_context(self, paths, scope=None):
        if not isinstance(paths, list) or len(paths) > 32:
            raise RunnerError('每轮最多附加 32 个文件或目录')
        result = []
        for item in paths:
            try:
                self.context([item], scope)
                result.append(None)
            except (OSError, RuntimeError, RunnerError) as problem:
                result.append(str(problem))
        return result

    def _document(self, raw, scope=None, cwd=None, *, write=False, reference=False):
        lexical, path = self._resolve(raw, scope, cwd, include_lexical=True)
        try:
            path.stat()
        except FileNotFoundError:
            if reference:
                path = self._resolve_agent_reference(raw, lexical, path, scope)
                if not path.exists():
                    path = self._resolve_markdown_reference(raw, lexical, path, scope)
        except OSError as exc:
            message = '无法访问 Markdown 文件' if path.suffix.lower() in MARKDOWN else '无法访问文件'
            raise RunnerError(message) from exc
        if reference and path.is_dir():
            return path
        if not path.is_file():
            if path.suffix.lower() in MARKDOWN:
                raise RunnerError(f'找不到 Markdown 文件：{path}')
            raise RunnerError('请选择现有文本文件')
        if not self._editable(path) and (write or self._workspace_root(path) is None):
            raise RunnerError('此文件类型仅支持工作区内预览')
        return path

    @staticmethod
    def _has_symlink_component(path):
        current = Path(path.anchor)
        for part in path.parts[1:]:
            current /= part
            if current.is_symlink():
                return True
        return False

    def _resolve_agent_reference(self, raw, lexical, unresolved, scope):
        parts = self._path(raw).parts
        if not (len(parts) == 2 and raw == '/'.join(parts)):
            return unresolved
        group, name = parts
        if (group not in {'workflows', 'skills'} or name.startswith('.')
                or (group == 'workflows' and Path(name).suffix.lower() not in MARKDOWN)
                or self._has_symlink_component(lexical)):
            return unresolved
        workspace = self._workspace_root(unresolved)
        if workspace is None:
            return unresolved
        candidate = workspace / '.agent' / group / name
        if group == 'skills':
            candidate /= 'SKILL.md'
        if (self._has_symlink_component(candidate) or not candidate.is_file()
                or self._workspace_root(candidate) != workspace):
            return unresolved
        return self._resolve(str(candidate), scope)

    def _resolve_markdown_reference(self, raw, lexical, unresolved, scope):
        reference = self._path(raw)
        if (raw != reference.name or reference.suffix.lower() not in MARKDOWN
                or self._has_symlink_component(lexical)):
            return unresolved

        workspace = self._workspace_root(unresolved)
        if workspace is None:
            return unresolved
        root = Path(workspace)
        try:
            if not root.is_dir() or root.resolve(strict=True) != root:
                return unresolved
        except (OSError, RuntimeError, ValueError):
            return unresolved

        boundaries = set()
        if self.registry:
            boundaries = {Path(path) for path in self.registry.descendant_boundaries(root)}
            boundaries.add(Path(self.registry.data_dir))

        def skip_directory(path):
            name = path.name.casefold()
            return (name.startswith('.') or self._protected(path)
                    or any(name.endswith(package) for package in MENU_PACKAGES)
                    or any(path == boundary or path.is_relative_to(boundary) for boundary in boundaries))

        def inaccessible_directory(error):
            raise RunnerError('工作区中有无法检查的目录，无法确认文件名唯一') from error

        matches = []
        for directory, names, files in os.walk(root, topdown=True, onerror=inaccessible_directory,
                                                followlinks=False):
            current = Path(directory)
            names[:] = [name for name in names
                        if not (current / name).is_symlink() and not skip_directory(current / name)]
            for name in files:
                if name != reference.name or name.startswith('.'):
                    continue
                candidate = current / name
                try:
                    canonical = candidate.resolve(strict=True)
                    info = candidate.lstat()
                    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                            or self._protected(candidate) or self._protected(canonical) or canonical != candidate
                            or (self.registry and canonical.is_relative_to(self.registry.data_dir))):
                        continue
                    if self._resolve(str(candidate), scope) != candidate:
                        raise RunnerError('文件位置已变化，请重新打开链接')
                except _PathAuthorizationRequired:
                    continue
                except (OSError, RuntimeError, ValueError) as exc:
                    raise RunnerError('工作区内有文件无法核验，无法确认文件名唯一') from exc
                matches.append(candidate)
                if len(matches) > 1:
                    raise RunnerError(f'工作区内存在多个同名文件：{reference.name}，请提供完整相对路径')

        if len(matches) == 1:
            return matches[0]
        raise RunnerError(f'工作区内找不到该 Markdown 文件：{reference.name}')

    @staticmethod
    def _editable(path):
        return path.suffix.lower() in TEXT

    @staticmethod
    @contextmanager
    def _parent(path):
        # 从根目录逐级打开目录，避免校验后调换上级链接并将 I/O 引到授权目录外。
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(path.anchor, flags)
        try:
            for part in path.parts[1:-1]:
                next_fd = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = next_fd
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _bytes(parent, name, limit):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise RunnerError('只允许读取普通文件')
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise RunnerError('文件超过大小上限')
        return data, info

    def _read(self, path, parent):
        data, info = self._bytes(parent, path.name, MAX_DOCUMENT)
        if b'\0' in data:
            raise RunnerError('文档必须是 UTF-8 文本')
        try:
            content = data.decode('utf-8')
        except UnicodeDecodeError:
            raise RunnerError('文档必须是 UTF-8 文本') from None
        workspace_root = self._workspace_root(path)
        return dict(path=str(path), name=path.name, content=content, editable=self._editable(path),
                    relative_path=str(path.relative_to(workspace_root)) if workspace_root else str(path),
                    sha256=hashlib.sha256(data).hexdigest(), mtime_ms=info.st_mtime_ns // 1_000_000,
                    size_bytes=len(data))

    def read(self, path, scope=None, cwd=None):
        path = self._document(path, scope, cwd, reference=True)
        if path.is_dir():
            target = self.menu_target(dict(path=str(path), scope=scope))
            if target['allowed'] and target['kind'] == 'dir':
                return dict(path=target['path'], kind='directory')
            raise RunnerError('请选择已授权的目录')
        with self._parent(path) as parent:
            return self._read(path, parent)

    def write(self, body, scope=None):
        content, expected = body.get('content'), body.get('expected_sha256')
        if not isinstance(content, str) or '\0' in content or not isinstance(expected, str) or not re.fullmatch('[0-9a-f]{64}', expected):
            raise RunnerError('内容或 SHA-256 无效')
        data = content.encode('utf-8')
        if len(data) > MAX_DOCUMENT:
            raise RunnerError('文档超过 4 MiB')
        with self.lock:
            path = self._document(body.get('path'), scope, write=True)
            with self._parent(path) as parent:
                current = self._read(path, parent)
                if current['sha256'] != expected:
                    raise FileConflict(current)
                if current['content'] == content:
                    return {key: current[key] for key in ('sha256', 'mtime_ms')}
                temporary = '.runner-doc-' + uuid4().hex
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
                try:
                    with os.fdopen(fd, 'wb') as stream:
                        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                        os.fchmod(stream.fileno(), stat.S_IMODE(info.st_mode) & 0o777)
                        stream.write(data)
                        stream.flush()
                        os.fsync(stream.fileno())
                    latest = self._read(path, parent)
                    if latest['sha256'] != expected:
                        raise FileConflict(latest)
                    os.replace(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent)
                    result = dict(sha256=hashlib.sha256(data).hexdigest(),
                                  mtime_ms=os.stat(path.name, dir_fd=parent).st_mtime_ns // 1_000_000)
                finally:
                    try:
                        os.unlink(temporary, dir_fd=parent)
                    except FileNotFoundError:
                        pass
        if self.notify:
            self.notify('file_updated', path=str(path), scope=scope if self._workspace_root(path) is None else None)
        return result

    def image(self, raw, scope=None):
        path = self._resolve(raw, scope)
        mime = mimetypes.guess_type(path)[0]
        if mime not in {'image/png', 'image/jpeg', 'image/gif', 'image/webp', 'image/avif'}:
            raise RunnerError('请选择支持的图片')
        with self._parent(path) as parent:
            data, _ = self._bytes(parent, path.name, 20 * 1024 * 1024)
        if not data:
            raise RunnerError('图片为空')
        return f'data:{mime};base64,' + base64.b64encode(data).decode()

    def open(self, body, scope=None):
        mode = body.get('mode')
        if mode == 'directory':
            target = self.menu_target(dict(path=body.get('path'), scope=scope))
            if not target['allowed'] or target['kind'] != 'dir':
                raise RunnerError('请选择已授权的目录')
            if subprocess.run(['/usr/bin/open', target['path']], capture_output=True, timeout=5).returncode:
                raise RunnerError('macOS 未能打开目录')
            return {'opened': True}
        path = self._document(body.get('path'), scope)
        if mode not in ('finder', 'default'):
            raise RunnerError('请选择打开方式')
        with self._parent(path) as parent:
            self._read(path, parent)
        args = ['-R'] if mode == 'finder' else []
        if subprocess.run(['/usr/bin/open', *args, str(path)], capture_output=True, timeout=5).returncode:
            raise RunnerError('macOS 未能打开文档')
        return {'opened': True}
