"""已绑定目录使用本地 Agent 处理任务，工作流由该目录决定。"""

from ..collaboration_matrix import TARGETS, partner_roles_for, runtime_collaboration
from ..util import RunnerError, digest
from .workspace_collaboration import (bound_task_collaboration, bound_task_owner, configured_partner_bindings,
                                      discover_agents)

WORKFLOW = 'builtin.local'
DEFINITION = """id: builtin.local
version: 1
owner:
  allowed: [codex, claude_code, dsh]
nodes:
  - {id: work, actor: owner, tier: main}
"""


def route(entry, account, overrides, *, root, registry):
    settings, matrix = bound_task_collaboration(entry, root, registry=registry)
    available = [r['id'] for r in discover_agents() if r['available'] and r['background']]
    owner = overrides.get('owner') or settings['default_owner'] or next(iter(available), None)
    if owner not in available:
        raise RunnerError('本机未找到所选后台 Agent，请在本机安装并配置，或选择另一个主 Agent')
    return dict(workspace=entry['id'], workspace_name=entry['name'], directory=entry['path'],
                workflow_path=WORKFLOW, workflow_id=WORKFLOW, local_collaboration=runtime_collaboration(settings),
                source='bound_workspace',
                reason='已绑定的本地工作区', start_workflow=None, account_default=entry['id'],
                owner=owner, owner_config=bound_task_owner(entry, owner, root, matrix),
                owner_source=overrides.get('owner_source', 'workflow_default'),
                dual_plan=False, dual_plan_source='workflow_default', chat_mode='direct',
                source_account=None if account == 'app' else account, tool_account='local',
                desensitize_required=False, confirmation=f'已归入{entry["name"]}。')


def snapshot(routing):
    overrides = routing.get('role_overrides') or {}
    if set(overrides) - {'owner'} or routing['owner'] not in TARGETS:
        raise RunnerError('通用任务请从绑定工作区选择主 Agent')
    owner = dict(agent=routing['owner'], model=None, effort=None, fast_mode=False)
    configured = routing.get('owner_handoff_config') or routing.get('owner_config', {})
    if configured.get('agent') == routing['owner']:
        owner.update(configured)
    owner.update(overrides.get('owner', {}))
    if owner['agent'] != routing['owner']:
        raise RunnerError('主 Agent 和模型设置不一致')
    settings = routing['local_collaboration']
    return dict(role_configs={'owner': owner, **configured_partner_bindings(settings, owner['agent'])},
                local_collaboration=settings, partner_roles=partner_roles_for(settings),
                workflow_path=WORKFLOW, workflow_yaml=DEFINITION,
                workflow_sha256=digest(DEFINITION.encode()), model_policy={'main': owner},
                owner=owner['agent'], owner_source=routing['owner_source'], dual_plan=False,
                dual_plan_source=routing['dual_plan_source'], routing=dict(routing))
