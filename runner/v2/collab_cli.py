"""通过本机 Agent 执行显式委派。"""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from ..collaboration_matrix import (BOT_ROLE_LABELS, CALLERS, COLLABORATION_TARGETS, bot_bindings, bot_default_prompt,
                                    bot_roles_for, detect_caller, runtime_collaboration, validate_bot_role_id, validate_role)
from .. import RunnerError

FOREGROUND_PEER_HEADER = (
    '你是独立只读 Bot。只依据下面冻结的 Brief 和已附在正文里的证据。'
    '请独立给出完整方案、取舍和待确认事项，用 Markdown 输出。\n\n'
)


COLLAB_COMMANDS = ('matrix', 'exec')
PRIVATE_SUBAGENT_COMMANDS = {'exec', 'delegate', 'codex'}
FOREGROUND_PATH = '/api/v2/foreground-delegation'
_FRONT_WAITING = {'pending', 'running'}
_FRONT_FAILURE = {'failed', 'cancelled', 'expired', 'declined'}
ANTIGRAVITY_ACCESS_ERROR = (
    'Antigravity Bot 只支持只读委派，写入任务请明确选择支持写入的 Bot'
)


def execution_attempt_from_env():
    attempt = os.environ.get('STEEP_EXECUTION_ATTEMPT')
    if attempt is not None:
        if not attempt.isascii() or not attempt.isdecimal():
            raise RunnerError('无效的节点执行代次')
        return int(attempt)


def add_generic_commands(commands):
    agents = commands.add_parser('agents', help='查询本机 Agent 和当前工作区的协作配置（JSON）')
    agents.add_argument('--workspace')
    agents.add_argument('--cwd', type=Path)
    delegate = commands.add_parser('delegate', help='显式委派给本机 Agent')
    # --tier 已有受管路由。带 --agent/--role 的调用直接启动一次本机 Bot。
    delegate.add_argument('--tier', choices=['execution'])
    delegate.add_argument('--agent', choices=COLLABORATION_TARGETS)
    delegate.add_argument('--role', metavar='ID', type=validate_bot_role_id,
                          help='当前工作区配置的 Bot 角色 ID，可用 ct agents 查询')
    delegate.add_argument('--mode', choices=('brief', 'workspace-read'),
                          help='为本次角色委派指定只读方式：brief 仅使用给定材料，workspace-read 读取绑定工作区')
    delegate.add_argument('--workspace')
    delegate.add_argument('--cwd', type=Path)
    delegate.add_argument('--title')
    source = delegate.add_mutually_exclusive_group()
    source.add_argument('--prompt')
    source.add_argument('--prompt-file', type=Path)
    delegate.add_argument('--write', action='store_true')
    delegate.add_argument('--read-only', action='store_true', help='本次委派只读执行')
    delegate.add_argument('--mechanical-acceptance')
    delegate.add_argument('--model')
    delegate.add_argument('--effort')
    speed = delegate.add_mutually_exclusive_group()
    speed.add_argument('--fast-mode', dest='fast_mode', action='store_true', default=None)
    speed.add_argument('--no-fast-mode', dest='fast_mode', action='store_false', default=None)


