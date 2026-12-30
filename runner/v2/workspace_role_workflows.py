"""本机登记工作区的 Markdown 流程，供设置页和原生命令共同读取。"""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
from uuid import uuid4

from ..collaboration_matrix import BOT_ROLE_ID, bot_roles_for
from ..util import RunnerError, process_lock
from .legacy_roles import LEGACY_CONFIG_DIRECTORY
from .workspace_collaboration import _config_directory, _workspace_directory, effective_collaboration
from .workspace_files import MARKDOWN, MAX_DOCUMENT, WorkspaceFiles, protected

CATALOG_DIR = 'role-workflows'
LEGACY_INDEX = 'workflows.json'
INDEX_LIMIT = 256 * 1024
MAX_WORKFLOWS = 100
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
ROLE_REF = re.compile(r'(?<![A-Za-z0-9_@\\])@role:([A-Za-z0-9_-]+|[^\W\d_][\w-]*)')


def _id(value):
    if not isinstance(value, str) or not BOT_ROLE_ID.fullmatch(value):
        raise RunnerError('流程 ID 须以小写字母开头，最多 32 个字母、数字、短横线或下划线')
    return value


def _entry(value):
    if not isinstance(value, dict) or set(value) != {'id', 'title', 'path'}:
        raise RunnerError('流程登记须包含 ID、标题和 Markdown 路径')
    key, title, raw = _id(value['id']), value['title'], value['path']
    if not isinstance(title, str) or not title.strip() or len(title) > 100 or any(ord(c) < 32 for c in title):
        raise RunnerError('流程标题须为 1 到 100 个单行字符')
    if not isinstance(raw, str) or not raw or len(raw) > 2048 or '\\' in raw or any(ord(c) < 32 for c in raw):
        raise RunnerError('流程须使用相对于已绑定工作区的 Markdown 路径')
    relative = PurePosixPath(raw)
    if (relative.is_absolute() or relative.as_posix() != raw or '..' in relative.parts or protected(relative)
            or relative.suffix.lower() not in MARKDOWN):
        raise RunnerError('流程须使用相对于已绑定工作区的 Markdown 路径')
    return dict(id=key, title=title.strip(), path=raw)


def _index(directory, name):
    if directory is None:
        return [], None
    try:
        raw, _ = WorkspaceFiles._bytes(directory, name, INDEX_LIMIT)
    except FileNotFoundError:
        return [], None
    try:
        doc = json.loads(raw)
        if (not isinstance(doc, dict) or set(doc) != {'version', 'workflows'}
                or type(doc['version']) is not int or doc['version'] != 1
                or not isinstance(doc['workflows'], list) or len(doc['workflows']) > MAX_WORKFLOWS):
            raise ValueError()
    except (ValueError, UnicodeError) as exc:
        raise RunnerError(f'无法读取流程登记文件 {name}') from exc
    entries = [_entry(item) for item in doc['workflows']]
    if (len({item['id'] for item in entries}) != len(entries)
            or len({item['path'].casefold() for item in entries}) != len(entries)):
        raise RunnerError('流程登记包含重复的 ID 或文件路径')
    return entries, raw


def _catalog_name(registry, workspace, root, *, legacy_id=None):
    info = os.fstat(root)
    birth = getattr(info, 'st_birthtime_ns', getattr(info, 'st_birthtime', ''))
    binding = registry.binding(workspace['id'])
    identity = os.fsencode(workspace['path']) + f'\0{binding}:{birth}'.encode()
    return f'{legacy_id or workspace["id"]}-{sha256(identity).hexdigest()[:32]}.json'


def _index_revision(name, raw):
    return sha256(f'{name}:{raw is not None}:'.encode() + (raw or b'')).hexdigest()


