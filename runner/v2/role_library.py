"""Local role bindings and optional project role semantics."""
from hashlib import sha256
import json
import os
from pathlib import Path
import stat

from ..collaboration_matrix import PARTNER_KINDS, TARGETS, validate_partner_role_id, validate_partner_roles, validate_role
from ..legacy_install import default_data_dir
from ..util import RunnerError, atomic, process_lock

_METADATA = {'name', 'kind', 'purpose', 'deliverable', 'avatar'}
_TARGET = {'agent', 'model', 'effort', 'fast_mode'}
_LIMIT = 512 * 1024
PROJECT_PATH = '.steep/roles.json'


def user_roles_file(data_dir=None):
    return Path(data_dir or default_data_dir()).resolve().parent / 'roles.json'


def empty_library():
    return dict(version=1, roles={}, default_roles={}, workspace_owners={})


def _read(path, *, parent=None):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RunnerError('角色配置须为可读取的普通 JSON 文件') from exc
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise RunnerError('角色配置须为普通 JSON 文件')
        raw = stream.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise RunnerError('角色配置超过可读取大小')
    return raw


def _document(raw):
    def unique_object(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise RunnerError('角色配置包含重复标识')
        return result

    try:
        doc = json.loads(raw, object_pairs_hook=unique_object)
    except (ValueError, UnicodeError) as exc:
        raise RunnerError('无法读取角色配置，请检查 JSON 源文件') from exc
    if (not isinstance(doc, dict) or type(doc.get('version')) is not int or doc['version'] != 1
            or not isinstance(doc.get('roles'), dict)):
        raise RunnerError('角色配置须使用版本 1 并包含角色映射')
    return doc


def _metadata(spec):
    return {key: value for key, value in spec.items() if key in _METADATA}


def _target(spec):
    return {key: value for key, value in spec.items() if key in _TARGET}


def validate_binding(target, role):
    if target.get('fast_mode') is True and target.get('agent') != 'codex':
        raise RunnerError(f'角色 {role} 的快速模式仅适用于 Codex')
    return validate_role(target, f'角色 {role}', allow_foreground=True, allow_native=True)


def _validate(doc):
    if set(doc) - {'version', 'roles', 'default_roles', 'workspace_owners'}:
        raise RunnerError('用户角色库包含未知设置')
    roles = {}
    for role, spec in doc['roles'].items():
        if not isinstance(spec, dict) or set(spec) - (_METADATA | _TARGET):
            raise RunnerError(f'角色 {role} 的配置无效')
        definition = validate_partner_roles({role: _metadata(spec)})[role]
        target = _target(spec)
        roles[role] = {**definition, **(validate_binding(target, role) if target else {})}
    defaults = doc.get('default_roles', {})
    if (not isinstance(defaults, dict) or set(defaults) - set(PARTNER_KINDS)
            or any(not isinstance(role, str) or role not in roles or roles[role]['kind'] != kind
                   or 'agent' not in roles[role] for kind, role in defaults.items())):
        raise RunnerError('默认角色须引用同类且已绑定 Agent 的角色')
    owners = doc.get('workspace_owners', {})
    if (not isinstance(owners, dict)
            or any(not key.startswith('ws-') or agent not in TARGETS for key, agent in owners.items())):
        raise RunnerError('工作区默认主 Agent 无效')
    return dict(version=1, roles=roles, default_roles=defaults, workspace_owners=owners)


def load_library(data_dir=None):
    raw = _read(user_roles_file(data_dir))
    return _validate(_document(raw)) if raw is not None else empty_library()


def _project_roles(workspace):
    if workspace is None:
        return {}
    from .workspace_collaboration import _config_directory, _workspace_directory

    with _workspace_directory(workspace) as root, _config_directory(root) as directory:
        raw = _read(Path(PROJECT_PATH).name, parent=directory) if directory is not None else None
    if raw is None:
        return {}
    doc = _document(raw)
    if set(doc) != {'version', 'roles'}:
        raise RunnerError('项目角色文件仅支持角色定义')
    roles = {}
    for role, spec in doc['roles'].items():
        validate_partner_role_id(role)
        if not isinstance(spec, dict) or set(spec) - (_METADATA | {'id'}) or spec.get('id', role) != role:
            raise RunnerError(f'项目角色 {role} 仅可提供角色语义')
        roles[role] = _metadata(spec)
    return roles


def effective_settings(doc, workspace=None):
    roles = {role: _metadata(spec) for role, spec in doc['roles'].items()}
    for role, spec in _project_roles(workspace).items():
        roles[role] = {**roles.get(role, {}), **spec}
    roles = validate_partner_roles(roles)
    bindings = {role: dict(_target(spec), trigger='') for role, spec in doc['roles'].items() if 'agent' in spec}
    defaults = {kind: role for kind, role in doc['default_roles'].items() if roles[role]['kind'] == kind}
    owner = doc['workspace_owners'].get(workspace['id']) if workspace else None
    return dict(version=1, partner_roles=roles, role_defaults=bindings, default_roles=defaults,
                default_owner=owner, owners={})


def _revision(raw):
    return sha256(raw or b'').hexdigest()


def _response(path, raw, doc, *, workspace=None):
    return dict(settings=effective_settings(doc, workspace), revision=_revision(raw), source=str(path),
                persisted=raw is not None)


def library_settings(registry, *, workspace=None):
    path = user_roles_file(registry.data_dir)
    raw = _read(path)
    return _response(path, raw, _validate(_document(raw)) if raw is not None else empty_library(), workspace=workspace)


def _serialize(doc):
    raw = (json.dumps(_validate(doc), ensure_ascii=False, indent=2, sort_keys=True) + '\n').encode()
    if len(raw) > _LIMIT:
        raise RunnerError('角色库超过可保存大小')
    return raw


def _change(registry, revision, mutate):
    path = user_roles_file(registry.data_dir)
    with process_lock(path.with_suffix('.lock')):
        raw = _read(path)
        if revision != _revision(raw):
            raise RunnerError('角色库已更新，请刷新后再保存')
        doc = _validate(_document(raw)) if raw is not None else empty_library()
        updated = mutate(doc)
        serialized = _serialize(updated)
        if raw != serialized:
            atomic(path, serialized)
    return _response(path, serialized, updated)


def save_library(registry, settings, revision):
    from .workspace_role_rules import rule_references
    from .workspace_role_workflows import validate_role_removals

    required = {'version', 'default_owner', 'owners', 'partner_roles', 'role_defaults'}
    if (not isinstance(settings, dict) or not required.issubset(settings)
            or set(settings) - (required | {'default_roles'})
            or type(settings['version']) is not int or settings['version'] != 1
            or settings['default_owner'] is not None or settings['owners'] != {}
            or not isinstance(settings['role_defaults'], dict)):
        raise RunnerError('用户角色库须提供角色定义和本机绑定')
    catalog = validate_partner_roles(settings['partner_roles'])
    targets = settings['role_defaults']
    if (set(targets) - set(catalog) or any(not isinstance(target, dict) or target.get('trigger', '') != ''
                                          or set(target) - (_TARGET | {'trigger'}) for target in targets.values())):
        raise RunnerError('角色绑定须关联已定义的角色')
    roles = {role: {**spec, **(validate_binding(_target(targets[role]), role) if role in targets else {})}
             for role, spec in catalog.items()}

    def update(doc):
        defaults = settings.get('default_roles', {kind: role for kind, role in doc['default_roles'].items()
                                                    if role in roles})
        latest = dict(doc, roles=roles, default_roles=defaults)
        if set(doc['roles']) - set(roles):
            for workspace in registry.list():
                prior = effective_settings(doc, workspace)['partner_roles']
                removed = set(doc['roles']) - set(roles)
                project = _project_roles(workspace)
                surviving = {role for role, spec in project.items() if {'name', 'kind'}.issubset(spec)}
                next_roles = set(prior) - (removed - surviving)
                missing = (set(prior) - next_roles) & set(rule_references(registry, workspace['id']))
                if missing:
                    names = '、'.join(f'@role:{role}' for role in sorted(missing))
                    raise RunnerError(f'「{workspace["name"]}」的工作区规则仍引用 {names}，请先更新规则')
                validate_role_removals(registry, workspace['id'], prior,
                                       {role: prior[role] for role in next_roles})
        return latest

    return _change(registry, revision, update)


def set_workspace_owner(registry, workspace, owner, revision):
    if owner is not None and owner not in TARGETS:
        raise RunnerError('工作区默认主 Agent 无效')

    def update(doc):
        owners = dict(doc['workspace_owners'])
        if owner is None:
            owners.pop(workspace, None)
        else:
            owners[workspace] = owner
        return dict(doc, workspace_owners=owners)

    return _change(registry, revision, update)