def request_foreground(client_factory, *, cwd, prompt, title, role, sandbox, model=None, effort=None,
                       workspace=None, task_id=None, node_id=None, role_id=None, role_name=None,
                       on_wait=None, abort=None):
    """由本机服务自动执行已绑定工作区内的只读 ACP 委派并回传结果。"""
    from time import monotonic, sleep
    from urllib.parse import quote
    from uuid import UUID, uuid4
    from .adapters import TurnResult

    if sandbox != 'read_only':
        raise RunnerError(ANTIGRAVITY_ACCESS_ERROR)
    body = dict(request_id=uuid4().hex, cwd=str(cwd), prompt=prompt, title=title, role=role, sandbox=sandbox)
    if model and model != 'follow_client':
        body['model'] = model
    for key, value in (('workspace', workspace), ('task_id', task_id), ('node_id', node_id), ('effort', effort),
                       ('role_id', role_id), ('role_name', role_name)):
        if value is not None:
            body[key] = value
    try:
        client = client_factory()
    except (OSError, RunnerError) as exc:
        raise RunnerError('请先启动本机 App 并完成登记，再发起 Antigravity 只读委派') from exc
    try:
        created = client._http(FOREGROUND_PATH, json.dumps(body, ensure_ascii=False).encode('utf-8'))
    except OSError as exc:
        raise RunnerError('无法连接本机服务，请先启动本机 App，再发起 Antigravity 只读委派') from exc
    if (not isinstance(created, dict) or not isinstance(created.get('receipt_token'), str)
            or not created['receipt_token']):
        raise RunnerError('本机服务返回了无效的 Antigravity 委派回执')
    try:
        UUID(created['id'])
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise RunnerError('本机服务返回了无效的 Antigravity 请求编号') from exc
    # 服务端允许保留 UUID 的规范或紧凑写法，以真实请求 ID 查询。
    path = FOREGROUND_PATH + '/' + quote(created['id'], safe='')
    client.headers = dict(client.headers, **{'X-Runner-Delegation': created['receipt_token']})

    def cancel():
        try:
            client._http(path + '/cancel', b'{}')
        except (OSError, RunnerError, ValueError):
            pass

    try:
        if on_wait:
            on_wait()
        deadline = monotonic() + 620
        while monotonic() < deadline:
            if abort and abort():
                cancel()
                return TurnResult(error='已取消 Antigravity 委派', exit_code=130)
            try:
                state = client._http(path)
            except OSError as exc:
                raise RunnerError('与本机 App 的连接中断，无法取得 Antigravity 答复') from exc
            status = state.get('status') if isinstance(state, dict) else None
            if status in _FRONT_WAITING:
                sleep(0.5)
                continue
            result = state.get('result') if isinstance(state, dict) else None
            if status == 'succeeded':
                if (not isinstance(result, dict) or not isinstance(result.get('text'), str)
                        or not result['text'].strip() or not isinstance(result.get('session_id'), str)
                        or not result['session_id'] or result.get('exit_code') not in (None, 0)
                        or result.get('error')):
                    raise RunnerError('Antigravity 委派未返回正式 ACP 答复与会话 ID')
                isolation = result.get('isolation')
                if role == 'peer' and isolation != 'brief_only':
                    raise RunnerError('Antigravity Peer 未返回 Brief-only 盲写隔离证据')
                files = result.get('read_files')
                return TurnResult(text=result['text'], session_id=result['session_id'],
                                  model_confirmed=result.get('model_confirmed'),
                                  effort_confirmed=result.get('effort_confirmed'),
                                  read_files=[item for item in files if isinstance(item, str)]
                                  if isinstance(files, list) else [],
                                  isolation=isolation if role == 'peer' else None)
            if status in _FRONT_FAILURE:
                labels = dict(failed='Antigravity 委派执行失败', cancelled='已取消 Antigravity 委派',
                              expired='Antigravity 委派已过期，请重新发起', declined='Antigravity 委派未获授权')
                error = result.get('error') if isinstance(result, dict) else None
                return TurnResult(error=error or labels[status], exit_code=130 if status == 'cancelled' else 2)
            raise RunnerError('本机服务返回了未知的 Antigravity 委派状态')
        cancel()
        return TurnResult(error='等待 Antigravity 委派答复超时', exit_code=2)
    except KeyboardInterrupt:
        cancel()
        return TurnResult(error='已取消 Antigravity 委派', exit_code=130)
    except (RunnerError, ValueError):
        cancel()
        raise


