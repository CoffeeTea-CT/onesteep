"""通用本机 Agent 协作配置与 CLI 能力发现。"""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import sys
from uuid import uuid4

from .. import RunnerError
from ..collaboration_matrix import (COLLABORATION_TARGETS, BOT_KINDS, SNAPSHOT_ENV, TARGETS, bot_bindings,
                                    bot_roles_for, runtime_collaboration, validate_role)
from .workspace_scope_markers import CONFIG_DIR

BACKEND_AGENTS = TARGETS
FOREGROUND_AGENTS = COLLABORATION_TARGETS
AGENT_LABELS = dict(codex='Codex', claude_code='Claude Code', dsh='DeepSeek Harness', antigravity='Antigravity')
INSTRUCTIONS_OPEN = '<STEEP_LOCAL_AGENT_TOOLS>\n'
INSTRUCTIONS_CLOSE = '\n</STEEP_LOCAL_AGENT_TOOLS>\n\n'
COLLABORATION_CONFIG_LIMIT = 512 * 1024
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_LAUNCHER_MARKER = b'# Steep portable CLI (generated)'


@contextmanager
def _workspace_directory(workspace, *, lock=False):
    path = Path(workspace['path'])
    fd = None
    try:
        if not path.is_absolute() or '..' in path.parts:
            raise OSError('invalid workspace path')
        fd = os.open(path.anchor, _DIRECTORY)
        for component in path.parts[1:]:
            child = os.open(component, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
    except OSError as exc:
        if fd is not None:
            os.close(fd)
        raise RunnerError('工作区目录不可访问或已替换，请重新绑定') from exc
    try:
        if lock:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _config_directory(workspace_fd, *, create=False, name=CONFIG_DIR):
    try:
        if create:
            try:
                os.mkdir(name, mode=0o700, dir_fd=workspace_fd)
            except FileExistsError:
                pass
        fd = os.open(name, _DIRECTORY, dir_fd=workspace_fd)
    except FileNotFoundError:
        yield None
        return
    except OSError as exc:
        raise RunnerError('协作配置目录须为工作区内的普通目录') from exc
    try:
        yield fd
    finally:
        os.close(fd)


def configured_bot_bindings(settings, owner):
    return {role: validate_role({key: value for key, value in target.items() if key != 'trigger'},
                                role, allow_foreground=True, allow_native=True)
            for role, target in bot_bindings(settings, owner).items()}


def collaboration_snapshot(settings):
    return json.dumps(runtime_collaboration(settings), ensure_ascii=False, separators=(',', ':'))


def _frozen_settings(raw):
    try:
        settings = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RunnerError('无法读取任务冻结的角色配置') from exc
    if not isinstance(settings, dict) or settings.get('version') != 1:
        raise RunnerError('任务冻结的角色配置无效')
    roles = bot_roles_for(settings)
    for owner in (None, *COLLABORATION_TARGETS):
        if set(configured_bot_bindings(settings, owner)) - set(roles):
            raise RunnerError('任务冻结的角色配置引用了未知角色')
    return settings


def effective_collaboration(workspace, cwd, *, root=None, env=None, registry=None, data_dir=None,
                            legacy_routes=False):
    from .role_library import effective_settings, load_library

    env = os.environ if env is None else env
    frozen = env.get(SNAPSHOT_ENV)
    if frozen is not None and env.get('STEEP_TASK_ID') and env.get('STEEP_NODE_ID'):
        bound = env.get('STEEP_BOUND_WORKSPACE')
        if not bound or not Path(cwd).resolve().is_relative_to(Path(bound).resolve()):
            raise RunnerError('冻结协作配置只适用于当前任务的工作区')
        return _frozen_settings(frozen), 'task_snapshot'
    if registry is not None:
        data_dir = registry.data_dir
    doc = load_library(data_dir)
    return effective_settings(doc, workspace), 'role_library'


def load_collaboration(workspace, *, registry=None, data_dir=None):
    return effective_collaboration(workspace, workspace['path'], env={}, registry=registry, data_dir=data_dir)[0]


def bound_task_collaboration(workspace, root, *, registry=None):
    return load_collaboration(workspace, registry=registry, data_dir=Path(root).parent), None


def bound_task_owner(workspace, owner, root, _settings):
    return dict(agent=owner, model=None, effort=None, fast_mode=False)


def settings_for(registry, workspace_id):
    from .role_library import library_settings

    workspace = registry.get(workspace_id)
    if workspace is None:
        raise RunnerError('请选择已绑定的工作区')
    return dict(library_settings(registry, workspace=workspace), workspace=workspace)


def save_for(registry, workspace_id, settings, revision):
    from .role_library import set_workspace_owner

    current = settings_for(registry, workspace_id)
    if (not isinstance(settings, dict) or 'default_owner' not in settings
            or {**settings, 'default_owner': current['settings']['default_owner']} != current['settings']):
        raise RunnerError('此处仅保存当前工作区的默认接单 Agent')
    set_workspace_owner(registry, workspace_id, settings['default_owner'], revision)
    return settings_for(registry, workspace_id)


def agent_binary(agent, home=None):
    home = Path(home or Path.home())
    if agent == 'dsh':
        from .dsh_runtime import dsh_executable
        return dsh_executable(home)
    if agent == 'antigravity':
        from .agy_partner_access import agy_executable
        return agy_executable(home)
    name = 'claude' if agent == 'claude_code' else agent
    paths = [shutil.which(name), home / '.local/bin' / name]
    executable = next((str(path) for path in paths if path and Path(path).is_file() and os.access(path, os.X_OK)), None)
    if executable or agent != 'codex':
        return executable
    from ..capabilities import find_codex
    return find_codex()


def discover_agents(home=None):
    return [dict(id=agent, label=AGENT_LABELS[agent], available=bool(agent_binary(agent, home)),
                 direct=True, background=agent in BACKEND_AGENTS,
                 delegate_roles=list(BOT_KINDS),
                 delegation_requires_confirmation=False,
                 delegation_access=['read_only'] if agent == 'antigravity' else ['read_only', 'workspace_write'])
            for agent in FOREGROUND_AGENTS]


def native_project_trusted(agent, cwd, home=None, *, workspace=None):
    home = Path(home or Path.home())
    if agent == 'codex':
        try:
            import tomllib
        except ImportError:
            # 系统 Python 可运行只读 Bot，无法解析 TOML 时不授予原生信任。
            return False
        config = Path(os.environ.get('CODEX_HOME') or home / '.codex') / 'config.toml'
        decode, field, accepted = tomllib.loads, 'trust_level', 'trusted'
    elif agent == 'claude_code':
        config = Path(os.environ.get('CLAUDE_CONFIG_DIR') or home) / '.claude.json'
        decode, field, accepted = json.loads, 'hasTrustDialogAccepted', True
    else:
        return False
    try:
        projects = decode(config.read_text(encoding='utf-8')).get('projects', {})
    except (OSError, ValueError, AttributeError):
        return False
    if not isinstance(projects, dict):
        return False
    path = Path(cwd).resolve()
    boundary = Path(workspace).resolve() if workspace else path
    for directory in (path, *path.parents):
        if not directory.is_relative_to(boundary):
            break
        entry = projects.get(str(directory))
        if isinstance(entry, dict) and field in entry:
            value = entry[field]
            return type(value) is type(accepted) and value == accepted
    return False


def general_agent_instructions():
    return (
        '本机跨 Agent 协作：可以运行 steep agents 查询可用 Agent 和当前工作区的协作配置。'
        '如果已绑定工作区有 .agent/rules/model-collaboration.md，按原文判断当前任务是否需要调用 Bot。'
        '用 steep workflows list 和 steep workflows show <ID> 按需读取已登记的工作区流程；'
        '执行登记流程时按原文匹配角色、任务与只读方式，再用 steep delegate --role。'
        '流程只提供本轮材料时加 --mode brief，需要读取所绑定工作区时加 --mode workspace-read。'
        '按本轮用户指令与工作区规则决定是否委派。历史 Bot 说明仅供工作区规则引用。'
        '用户用 @ 点名的客户端和角色统称为 Bot。用户在本轮正文里用 @ 点名协作时，你仍是主 Agent。用 ct agents 的 mention_targets 区分客户端和角色，'
        '按对应的稳定标识委派，并核对真实回执。引用、示例、邮箱、文件名或明确要求不调用时都不派单。'
        '本轮明确指派 Agent 时，可用 steep delegate --agent AGENT --prompt-file TASK.md 委派，并以返回内容为执行证据。'
        '按 steep agents 返回的工作区目录，用 steep delegate --role <实际角色标识> 调用已绑定的 Bot，并提供任务正文。'
        '委派默认只读；只有本轮明确授权写入才加 --write，并在任务书里限定路径和验收标准。'
        'Antigravity Bot 在已绑定工作区内自动执行只读委派，本机 CLI 会等候可取消的请求和真实答复。'
        '如果现有流程或脚本已发出该次委派，沿用其回执。委派继承当前会话的沙箱。'
        '后台执行无法处理 CLI 交互审批，'
        '遇到需要授权的动作，报告缺少的授权并交给用户确认。'
    )


def wrap_agent_prompt(text, instructions=None):
    return INSTRUCTIONS_OPEN + (instructions if instructions is not None else general_agent_instructions()) + INSTRUCTIONS_CLOSE + text


def unwrap_agent_prompt(text):
    from .legacy_roles import LEGACY_PROMPT_TAG

    for opening, closing in ((INSTRUCTIONS_OPEN, INSTRUCTIONS_CLOSE),
                             (f'<{LEGACY_PROMPT_TAG}>\n', f'\n</{LEGACY_PROMPT_TAG}>\n\n')):
        if text.startswith(opening) and closing in text:
            return text.split(closing, 1)[1]
    return text


def _ensure_launcher(data_dir):
    launcher = data_dir / 'steep'
    def executable():
        return launcher if launcher.is_file() and os.access(launcher, os.X_OK) else None
    if launcher.is_symlink():
        return executable()
    existing = None
    if launcher.exists():
        if not launcher.is_file():
            return None
        try:
            with launcher.open('rb') as handle:
                existing = handle.read(16 * 1024)
        except OSError:
            return executable()
        if _LAUNCHER_MARKER not in existing.splitlines()[:2]:
            return executable()
    checkout = Path(__file__).resolve().parents[2]
    source = ('#!/bin/sh\n' + _LAUNCHER_MARKER.decode('ascii') + '\nexport PYTHONPATH=' + shlex.quote(str(checkout)) + '\nexec '
              + shlex.quote(sys.executable) + ' -B -m runner.v2.ct_cli "$@"\n').encode()
    if existing == source and executable():
        return launcher
    temporary = data_dir / ('.steep.' + uuid4().hex)
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(source)
        if existing is None:
            try:
                os.link(temporary, launcher)
            except FileExistsError:
                pass
        elif not launcher.is_symlink() and launcher.read_bytes() == existing:
            os.replace(temporary, launcher)
    except OSError:
        return None
    finally:
        if temporary.exists():
            temporary.unlink()
    return executable()


def agent_environment(data_dir, root, *, workspace_path=None, path=None):
    data_dir = Path(data_dir).expanduser().resolve()
    current = os.environ.get('PATH', os.defpath) if path is None else path
    env = dict(STEEP_RUNNER_DATA_DIR=str(data_dir),
               STEEP_WORKSPACE_ROOT=str(Path(root).expanduser().resolve()))
    if workspace_path is not None:
        env['STEEP_BOUND_WORKSPACE'] = str(Path(workspace_path).expanduser().resolve())
    if launcher := _ensure_launcher(data_dir):
        try:
            (data_dir / 'ct').symlink_to(launcher.name)
        except (FileExistsError, PermissionError):
            pass
        env['PATH'] = os.pathsep.join(dict.fromkeys((str(launcher.parent), *current.split(os.pathsep))))
    return env
