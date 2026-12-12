"""Steep 本机任务上报 CLI。"""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys

from .. import RunnerError
from ..legacy_install import INSTALL_MIGRATION_RECEIPT, default_data_dir, migrate_legacy_install, normalize_environment
from .collab_cli import (COLLAB_COMMANDS, PRIVATE_SUBAGENT_COMMANDS, add_commands, add_generic_commands,
                         execution_attempt_from_env)


def _operation(parser, name, operation):
    command = parser.add_parser(name)
    command.set_defaults(operation=operation)
    return command


def _task_arg(parser):
    parser.add_argument('--task', dest='task_id')


def _text_file(value):
    return Path(value).expanduser().read_text(encoding='utf-8')


def _options(value):
    import csv

    if value is None:
        return None
    if value.lstrip().startswith(('[', '{', '"')):
        return json.loads(value)
    return [part.strip() for part in next(csv.reader([value])) if part.strip()]


def _parser(collab_command=None):
    parser = argparse.ArgumentParser(prog='steep', description='本机 Agent 协作与任务上报')
    parser.add_argument('--data-dir', type=Path, default=default_data_dir())
    parser.add_argument('--workspace-root', type=Path, default=os.environ.get('STEEP_WORKSPACE_ROOT'))
    parser.add_argument('--report-id', help='重试同次上报时，可指定原请求 ID')
    commands = parser.add_subparsers(dest='command', required=True)
    if collab_command:
        add_commands(commands, (collab_command,))
        return parser
    from .schema import TRUTH_KINDS
    from .workflows import EVENTS

    for name in ('status', 'doctor'):
        commands.add_parser(name)
    commands.add_parser('tasks').add_argument('--limit', type=int)
    commands.add_parser('show').add_argument('task_id')
    tasks = commands.add_parser('task').add_subparsers(dest='subcommand', required=True)
    op = _operation(tasks, 'open', 'task.open')
    op.add_argument('--workflow', dest='workflow_id', default='workspace')
    op.add_argument('--workspace')
    for name in ('title', 'goal', 'owner', 'request-id'):
        op.add_argument('--' + name)
    op.add_argument('--conversation-id', dest='origin_conversation_id')
    op = _operation(tasks, 'touch', 'task.touch')
    _task_arg(op)
    op.add_argument('--text')
    op.add_argument('--truth', choices=sorted(TRUTH_KINDS), default='agent_reported')
    op = _operation(tasks, 'deliver', 'task.deliver')
    _task_arg(op)
    op.add_argument('--summary', required=True)
    op.add_argument('--report-file', dest='result_text', type=_text_file)

    nodes = commands.add_parser('node').add_subparsers(dest='subcommand', required=True)
    op = _operation(nodes, 'start', 'node.start')
    op.add_argument('--task', dest='task_id', required=True)
    for name in ('key', 'title', 'role', 'actor', 'tool'):
        op.add_argument('--' + name, required=True)
    for name in ('session-id', 'cwd', 'model-configured', 'effort-configured', 'model-confirmed',
                 'effort-confirmed', 'service-tier-confirmed', 'tier', 'sandbox', 'parent-node-id'):
        op.add_argument('--' + name)
    op.add_argument('--pid', type=int)
    op.add_argument('--truth', dest='status_truth', choices=sorted(TRUTH_KINDS), default='fact')
    op.add_argument('--transcript', dest='transcript_path')
    op = _operation(nodes, 'progress', 'node.progress')
    op.add_argument('--node', dest='node_id', required=True)
    op.add_argument('--text', required=True)
    for name in ('session-id', 'model-confirmed', 'effort-confirmed', 'service-tier-confirmed', 'cwd'):
        op.add_argument('--' + name)
    op.add_argument('--pid', type=int)
    op.add_argument('--truth', dest='status_truth', choices=sorted(TRUTH_KINDS), default='agent_reported')
    op = _operation(nodes, 'finish', 'node.finish')
    op.add_argument('--node', dest='node_id', required=True)
    op.add_argument('--status', choices=['succeeded', 'failed', 'interrupted'], required=True)
    op.add_argument('--summary')
    op.add_argument('--output-file', dest='output_text', type=_text_file)
    op.add_argument('--exit-code', type=int)
    op.add_argument('--transcript', dest='transcript_path')

    op = _operation(commands, 'ask', 'question.ask')
    _task_arg(op)
    op.add_argument('--node', dest='node_id')
    op.add_argument('--session-id')
    op.add_argument('--question', dest='prompt_text', required=True)
    op.add_argument('--options', type=_options)
    add_generic_commands(commands)
    from .workspace_role_workflows import add_commands as add_workflow_commands

    add_workflow_commands(commands)
    actions = commands.add_parser('action').add_subparsers(dest='subcommand', required=True)
    op = _operation(actions, 'lease', 'action.lease')
    _task_arg(op)
    op.add_argument('--node', dest='node_id')
    op.add_argument('--actor')
    op.add_argument('--type', dest='action_type', required=True)
    op.add_argument('--payload-json', dest='payload', type=json.loads, required=True)
    op = _operation(actions, 'finish', 'action.finish')
    op.add_argument('--key', required=True)
    op.add_argument('--actor')
    op.add_argument('--status', choices=['succeeded', 'failed', 'unknown_needs_check'], required=True)
    op.add_argument('--result-json', dest='result', type=json.loads)
    op.add_argument('--error')
    commands.add_parser('codex', help='透传 Codex 命令，并上报已关联的 exec')
    hook = commands.add_parser('hook', help='处理 Antigravity Hook')
    hook.add_argument('--client', choices=['antigravity'], required=True)
    hook.add_argument('--event', choices=EVENTS, required=True)
    add_commands(commands)
    return parser