def add_commands(commands, names=COLLAB_COMMANDS):
    for name in names:
        command = commands.add_parser(name)
        command.add_argument('--caller', choices=CALLERS)
        command.add_argument('--workspace')
        command.add_argument('--cwd', type=Path)
        if name == 'matrix':
            continue
        command.add_argument('prompt', nargs='?')
        source = command.add_mutually_exclusive_group()
        source.add_argument('--prompt', dest='input_text')
        source.add_argument('--prompt-file', dest='input_file', type=Path)
        command.add_argument('--title')
        command.add_argument('--json', dest='as_json', action='store_true')
        command.add_argument('--role', metavar='ID', type=validate_bot_role_id,
                             help='按稳定 ID 选择机械执行角色')
        command.add_argument('--sandbox', choices=('read_only', 'workspace_write'))
        command.add_argument('--write', action='store_true')
        command.add_argument('--mechanical-acceptance')


def _payload(positional, input_text, input_file, cwd):
    if sum(value is not None for value in (positional, input_text, input_file)) != 1:
        raise RunnerError('请通过位置参数、文字选项或文件选项提供一份输入')
    if input_file is not None:
        value = (cwd / input_file.expanduser()).read_text(encoding='utf-8')
    elif positional == '-':
        value = sys.stdin.read()
    else:
        value = positional if positional is not None else input_text
    if not value.strip():
        raise RunnerError('输入内容不能为空')
    return value


def _report_start(client_factory, data_dir, cwd, target, title, role, sandbox, key):
    task, parent = os.environ.get('STEEP_TASK_ID'), os.environ.get('STEEP_NODE_ID')
    if not (task and parent and (data_dir / 'device.json').is_file()):
        return None, None
    attempt = execution_attempt_from_env()
    try:
        client = client_factory()
        fields = dict(title=title, role=role, key=key, tool=target['agent'],
                      cwd=str(cwd), sandbox=sandbox, tier='main' if role == 'independent_plan' else 'execution',
                      model_configured=target['model'], effort_configured=target['effort'], pid=os.getpid())
        if attempt is not None:
            fields['parent_execution_attempt'] = attempt
        node = client.report('node.start', task_id=task, parent_node_id=parent,
                             actor=target['agent'], **fields)
        return client, node
    except Exception:
        if attempt is not None:
            raise
        # 上报不可用时，本地 Bot 继续执行。
        return None, None


def _report_finish(client, node, result, code, error):
    if not node:
        return
    fields = {} if result is None else dict(
        output_text=result.text, session_id=result.session_id, transcript_path=result.transcript_path,
        model_confirmed=result.model_confirmed, effort_confirmed=result.effort_confirmed,
        service_tier_confirmed=result.service_tier_confirmed, usage=result.usage, read_files=result.read_files)
    try:
        client.report('node.finish', node_id=node['id'], status='failed' if code else 'succeeded',
                      exit_code=code, error_text=error, delegate=True, **fields)
    except Exception:
        pass


def _generic_workspace(root, data_dir, params):
    from .workspace_registry import WorkspaceRegistry

    registry = WorkspaceRegistry(root, data_dir)
    selection = params.get('workspace')
    workspace = registry.find_by_label(selection) if selection else None
    if selection and not workspace:
        raise RunnerError('指定的工作区尚未绑定')
    directory = params.get('cwd') or (Path(workspace['path']) if workspace else Path.cwd())
    cwd = directory.expanduser().resolve()
    if not cwd.is_dir():
        raise RunnerError('工作目录不存在')
    workspace = workspace or registry.for_path(cwd)
    if workspace and registry.for_path(cwd) != workspace:
        raise RunnerError('工作目录不属于指定的工作区')
    bound = os.environ.get('STEEP_BOUND_WORKSPACE')
    if bound and not cwd.is_relative_to(Path(bound).resolve()):
        raise RunnerError('委派目录须位于当前会话绑定的工作区内')
    return workspace, cwd, registry


def _delegation_write_dirs(sandbox, workspace, cwd):
    if sandbox != 'workspace_write' or not workspace:
        return ()
    root = Path(workspace['path']).resolve()
    if bound := os.environ.get('STEEP_BOUND_WORKSPACE'):
        caller_root = Path(bound).resolve()
        if caller_root.is_relative_to(root):
            root = caller_root
        elif not root.is_relative_to(caller_root):
            return ()
    return (str(root),) if root != cwd and cwd.is_relative_to(root) else ()