@contextmanager
def _catalog_directory(registry, *, create=False):
    with _workspace_directory({'path': str(registry.data_dir)}) as local:
        if create:
            try:
                os.mkdir(CATALOG_DIR, mode=0o700, dir_fd=local)
            except FileExistsError:
                pass
            else:
                os.fsync(local)
        try:
            fd = os.open(CATALOG_DIR, DIRECTORY, dir_fd=local)
        except FileNotFoundError:
            yield None
            return
        try:
            yield fd
        finally:
            os.close(fd)


def _read_catalog(registry, workspace, root, name, *, locked=False, migrate=True):
    with _catalog_directory(registry) as catalog:
        entries, raw = _index(catalog, name)
        if raw is not None:
            return entries, raw
        for legacy_id, current_id in registry.legacy_ids.items():
            if current_id == workspace['id']:
                entries, raw = _index(catalog, _catalog_name(registry, workspace, root, legacy_id=legacy_id))
                if raw is not None:
                    break
    if raw is None:
        with _config_directory(root) as legacy:
            entries, raw = _index(legacy, LEGACY_INDEX)
    if raw is None:
        with _config_directory(root, name=LEGACY_CONFIG_DIRECTORY) as legacy:
            entries, raw = _index(legacy, LEGACY_INDEX)
    if raw is None or not migrate:
        return entries, raw
    if not locked:
        with process_lock(registry.write_lock):
            return _read_catalog(registry, workspace, root, name, locked=True)
    with _catalog_directory(registry, create=True) as catalog:
        _write(catalog, name, raw, create=True, durable=True,
               check=lambda: _check_index(registry, workspace, root, catalog, name, _index_revision(name, None)))
    return entries, raw


def _workspace(registry, workspace_id):
    workspace = registry.get(workspace_id)
    if not workspace:
        raise RunnerError('工作区已解绑或不可用，请重新选择')
    return workspace


def _verify_root(registry, workspace, root):
    path = Path(_workspace(registry, workspace['id'])['path'])
    current, opened = path.stat(follow_symlinks=False), os.fstat(root)
    if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
        raise RunnerError('工作区已替换，请重新选择')


