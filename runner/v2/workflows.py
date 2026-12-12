"""Workspace and conversation admission rules for Antigravity reporting."""
import json
import os

from ..collaboration_matrix import validate_partner_roles, validate_role

EVENTS = ('PreInvocation', 'Stop', 'PreToolUse', 'PostToolUse')


def conversation_context():
    try:
        metadata = json.loads(os.environ.get('ANTIGRAVITY_SOURCE_METADATA', '{}'))
    except ValueError:
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    tool = metadata.get('tool')
    tool = tool if isinstance(tool, dict) else {}
    identifiers = (os.environ.get('ANTIGRAVITY_CONVERSATION_ID'),
                   metadata.get('conversationId'), tool.get('conversationId'))
    conversation_id = next((value for value in identifiers if value), None)
    if any(value and value != conversation_id for value in identifiers):
        return None, {}
    metadata = {**metadata, **tool}
    return (conversation_id, metadata) if isinstance(conversation_id, str) and conversation_id else (None, {})


def task_title(text):
    if isinstance(text, str):
        for line in text.splitlines():
            if line.strip():
                return line.strip()[:60]
    return 'Antigravity 工作区任务'


def load_yaml(text, *, system_fallback=False):
    from .. import RunnerError

    try:
        import yaml
    except ModuleNotFoundError as exc:
        if not system_fallback or exc.name != 'yaml':
            raise
        from .system_yaml import load_system_yaml

        try:
            value = load_system_yaml(text)
        except ValueError as exc:
            raise RunnerError('YAML 无效，无法读取工作区配置') from exc
    else:
        try:
            value = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise RunnerError(f'YAML 无效：{exc}') from exc
    if not isinstance(value, dict):
        raise RunnerError('YAML 须为映射')
    return value


ROLE_NAMES = ('owner', 'peer', 'execution')


def validate_role_configs(roles, *, partial=False, partner_roles=None):
    from ..util import RunnerError
    explicit = partner_roles is not None
    allowed = {'owner', *validate_partner_roles(partner_roles)} if explicit else set(ROLE_NAMES)
    required = {'owner'} if explicit else {'owner', 'execution'}
    if (not isinstance(roles, dict) or set(roles) - allowed or (not partial and required - set(roles))):
        raise RunnerError('工作流须配置主 Agent，搭档角色须在工作区目录中登记')
    return {name: validate_role(item, name, allow_foreground=name != 'owner',
                                allow_native=explicit and name != 'owner') for name, item in roles.items()}


def handoff_config(snapshot, owner, root):
    from .local_models import agent_default, local_models
    from .routing import workspace_root

    roles = snapshot.get('role_configs') or {}
    initial = roles.get('owner', {})
    if initial.get('agent') == owner:
        return initial
    if snapshot.get('workflow_path') == 'builtin.local':
        return dict(agent=owner, model=None, effort=None, fast_mode=False)
    if roles:
        selected = agent_default(local_models(workspace_root(root)), owner)
        if selected['model']:
            return selected
    return {}


def validate_workflow_definition(wf_dict, policy):
    from ..util import RunnerError

    def visit(value, path='workflow'):
        if isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, f'{path}[{index}]')
        elif isinstance(value, dict):
            label = value.get('id', path)
            tier = value.get('tier')
            if value.get('role') in {'independent_plan', 'owner_decide', 'review'} and tier != 'main':
                raise RunnerError(f'{label}: {value["role"]} 必须使用 tier: main')
            if value.get('role') == 'independent_plan' and value.get('sandbox', 'read_only') != 'read_only':
                raise RunnerError(f'{label}: independent_plan 必须使用只读沙箱')
            if tier == 'execution':
                standard = value.get('mechanical_acceptance') or value.get('when') == 'mechanical_acceptance'
                if not standard:
                    raise RunnerError(f'{label}: execution 必须声明 mechanical_acceptance')
                if not policy.get('execution'):
                    raise RunnerError(f'{label}: 画像缺少 execution 配置')
            effects = value.get('side_effects') or value.get('external_side_effects')
            if effects and effects != 'owner_assigned_only':
                raise RunnerError(f'{label}: 外部副作用必须声明 owner_assigned_only')
            for key, child in value.items():
                visit(child, f'{path}.{key}')

    partner_roles = validate_partner_roles(wf_dict['partner_roles']) if 'partner_roles' in wf_dict else None
    if 'role_configs' in wf_dict:
        roles = validate_role_configs(wf_dict['role_configs'], partner_roles=partner_roles)
        if roles['owner']['agent'] != wf_dict['owner']['default']:
            raise RunnerError('默认主 Agent 须与工作流中的主 Agent 一致')
    visit(wf_dict)


def build_config_snapshot(workspace, wf_path, task_overrides):
    from ..util import RunnerError
    from .local_workflow import WORKFLOW, snapshot

    if wf_path != WORKFLOW or task_overrides.get('workflow_id') != WORKFLOW:
        raise RunnerError('此工作流已归档，只能查看历史记录')
    return snapshot(task_overrides)