def capabilities(root, data_dir, params, *, native=None):
    from .collab_mentions import mention_targets
    from .workspace_collaboration import discover_agents, effective_collaboration

    workspace, cwd, registry = (native.entry, native.cwd, None) if native else _generic_workspace(root, data_dir, params)
    settings, source = effective_collaboration(workspace, cwd, registry=registry, data_dir=data_dir)
    if settings is not None:
        settings = runtime_collaboration(settings)
    caller = detect_caller() or (settings or {}).get('default_owner')
    agents = discover_agents()
    return dict(version=1, cwd=str(cwd), workspace=workspace, caller=caller,
                agents=agents, collaboration=settings, collaboration_source=source,
                mention_targets=mention_targets(settings, caller, agents) if workspace is not None else [],
                partner_roles=bot_roles_for(settings) if settings is not None else {},
                delegation=dict(command='ct delegate', default_access='read_only',
                                default_access_by_agent={'codex': 'danger_full_access'} if workspace else {},
                                role_modes=['brief', 'workspace-read'],
                                configured_partner='--role', explicit_partner='--agent'))


def run_generic_delegate(params, root, data_dir, client_factory, *, native=None):
    context = (native.entry, native.cwd, None) if native else _generic_workspace(root, data_dir, params)
    code, receipt = _delegate(params, data_dir, client_factory, context, native=native)
    print(json.dumps(receipt, ensure_ascii=False))
    return code