@contextmanager
def _parent(registry, workspace, root, raw):
    parts = PurePosixPath(raw).parts
    base = Path(workspace['path'])
    absolute = base.joinpath(*parts)
    # 已解绑的下级目录仍是工作区边界。大小写折叠保持 macOS 默认文件系统上的边界。
    candidate = tuple(part.casefold() for part in absolute.parts)
    for child in registry.descendant_boundaries(base):
        boundary = tuple(part.casefold() for part in child.parts)
        if candidate[:len(boundary)] == boundary:
            raise RunnerError('此流程路径属于其他工作区')
    if registry.for_path(absolute) != workspace:
        raise RunnerError('此流程路径超出当前工作区')
    fd = os.dup(root)
    try:
        for part in parts[:-1]:
            child = os.open(part, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, parts[-1]
    finally:
        os.close(fd)


def _markdown(parent, name):
    data, info = WorkspaceFiles._bytes(parent, name, MAX_DOCUMENT)
    try:
        content = data.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise RunnerError('流程文件须为 UTF-8 Markdown') from exc
    if '\0' in content:
        raise RunnerError('流程文件须为 UTF-8 Markdown')
    stamp = f'{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}:'
    return content, sha256(stamp.encode() + data).hexdigest(), info


def _references(content):
    return sorted(set(ROLE_REF.findall(content)))


def _document(registry, workspace, root, entry):
    try:
        with _parent(registry, workspace, root, entry['path']) as (fd, name):
            content, revision, _ = _markdown(fd, name)
    except OSError as exc:
        raise RunnerError('流程文件不存在、已变更，或路径包含链接') from exc
    return dict(entry, content=content, revision=revision, role_ids=_references(content))


def _summaries(registry, workspace, root, entries):
    items = []
    for entry in entries:
        try:
            doc = _document(registry, workspace, root, entry)
        except RunnerError as exc:
            items.append(dict(entry, role_ids=[], problem=str(exc)))
        else:
            items.append(dict(entry, role_ids=doc['role_ids']))
    return items


def _roles(registry, workspace):
    settings, _ = effective_collaboration(workspace, workspace['path'], env={}, registry=registry)
    return {key: {field: value[field] for field in ('name', 'kind')}
            for key, value in bot_roles_for(settings).items()} if settings is not None else {}


def _response(registry, workspace, root, entries, name, raw, *, entry=None, roles=None):
    result = dict(workspace=workspace, workflows=_summaries(registry, workspace, root, entries),
                  roles=_roles(registry, workspace) if roles is None else roles,
                  revision=_index_revision(name, raw))
    if entry is not None:
        result['document'] = _document(registry, workspace, root, entry)
    return result


def _find(entries, key):
    _id(key)
    entry = next((item for item in entries if item['id'] == key), None)
    if entry is None:
        raise RunnerError('未登记此流程，请刷新流程列表')
    return entry


def read_for(registry, workspace_id, workflow_id=None):
    try:
        with registry.lock:
            workspace = _workspace(registry, workspace_id)
            with _workspace_directory(workspace) as root:
                _verify_root(registry, workspace, root)
                name = _catalog_name(registry, workspace, root)
                entries, raw = _read_catalog(registry, workspace, root, name)
                result = _response(registry, workspace, root, entries, name, raw,
                                   entry=_find(entries, workflow_id) if workflow_id is not None else None)
                _verify_root(registry, workspace, root)
                return result
    except OSError as exc:
        raise RunnerError('无法读取工作区流程，请检查目录及登记文件') from exc


def validate_role_removals(registry, workspace_id, previous_catalog, next_catalog):
    removed = set(previous_catalog) - set(next_catalog)
    if not removed:
        return
    try:
        with registry.lock:
            workspace = _workspace(registry, workspace_id)
            with _workspace_directory(workspace) as root:
                _verify_root(registry, workspace, root)
                name = _catalog_name(registry, workspace, root)
                entries, _ = _read_catalog(registry, workspace, root, name, migrate=False)
                for item in _summaries(registry, workspace, root, entries):
                    if item.get('problem'):
                        raise RunnerError(f'无法检查「{item["title"]}」的角色引用，请先修复文件或移除登记')
                    if referenced := removed.intersection(item['role_ids']):
                        role_names = '、'.join(f'@role:{name}' for name in sorted(referenced))
                        raise RunnerError(f'流程「{item["title"]}」仍引用 {role_names}，请先更新流程')
    except OSError as exc:
        raise RunnerError('无法检查已登记流程的角色引用') from exc


def _content(value, roles):
    if not isinstance(value, str) or '\0' in value:
        raise RunnerError('流程正文须为 UTF-8 Markdown')
    if unknown := set(_references(value)) - set(roles):
        names = '、'.join(f'@role:{role}' for role in sorted(unknown))
        raise RunnerError(f'工作区未配置角色 {names}，请先设置角色或更新正文')
    try:
        data = value.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise RunnerError('流程正文须为 UTF-8 Markdown') from exc
    if len(data) > MAX_DOCUMENT:
        raise RunnerError('流程正文超过 4 MiB')
    return data


def _write(parent, name, data, *, check, mode=0o600, create=False, durable=False):
    temporary = '.runner-workflow-' + uuid4().hex
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        check()
        if create:
            os.link(temporary, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
        else:
            os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
    finally:
        try:
            os.unlink(temporary, dir_fd=parent)
        except FileNotFoundError:
            pass
    if durable:
        os.fsync(parent)


def _check_index(registry, workspace, root, catalog, name, expected):
    _verify_root(registry, workspace, root)
    with _catalog_directory(registry) as current:
        if current is None or not os.path.samestat(os.fstat(current), os.fstat(catalog)):
            raise RunnerError('流程登记目录已更新，请刷新后重试')
        _, raw = _index(current, name)
    if _index_revision(name, raw) != expected:
        raise RunnerError('流程登记已更新，请刷新后重试')


def _save_index(registry, workspace, root, catalog, name, entries, expected):
    raw = (json.dumps(dict(version=1, workflows=entries), ensure_ascii=False, indent=2) + '\n').encode()
    if len(entries) > MAX_WORKFLOWS or len(raw) > INDEX_LIMIT:
        raise RunnerError('流程登记超出数量或文件大小上限')
    _write(catalog, name, raw, create=expected == _index_revision(name, None), durable=True,
           check=lambda: _check_index(registry, workspace, root, catalog, name, expected))
    return raw


def _save_document(registry, workspace, root, catalog, catalog_name, entry, body, roles):
    with _parent(registry, workspace, root, entry['path']) as (parent, name):
        current, revision, info = _markdown(parent, name)
        if revision != body['document_revision']:
            raise RunnerError('流程正文已在磁盘更新，请重新打开后再保存')
        value = body['content']
        # 原生文本框会把 CRLF 读作 LF，保留使用 CRLF 的原文件习惯。
        if isinstance(value, str) and '\r\n' in current and '\n' not in current.replace('\r\n', ''):
            value = value.replace('\r\n', '\n').replace('\n', '\r\n')
        data = _content(value, roles)

        def check():
            _check_index(registry, workspace, root, catalog, catalog_name, body['revision'])
            with _parent(registry, workspace, root, entry['path']) as (actual_parent, actual_name):
                if not os.path.samestat(os.fstat(parent), os.fstat(actual_parent)):
                    raise RunnerError('流程所在目录已更新，请重新打开后再保存')
                _, latest, _ = _markdown(actual_parent, actual_name)
            if latest != revision:
                raise RunnerError('流程正文已在磁盘更新，请重新打开后再保存')

        if value != current:
            _write(parent, name, data, check=check, mode=stat.S_IMODE(info.st_mode) & 0o777)


def _mutate(registry, workspace, root, catalog, catalog_name, entries, raw, body, roles):
    action, key, expected = body['action'], body['id'], body['revision']
    if action == 'save':
        entry = _find(entries, key)
        _save_document(registry, workspace, root, catalog, catalog_name, entry, body, roles)
        return entries, raw, entry
    if action == 'unregister':
        entry = _find(entries, key)
        entries = [item for item in entries if item != entry]
        return entries, _save_index(registry, workspace, root, catalog, catalog_name, entries, expected), None
    path = body['path']
    entry = _entry(dict(id=key, title=body['title'], path=path))
    if any(item['id'] == key or item['path'].casefold() == path.casefold() for item in entries):
        raise RunnerError('此流程 ID 或文件路径已经登记')
    entries = [*entries, entry]
    if action == 'register':
        doc = _document(registry, workspace, root, entry)
        _content(doc['content'], roles)
        return entries, _save_index(registry, workspace, root, catalog, catalog_name, entries, expected), entry
    data = _content(body['content'], roles)
    try:
        with _parent(registry, workspace, root, path) as (parent, name):
            def check():
                _check_index(registry, workspace, root, catalog, catalog_name, expected)
                with _parent(registry, workspace, root, path) as (current, _):
                    if not os.path.samestat(os.fstat(parent), os.fstat(current)):
                        raise RunnerError('流程所在目录已更新，请重新选择路径')

            _write(parent, name, data, create=True, check=check)
            _, created_revision, _ = _markdown(parent, name)
            try:
                raw = _save_index(registry, workspace, root, catalog, catalog_name, entries, expected)
            except (OSError, RunnerError):
                # 只撤销本次创建且尚未被其他编辑器更新的文件。
                try:
                    current, _ = _index(catalog, catalog_name)
                    if entry not in current and _markdown(parent, name)[1] == created_revision:
                        os.unlink(name, dir_fd=parent)
                except (OSError, RunnerError):
                    pass
                raise
    except FileNotFoundError as exc:
        raise RunnerError('请填写工作区根目录或已有目录中的 Markdown 路径') from exc
    return entries, raw, entry


def write_for(registry, body):
    fields = {'register': {'title', 'path'}, 'create': {'title', 'content'},
              'save': {'content', 'document_revision'}, 'unregister': set()}
    action = body.get('action')
    if action == 'create' and 'path' in body:
        fields['create'].add('path')
    if (not isinstance(action, str) or action not in fields
            or set(body) != fields[action] | {'workspace', 'action', 'id', 'revision'}):
        raise RunnerError('流程编辑参数无效')
    _id(body['id'])
    if action == 'create' and body.get('path', '') == '':
        body = dict(body, path=f'{body["id"]}.md')
    try:
        workspace = _workspace(registry, body['workspace'])
        # 目录描述符上的临时锁与角色写入互斥，持久的登记与锁文件均在 Runner 本机目录。
        with _workspace_directory(workspace, lock=True) as root:
            with registry.lock, process_lock(registry.write_lock):
                _verify_root(registry, workspace, root)
                name = _catalog_name(registry, workspace, root)
                entries, raw = _read_catalog(registry, workspace, root, name, locked=True)
                if body['revision'] != _index_revision(name, raw):
                    raise RunnerError('流程登记已更新，请刷新后重试')
                roles = _roles(registry, workspace)
                # 先核对输入，失败的首条登记也不需要创建本机登记目录。
                if action == 'register':
                    entry = _entry({key: body[key] for key in ('id', 'title', 'path')})
                    _content(_document(registry, workspace, root, entry)['content'], roles)
                elif action == 'create':
                    _entry({key: body[key] for key in ('id', 'title', 'path')})
                    _content(body['content'], roles)
                elif not entries:
                    raise RunnerError('未登记此流程，请刷新流程列表')
                with _catalog_directory(registry, create=True) as catalog:
                    _check_index(registry, workspace, root, catalog, name, body['revision'])
                    entries, raw, entry = _mutate(registry, workspace, root, catalog, name, entries, raw, body, roles)
                return _response(registry, workspace, root, entries, name, raw, entry=entry, roles=roles)
    except FileExistsError as exc:
        raise RunnerError('此流程文件已存在，可使用「登记已有」') from exc
    except OSError as exc:
        raise RunnerError('无法保存流程，请检查文件及目录是否可用且不包含链接') from exc


def add_commands(commands):
    group = commands.add_parser('workflows', help='查看已绑定工作区登记的 Markdown 流程')
    actions = group.add_subparsers(dest='workflow_action', required=True)
    for action in ('list', 'show'):
        parser = actions.add_parser(action)
        parser.add_argument('--workspace', help='已绑定的工作区 ID，默认按当前目录识别')
        parser.add_argument('--cwd', type=Path, help='从此目录定位所属的已绑定工作区')
        if action == 'show':
            parser.add_argument('workflow_id')


def cli(root, data_dir, params):
    from .workspace_registry import WorkspaceRegistry

    registry = WorkspaceRegistry(root, data_dir)
    selected = params['workspace']
    workspace = _workspace(registry, selected) if selected else None
    cwd = params['cwd'] or (Path(workspace['path']) if workspace else Path.cwd())
    if not cwd.absolute().is_dir():
        raise RunnerError('工作目录不存在')
    identified = registry.for_path(cwd.absolute())
    if not identified or (workspace is not None and identified != workspace):
        raise RunnerError('工作目录不属于指定的已绑定工作区')
    if (bound := os.environ.get('STEEP_BOUND_WORKSPACE')) and not Path(identified['path']).is_relative_to(Path(bound).resolve()):
        raise RunnerError('流程目录须位于当前会话绑定的工作区内')
    result = read_for(registry, identified['id'], params.get('workflow_id'))
    if params['workflow_action'] == 'show':
        sys.stdout.write(result['document']['content'])
    else:
        print(json.dumps(dict(workspace=result['workspace'], workflows=result['workflows']), ensure_ascii=False, indent=2))
    return 0
