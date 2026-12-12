"""工作区原生 Markdown 分工规则。普通浏览只读，显式保存才创建文件。"""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

from .. import RunnerError
from ..collaboration_matrix import CALLERS, PARTNER_KINDS, validate_partner_role_id
from ..util import process_lock
from .legacy_roles import LEGACY_ROUTING_FENCE
from .workspace_collaboration import _workspace_directory, load_collaboration
from .workspace_role_workflows import DIRECTORY, _markdown, _references, _verify_root, _workspace, _write
from .workspace_files import MAX_DOCUMENT
from .workspace_scope_markers import RULE_PATH

_FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})([^\n]*)$')


def _routes(text):
    routes = {}
    fence = None
    body = None
    found = False
    for line in text.splitlines():
        if fence:
            if re.fullmatch(' {0,3}' + fence[0] + '{' + str(len(fence)) + ',}[ \t]*', line):
                if body is not None:
                    try:
                        routes = json.loads('\n'.join(body))
                    except ValueError as exc:
                        raise RunnerError('分工规则的 steep-routing 区块须填写有效 JSON') from exc
                fence = body = None
            elif body is not None:
                body.append(line)
            continue
        match = _FENCE.match(line)
        if match:
            fence = match[1]
            if match[2].strip() in ('steep-routing', LEGACY_ROUTING_FENCE):
                if found:
                    raise RunnerError('分工规则只能有一个 steep-routing 区块')
                found, body = True, []
    if body is not None:
        raise RunnerError('请补全 steep-routing 区块末尾的围栏')
    if not isinstance(routes, dict) or set(routes) - set(PARTNER_KINDS):
        raise RunnerError('角色路由可为 execution 或 peer 指定调用角色')
    for mapping in routes.values():
        if not isinstance(mapping, dict) or set(mapping) - {'*', *CALLERS}:
            raise RunnerError('角色路由应按主 Agent 或 * 指定角色')
        for role in mapping.values():
            if role is not None:
                validate_partner_role_id(role)
    return routes


@contextmanager
def _rules_directory(root_fd, *, create=False):
    directory = os.dup(root_fd)
    try:
        for component in Path(RULE_PATH).parts[:-1]:
            if create:
                try:
                    os.mkdir(component, 0o700, dir_fd=directory)
                except FileExistsError:
                    pass
            try:
                child = os.open(component, DIRECTORY, dir_fd=directory)
            except FileNotFoundError:
                yield None
                return
            os.close(directory)
            directory = child
        yield directory
    finally:
        os.close(directory)


def _read(directory):
    if directory is not None:
        try:
            return _markdown(directory, Path(RULE_PATH).name)
        except FileNotFoundError:
            pass
    return '', 'missing', None


def routing_for(workspace):
    if not workspace:
        return {}
    try:
        with _workspace_directory(workspace) as root, _rules_directory(root) as directory:
            return _routes(_read(directory)[0])
    except OSError as exc:
        raise RunnerError('无法读取当前工作区的分工规则，请检查文件或符号链接') from exc


def _role_ids(text, routes):
    return set(_references(text)) | {role for group in routes.values() for role in group.values() if role}


def _response(workspace, root, directory):
    text, revision, info = _read(directory)
    identity = os.fstat(root)
    key = f'{workspace["id"]}:{identity.st_dev}:{identity.st_ino}:{revision}'
    return dict(workspace=workspace, path=RULE_PATH, text=text, exists=info is not None,
                revision=sha256(key.encode()).hexdigest())


def _check_boundary(registry, workspace, root):
    _verify_root(registry, workspace, root)
    target = Path(workspace['path']) / RULE_PATH
    if registry.for_path(target) != workspace:
        raise RunnerError('分工规则路径超出当前已绑定工作区')


def read_for(registry, workspace_id):
    try:
        with registry.lock:
            workspace = _workspace(registry, workspace_id)
            with _workspace_directory(workspace) as root, _rules_directory(root) as directory:
                _check_boundary(registry, workspace, root)
                return _response(workspace, root, directory)
    except OSError as exc:
        raise RunnerError('无法读取分工规则，请检查目录和文件是否可用且未使用链接') from exc


def rule_references(registry, workspace_id):
    text = read_for(registry, workspace_id)['text']
    return sorted(_role_ids(text, _routes(text)))


def save_for(registry, body):
    if (set(body) != {'workspace', 'revision', 'text'} or not isinstance(body['revision'], str)
            or not isinstance(body['text'], str) or '\0' in body['text']):
        raise RunnerError('保存分工规则须提供工作区、版本和 Markdown 正文')
    text = body['text']
    data = text.encode('utf-8')
    if len(data) > MAX_DOCUMENT:
        raise RunnerError('分工规则正文超过 4 MiB')
    routes = _routes(text)
    referenced = _role_ids(text, routes)
    try:
        workspace = _workspace(registry, body['workspace'])
        with _workspace_directory(workspace, lock=True) as root, registry.lock, process_lock(registry.write_lock):
            _check_boundary(registry, workspace, root)
            with _rules_directory(root) as directory:
                previous = _response(workspace, root, directory)
            if previous['revision'] != body['revision']:
                raise RunnerError('分工规则已更新，请重新读取后再保存')
            if referenced:
                known = load_collaboration(workspace, registry=registry)['partner_roles']
                if missing := referenced - known.keys():
                    raise RunnerError('分工规则引用了不存在的角色：' + '、'.join(sorted(missing)))
                for kind, choices in routes.items():
                    if any(role and known[role]['kind'] != kind for role in choices.values()):
                        raise RunnerError(f'{kind} 路由引用的角色与委派类型不一致')
            if previous['exists'] and previous['text'] == text:
                return previous
            if '\r\n' in previous['text'] and '\n' not in previous['text'].replace('\r\n', ''):
                data = text.replace('\r\n', '\n').replace('\n', '\r\n').encode()
            with _rules_directory(root, create=True) as parent:
                def check():
                    _check_boundary(registry, workspace, root)
                    with _rules_directory(root) as latest:
                        if (latest is None or not os.path.samestat(os.fstat(latest), os.fstat(parent))
                                or _response(workspace, root, latest)['revision'] != body['revision']):
                            raise RunnerError('分工规则已更新，请重新读取后再保存')
                info = _read(parent)[2]
                _write(parent, Path(RULE_PATH).name, data, check=check, create=not previous['exists'],
                       mode=stat.S_IMODE(info.st_mode) & 0o777 if info else 0o600, durable=True)
                return _response(workspace, root, parent)
    except OSError as exc:
        raise RunnerError('无法保存分工规则，请核对工作区和文件权限') from exc