def _delegate(params, data_dir, client_factory, context, *, native=None, settings=None, text=None):
    from dataclasses import asdict, replace

    from ..util import uid
    from .adapters import AgentTurn, ClaudeCodeRunner, CodexRunner
    from .dsh_runtime import DshRunner
    from .workspace_collaboration import agent_binary, effective_collaboration

    workspace, cwd, registry = context
    owner = detect_caller(explicit=params.get('caller'))
    selected_role, agent = params['role'], params['agent']
    role_id, kind, display = 'execution', 'execution', BOT_ROLE_LABELS['execution']
    mode = params.get('mode')
    if mode and (not selected_role or params['write']):
        raise RunnerError('--mode 仅用于 --role，只支持只读委派，不能与 --write 一起使用')
    if mode == 'workspace-read' and not workspace:
        raise RunnerError('workspace-read 需要已绑定的工作区目录')
    configured, selected = {}, None
    if selected_role is not None:
        if workspace is None:
            raise RunnerError('按角色委派须先绑定工作区')
        role_id = validate_bot_role_id(selected_role)
        if settings is None:
            settings, _ = effective_collaboration(workspace, cwd, registry=registry, data_dir=data_dir)
        roles = bot_roles_for(settings)
        selected = roles.get(role_id)
        if selected is None:
            raise RunnerError(f'当前工作区不存在 Bot 角色 {role_id}，请用 ct agents 查看可用角色')
        kind, display = selected['kind'], selected['name']
        owner = owner or settings.get('default_owner')
        configured = bot_bindings(settings, owner).get(role_id)
        if not configured:
            raise RunnerError(f'本机尚未绑定 Bot 角色 {role_id}')
        if agent and agent != configured['agent']:
            raise RunnerError(f'--agent 与 Bot 角色 {role_id} 的绑定不一致')
        agent = configured['agent']
    if params.get('read_only') and params['write']:
        raise RunnerError('--read-only 不能与 --write 一起使用')
    options = dict(agent=agent, **{key: (params[key] if params.get(key) is not None else configured.get(key))
                                for key in ('model', 'effort', 'fast_mode')})
    if params.get('fast_mode') is True and agent != 'codex':
        raise RunnerError('当前 Bot 不支持快速模式')
    options['fast_mode'] = agent == 'codex' and options['fast_mode'] is True
    target = validate_role(options, 'Bot', allow_foreground=True, allow_native=True)
    runtime_kind = ('peer' if mode == 'brief' else 'execution') if mode else kind
    peer = runtime_kind == 'peer'
    if peer and params['write']:
        raise RunnerError('独立 Peer 仅支持只读')
    binary = agent_binary(agent)
    if not binary:
        raise RunnerError(f'本机找不到可执行的 {agent}')
    raw = params['prompt']
    task = text if text is not None else _payload('-' if raw == '-' else None, raw if raw != '-' else None, params['prompt_file'], cwd)
    title = params['title'] or next(line.strip() for line in task.splitlines() if line.strip())[:60]
    sandbox = params.get('sandbox') or ('workspace_write' if params['write'] else None)
    if mode or peer or params.get('read_only'):
        sandbox = 'read_only'
    elif sandbox is None:
        sandbox = 'danger_full_access' if agent == 'codex' and workspace else 'read_only'
    tier = 'main' if peer else 'execution'
    key = ('peer.' if peer else 'delegate.') + uid()
    instructions = '按本次任务书执行，并汇报结果、涉及路径和验证事实。权限或网络受限时，说明受限步骤。'
    if mode == 'brief':
        instructions = '在独立的只读会话中完成本次任务。只使用本次任务书给定的材料，禁止读取工作区或调用其他工具。'
    elif mode == 'workspace-read':
        instructions = ('在已绑定工作区内只读执行本次任务，按任务书要求交付。'
                        '不能写入文件、对外发送信息、读取其他工作区或继续委派。')
    elif peer:
        instructions = ('在独立只读会话中评估下列输入。只读取本次指定材料。'
                        '未经授权的内容或待确认事项写入结果，禁止自行委派。')
    header = FOREGROUND_PEER_HEADER if peer and not mode and agent == 'antigravity' else instructions + '\n\n'
    defaults = bot_default_prompt(selected)
    prompt = header + (defaults.lstrip() + '\n\n【本轮任务】\n' if defaults else '') + task
    if params['mechanical_acceptance']:
        prompt += '\n\n验收标准：' + params['mechanical_acceptance']
    runner_type = {'codex': CodexRunner, 'claude_code': ClaudeCodeRunner, 'dsh': DshRunner}.get(agent)
    runner = runner_type(binary) if runner_type else None
    role_name = 'independent_plan' if peer else 'mechanical_execution'
    workspace_root = Path(workspace['path']) if workspace else cwd
    client, node = _report_start(client_factory, data_dir, cwd, target, title, role_name, sandbox, key)
    session_id = runner.new_session() if agent == 'claude_code' else None
    turn = AgentTurn(prompt, cwd, node['task_id'] if node else key, node['id'] if node else key,
                     agent, tier, sandbox, {tier: dict(instructions=instructions)},
                     data_dir, 'local', session_id=session_id, independent=peer, workspace_root=workspace_root,
                     model=target['model'], effort=target['effort'], fast_mode=target['fast_mode'],
                     subagent_role=runtime_kind, native_workspace=True, delegation_mode=mode,
                     add_dirs=_delegation_write_dirs(sandbox, workspace, cwd))
    result, error, code = None, None, 2
    try:
        if runner is None:
            if os.environ.get('STEEP_TASK_ID') and os.environ.get('STEEP_NODE_ID') and not node:
                raise RunnerError('无法将 Antigravity 委派关联到当前受管任务')
            foreground = native.request_bot if native else request_foreground
            result = foreground(client_factory, cwd=cwd, prompt=prompt, title=title, role=runtime_kind,
                                        sandbox=sandbox, workspace=workspace['id'] if workspace else None,
                                        model=target['model'],
                                        role_id=role_id, role_name=display,
                                        effort=target['effort'], task_id=node['task_id'] if node else None,
                                        node_id=node['id'] if node else None, on_wait=_notice_front_request)
        elif mode == 'brief':
            with TemporaryDirectory(prefix='steep-brief-') as temporary:
                brief_cwd = Path(temporary).resolve()
                if brief_cwd.is_relative_to(workspace_root):
                    raise RunnerError('无法在绑定工作区之外创建本轮材料隔离目录')
                result = runner.run(replace(turn, cwd=brief_cwd), lambda **_: None)
                if not result.error and result.exit_code == 0:
                    result.isolation = 'brief_only'
        else:
            result = runner.run(turn, lambda **_: None)
        if sys.platform == 'darwin' and result.exit_code == 71:
            error = '当前会话的 macOS 沙箱阻止了 Bot 初始化其工具沙箱'
        else:
            error = result.error or (f'Bot 退出码为 {result.exit_code}' if result.exit_code else None)
        if not error and not result.text.strip():
            error = 'Bot 未返回有效正文'
        code = (result.exit_code if result.exit_code > 0 else 2) if error else 0
    except PermissionError:
        error = f'当前会话的权限阻止启动 {agent}'
    except (OSError, RunnerError, ValueError) as exc:
        error = str(exc)
    finally:
        _report_finish(client, node, result, code, error)
    receipt = asdict(result) if result else {}
    if receipt.get('isolation') is None:
        receipt.pop('isolation', None)
    return code, dict(version=1, agent=agent, role=role_id, role_kind=kind, role_name=display,
                      cwd=str(cwd), title=title, sandbox=sandbox,
                      **({'mode': mode} if mode else {}),
                      node_id=node['id'] if node else None, **{**receipt, 'error': error, 'exit_code': code})