def main(argv=None):
    try:
        normalize_environment()
        arguments = list(sys.argv[1:] if argv is None else argv)
        # Keep every argument after "codex" intact, including its --help.
        index = 0
        while index < len(arguments) and arguments[index].startswith('--'):
            option = arguments[index].partition('=')[0]
            if option not in {'--workspace-root', '--data-dir', '--report-id'}:
                break
            index += 1 if '=' in arguments[index] else 2
        codex_args = None
        candidate = arguments[index] if index < len(arguments) else None
        if candidate == 'codex':
            codex_args, arguments = arguments[index + 1:], arguments[:index + 1]
        parser = _parser(candidate if candidate in COLLAB_COMMANDS else None)
        params = vars(parser.parse_args(arguments))
        command = params.pop('command')
        data_dir = params.pop('data_dir').expanduser().resolve()
        root = (params.pop('workspace_root') or data_dir / 'workspace').expanduser().resolve()
        if os.environ.get('STEEP_INDEPENDENT_PHASE'):
            raise RunnerError('独立方案阶段禁止调用 ct，请将疑问写入待确认事项')
        if os.environ.get('STEEP_SUBAGENT_ROLE') and command in PRIVATE_SUBAGENT_COMMANDS:
            raise RunnerError('当前处于受管执行子进程内，禁止递归委派')

        if command in (*COLLAB_COMMANDS, 'agents', 'workflows', 'delegate') or params.get('operation') == 'task.open':
            legacy_root = migrate_legacy_install(data_dir)
            if (data_dir / INSTALL_MIGRATION_RECEIPT).is_file():
                from .legacy_roles import migrate_legacy_roles
                from .workspace_registry import WorkspaceRegistry

                registry = WorkspaceRegistry(root, data_dir, legacy_root=legacy_root)
                migrate_legacy_roles(registry, legacy_root)

        def client_factory():
            from .client import CTClient
            return CTClient(data_dir, root)

        if command in COLLAB_COMMANDS:
            from .collab_cli import run
            return run(command, params, root, data_dir, client_factory)
        if command == 'agents':
            from .collab_cli import capabilities
            print(json.dumps(capabilities(root, data_dir, params), ensure_ascii=False))
            return 0
        if command == 'workflows':
            from .workspace_role_workflows import cli

            return cli(root, data_dir, params)
        if command == 'delegate' and not params.get('tier'):
            from .collab_cli import run_generic_delegate
            if not (params['agent'] or params['role']):
                raise RunnerError('请指定 --agent，或用 --role 选择配置中的 Bot')
            return run_generic_delegate(params, root, data_dir, client_factory)
        if command == 'delegate' and params.get('mode'):
            raise RunnerError('--mode 只用于 --role，不能与受管 --tier 一起使用')
        if command == 'codex':
            from .codex_wrapper import run
            return run(client_factory, data_dir, codex_args)
        if command == 'hook':
            from .ag_hook import run
            return run(client_factory, root, data_dir, params['event'])
        from .workflows import conversation_context

        client = client_factory()
        report_id = params.pop('report_id')
        operation = params.pop('operation', None)
        params.pop('subcommand', None)
        env_task = os.environ.get('STEEP_TASK_ID') or os.environ.get('RUNNER_TASK_ID')
        env_node = os.environ.get('STEEP_NODE_ID')
        env_actor = os.environ.get('STEEP_TASK_OWNER')
        attempt = execution_attempt_from_env()
        if command == 'delegate':
            import re
            from .workflow_engine import WorkflowEngine
            if not env_task or not env_node:
                raise RunnerError('ct delegate 只能在受管 owner 节点内执行')
            for name in ('agent', 'role', 'workspace', 'cwd', 'write', 'prompt_file', 'model', 'effort', 'fast_mode', 'mode'):
                value = params.pop(name)
                if value is not None and (name not in ('write',) or value):
                    raise RunnerError('受管 --tier 与显式委派选项不能混用')
            if not (params['title'] and params['prompt']):
                raise RunnerError('受管委派须提供 --title 和 --prompt')
            params.pop('tier')
            if not params['mechanical_acceptance']:
                match = re.search(r'(?:机械验收(?:标准)?|完成标准|mechanical_acceptance)\s*[:：]\s*(.+)',
                                  params['prompt'], re.I)
                params['mechanical_acceptance'] = match[1] if match else None
            result = client._local(lambda store: WorkflowEngine(store).delegate(
                env_task, env_node, execution_attempt=attempt, **params))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result['status'] == 'succeeded' else 2
        if operation:
            if operation in {'question.ask', 'action.lease'}:
                params['task_id'] = params['task_id'] or env_task
                params['node_id'] = params['node_id'] or env_node
                if not params['task_id'] or (operation == 'action.lease' and not params['node_id']):
                    raise RunnerError('请指定任务与节点，或从受管节点调用 ct')
                if env_node and (params['task_id'], params['node_id']) != (env_task, env_node):
                    raise RunnerError('受管节点仅能操作自己的任务与节点')
            if operation in {'action.lease', 'action.finish'}:
                params['actor'] = params['actor'] or env_actor
                if not params['actor'] or (env_actor and params['actor'] != env_actor):
                    raise RunnerError('请使用当前获授权的执行者')
            if operation == 'action.finish' and env_node:
                params['node_id'] = env_node
            if attempt is not None and operation in {'question.ask', 'action.lease', 'action.finish'}:
                params['execution_attempt'] = attempt
            if attempt is not None and env_node:
                if operation == 'node.start' and params['parent_node_id'] == env_node:
                    params['parent_execution_attempt'] = attempt
                if operation in {'node.progress', 'node.finish'} and params['node_id'] == env_node:
                    params['execution_attempt'] = attempt
            if operation == 'task.open':
                conversation_id, _ = conversation_context()
                params['origin_conversation_id'] = params['origin_conversation_id'] or conversation_id
                if env_task and not conversation_id:
                    params['task_id'] = env_task
                if not params.get('task_id'):
                    from .workspace_registry import WorkspaceRegistry

                    registry = WorkspaceRegistry(root, data_dir)
                    cwd = Path.cwd().resolve()
                    chosen = params['workspace']
                    entry = registry.find_by_label(chosen) if chosen else registry.for_path(cwd)
                    if entry is None:
                        raise RunnerError('请从已绑定的工作区执行，或用 --workspace 指定已绑定的工作区')
                    params['workspace'] = entry['id']
                if (conversation_id and params['origin_conversation_id'] == conversation_id
                        and params['owner'] in {None, 'antigravity'}):
                    scope = params['workspace']
                    if not cwd.is_relative_to(Path(entry['path'])):
                        cwd = Path(entry['path'])
                    workflow = params['workflow_id']
                    if workflow == 'workspace':
                        workflow = 'antigravity.manual'
                    owner = client.report('ag.owner', report_id=report_id or params['request_id'], source='ct task open',
                                          conversation_id=conversation_id, workspace=scope, workflow_id=workflow,
                                          title=params['title'], goal=params['goal'], cwd=str(cwd) if cwd else None)
                    task = owner or client.report('ag.lookup', conversation_id=conversation_id)
                    if not task:
                        raise RunnerError('Antigravity 任务登记失败')
                    result = client.show(task.get('task_id') or task['id'])
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                    return 0
            if operation in {'task.touch', 'task.deliver'}:
                params['task_id'] = params['task_id'] or env_task
                if not params['task_id']:
                    conversation_id, _ = conversation_context()
                    task = client.report('ag.lookup', conversation_id=conversation_id) if conversation_id else None
                    params['task_id'] = task['id'] if task else None
                if not params['task_id']:
                    parser.error('请用 --task 指定任务 ID，或设置 STEEP_TASK_ID / RUNNER_TASK_ID')
                if operation == 'task.touch' and env_node and params['task_id'] == env_task:
                    params.update(node_id=env_node, execution_attempt=attempt)
            result = client.report(operation, report_id=report_id, **params)
        else:
            result = getattr(client, command)(**params)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (RunnerError, ValueError, OSError, KeyError, sqlite3.Error) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