def _notice_front_request():
    print('Antigravity 只读委派已提交，本机会自动执行。可用 Ctrl-C 取消。', file=sys.stderr, flush=True)


def run(command, params, root, data_dir, client_factory, *, native=None):
    from .workspace_collaboration import effective_collaboration
    from .workspace_role_rules import routing_for

    workspace, cwd, registry = (native.entry, native.cwd, None) if native else _generic_workspace(root, data_dir, params)
    settings, _ = effective_collaboration(workspace, cwd, registry=registry, data_dir=data_dir)
    owner = detect_caller(explicit=params['caller']) or settings['default_owner']
    if command == 'matrix':
        print(json.dumps(dict(caller=owner, workspace=workspace['id'] if workspace else None,
                              default_owner=settings['default_owner'], default_roles=settings.get('default_roles', {}),
                              **bot_bindings(settings, owner)), ensure_ascii=False))
        return 0

    if not workspace:
        raise RunnerError('请先绑定当前工作区，再委派执行角色')
    routing = routing_for(workspace).get('execution', {})
    role = params['role'] or routing.get(owner, routing.get('*', settings.get('default_roles', {}).get('execution')))
    if not role or bot_roles_for(settings).get(role, {}).get('kind') != 'execution':
        raise RunnerError('本机尚未设置有效的默认执行角色')
    target = bot_bindings(settings, owner).get(role)
    if target is None:
        raise RunnerError(f'本机尚未绑定 Bot 角色 {role}')
    text = _payload(params['prompt'], params['input_text'], params['input_file'], cwd)
    if params['write'] and params['sandbox'] == 'read_only':
        raise RunnerError('--sandbox read_only 不能与 --write 一起使用')
    delegate = dict(params, role=role, agent=None, write=params['write'] or params['sandbox'] == 'workspace_write')
    code, receipt = _delegate(delegate, data_dir, client_factory, (workspace, cwd, registry), native=native,
                              settings=settings, text=text)
    if code:
        print(receipt['error'], file=sys.stderr)
    elif params['as_json']:
        print(json.dumps(dict(role=role, workspace=workspace['id'], caller=owner, target={key: target.get(key)
                              for key in ('agent', 'model', 'effort', 'fast_mode')},
                              title=receipt['title'], sandbox=receipt['sandbox'], session_id=receipt.get('session_id'),
                              output=receipt['text']), ensure_ascii=False))
    else:
        output = receipt['text']
        print(output, end='' if output.endswith('\n') else '\n')
    return code
