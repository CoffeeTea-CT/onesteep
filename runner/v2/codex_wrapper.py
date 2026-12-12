"""Run native Codex arguments and report observations when linked to a task."""
from contextlib import ExitStack
from dataclasses import dataclass
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from .ag_hook import log_failure
from .rollout import rollout_path, runtime_observations
from .schema import TERMINAL_TASK_STATES, session_uuid
from .workflows import conversation_context

VALUE_OPTIONS = {
    '-m': 'model', '--model': 'model',
    '-s': 'sandbox', '--sandbox': 'sandbox',
    '-C': 'cd', '--cd': 'cd',
    '-o': 'output', '--output-last-message': 'output',
    '-c': 'config', '--config': 'config',
    '-i': 'image', '--image': 'image',
    '-p': 'profile', '--profile': 'profile',
    '--enable': 'enable', '--disable': 'disable', '--remote': 'remote',
    '--remote-auth-token-env': 'remote_auth_token_env', '--local-provider': 'local_provider',
    '--add-dir': 'add_dir', '--thread-source': 'thread_source', '--output-schema': 'output_schema',
    '--color': 'color', '--cyber-access-program': 'cyber_access_program', '--base': 'base',
    '--commit': 'commit', '--title': 'title',
}
SUBCOMMANDS = {'resume', 'fork', 'review'}


@dataclass
class ExecOptions:
    cwd: str
    model: str = None
    effort: str = None
    sandbox: str = None
    output: str = None
    prompt: str = None
    json_output: bool = False
    help_only: bool = False
    explicit_permissions: bool = False
    subcommand_index: int = None


def parse_exec(argv, base=None):
    """Inspect a copy of the arguments. Codex owns argument validation."""
    base = Path(base or Path.cwd()).expanduser()
    values = {}
    config = {}
    positional = []
    subcommand = None
    options = ExecOptions(cwd=str(base))
    previous = None
    after_separator = False
    for index, token in enumerate(argv):
        if previous:
            values[previous] = token
            if previous == 'config':
                key, _, value = token.partition('=')
                config[key.strip()] = value.strip().strip('"\'')
            previous = None
            continue
        if not after_separator and token == '--':
            after_separator = True
            continue
        if not after_separator and token.startswith('-') and token != '-':
            name, separator, value = token.partition('=')
            field = VALUE_OPTIONS.get(name)
            if not field and token[:2] in VALUE_OPTIONS and not token.startswith('--'):
                field, separator, value = VALUE_OPTIONS[token[:2]], '=', token[2:].lstrip('=')
            if field and separator:
                values[field] = value
                if field == 'config':
                    key, _, value = value.partition('=')
                    config[key.strip()] = value.strip().strip('"\'')
            elif field:
                previous = field
            elif token == '--json':
                options.json_output = True
            elif token in {'--full-auto', '--dangerously-bypass-approvals-and-sandbox'}:
                options.explicit_permissions = True
            elif token in {'--help', '-h', '--version', '-V'}:
                options.help_only = True
            continue
        if not after_separator and not positional and subcommand is None:
            if token == 'help':
                options.help_only = True
            if token in SUBCOMMANDS:
                subcommand = token
                options.subcommand_index = index
                continue
        positional.append(token)
    if subcommand in {'resume', 'fork'} and '--last' not in argv:
        positional = positional[1:]
    options.prompt = positional[0] if positional and positional[0] != '-' else None
    options.model = values.get('model') or config.get('model')
    options.effort = config.get('model_reasoning_effort')
    options.sandbox = values.get('sandbox') or config.get('sandbox_mode')
    options.explicit_permissions |= bool(
        {'sandbox', 'profile'}.intersection(values)
        or {'sandbox_mode', 'default_permissions', 'approval_policy'}.intersection(config))
    options.output = values.get('output')
    options.cwd = str((base / values.get('cd', '.')).resolve())
    return options


def _admit(client, options):
    conversation_id, metadata = conversation_context()
    explicit_id = os.environ.get('STEEP_TASK_ID') or os.environ.get('RUNNER_TASK_ID')
    if not (conversation_id or explicit_id):
        return None, {}
    task = (client.show(explicit_id) if explicit_id else
            client.report('ag.lookup', conversation_id=conversation_id, explicit_only=True))
    if not task or task['status'] in TERMINAL_TASK_STATES or (
            conversation_id and task['origin_conversation_id'] not in {None, conversation_id}):
        return None, {}
    if task['owner'] == 'antigravity':
        owner = client.report('ag.owner', task_id=task['id'],
                              conversation_id=conversation_id or task['origin_conversation_id'],
                              source='ct codex exec', cwd=options.cwd)
        if not owner:
            return None, {}
    return task['id'], metadata


def _configured(workspace, options):
    return dict(model_configured=options.model, effort_configured=options.effort)


def _stream_event(event, observations, report):
    kind = event.get('type')
    if kind == 'thread.started' and session_uuid(event.get('thread_id')):
        observations['session_id'] = event['thread_id']
        report('node.progress', session_id=event['thread_id'], text='Codex 会话已启动',
               source='Codex thread.started')
    elif kind in {'item.started', 'item.completed'}:
        item = event.get('item') or {}
        item_type = item.get('type')
        if kind == 'item.completed' and item_type == 'agent_message' and isinstance(item.get('text'), str):
            observations['message'] = item['text']
        label = {
            'agent_message': '回复', 'command_execution': '命令', 'file_change': '文件变更',
            'mcp_tool_call': '工具调用', 'reasoning': '推理', 'web_search': '搜索',
        }.get(item_type, '执行项')
        verb = '已开始' if kind == 'item.started' else '已完成'
        report('node.progress', text=f'Codex {verb}{label}', source=f'Codex {kind}')
    elif kind == 'turn.completed':
        usage = event.get('usage')
        if isinstance(usage, dict):
            observations['usage'] = usage
        report('node.progress', text='Codex 本轮已完成', usage=observations.get('usage'),
               source='Codex turn.completed')


def _forward_signals(stack, process):
    def forward(number, _frame):
        try:
            process.send_signal(number)
        except ProcessLookupError:
            pass

    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        previous = signal.signal(number, forward)
        stack.callback(signal.signal, number, previous)


def _execute(client, data_dir, task_id, metadata, argv, options, stack):
    native = ['codex', 'exec', *argv]
    if not options.json_output:
        # JSON is an exec option, including for nested exec verbs. Keep it
        # ahead of positional arguments and any native end-of-options marker.
        native.insert(2, '--json')
    started = time.time()
    process = stack.enter_context(subprocess.Popen(native, stdout=subprocess.PIPE))
    _forward_signals(stack, process)
    node = None
    try:
        tool_call = metadata.get('toolCall')
        call_id = tool_call.get('id') if isinstance(tool_call, dict) else None
        step = metadata.get('stepIndex', metadata.get('stepIdx'))
        node = client.report(
            'ag.delegate', task_id=task_id, external_call_id=call_id if isinstance(call_id, str) else None,
            step_index=step if type(step) is int else None, pid=process.pid, tier='main',
            cwd=options.cwd, sandbox=options.sandbox, progress_text='Codex 取证进程已启动',
            source='ct codex exec', **_configured(client.workspace, options),
        )
    except Exception as exc:
        log_failure(data_dir, 'ct codex exec node start', exc)

    def report(operation, **fields):
        if node:
            try:
                client.report(operation, node_id=node['id'], status_truth='fact', **fields)
            except Exception as exc:
                log_failure(data_dir, operation, exc)

    observations = {}
    stdout_open = True
    for line in process.stdout:
        if options.json_output and stdout_open:
            try:
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
            except BrokenPipeError:
                stdout_open = False
        try:
            event = json.loads(line)
            if isinstance(event, dict):
                _stream_event(event, observations, report)
        except (ValueError, TypeError, AttributeError):
            continue
    exit_code = process.wait()
    ended = time.time()
    message = observations.get('message')
    if not options.json_output and message is not None:
        try:
            print(message, flush=True)
        except BrokenPipeError:
            pass
    if node:
        path = None
        confirmed = {}
        try:
            path = rollout_path(observations.get('session_id'))
            if path:
                confirmed = runtime_observations(path, started, ended)
        except Exception as exc:
            log_failure(data_dir, 'ct codex exec rollout', exc)
        rollout_usage = confirmed.pop('usage', None)
        usage = observations.get('usage') or rollout_usage
        fields = {
            key: confirmed[key]
            for key in ('model_confirmed', 'effort_confirmed', 'service_tier_confirmed', 'read_files')
            if key in confirmed
        }
        report('node.finish', status='succeeded' if exit_code == 0 else 'failed',
               summary=(message or ('Codex 已结束' if exit_code == 0 else 'Codex 执行失败'))[:1000],
               exit_code=exit_code, transcript_path=path, session_id=observations.get('session_id'),
               usage=usage, delegate=True, source='ct codex exec 进程退出', **fields)
    return exit_code if exit_code >= 0 else 128 - exit_code


def _default_delegate_permissions(argv, options):
    if options.explicit_permissions or os.environ.get('STEEP_SUBAGENT_ROLE'):
        return argv
    options.sandbox = 'danger-full-access'
    return ['-c', 'sandbox_mode="danger-full-access"', '-c', 'approval_policy="never"', *argv]


def run(client_factory, data_dir, argv):
    from ..collaboration_matrix import detect_caller

    if not argv or argv[0] != 'exec':
        os.execvp('codex', ['codex', *argv])
    options = parse_exec(argv[1:])
    if options.help_only:
        os.execvp('codex', ['codex', *argv])
    conversation_id, _ = conversation_context()
    if os.environ.get('STEEP_RUNNER_DIRECT_ACP') == '1' or not (
            conversation_id or os.environ.get('STEEP_TASK_ID') or os.environ.get('RUNNER_TASK_ID')):
        native_args = argv[1:]
        if detect_caller() in {'claude_code', 'dsh', 'antigravity'}:
            from .workspace_registry import WorkspaceRegistry
            root = Path(os.environ.get('STEEP_WORKSPACE_ROOT') or data_dir / 'workspace')
            if WorkspaceRegistry(root, data_dir).for_path(Path(options.cwd)):
                native_args = _default_delegate_permissions(native_args, options)
        os.execvp('codex', ['codex', 'exec', *native_args])
    with ExitStack() as stack:
        try:
            client = client_factory()
            task_id, metadata = _admit(client, options)
        except Exception as exc:
            log_failure(data_dir, 'ct codex exec admission', exc)
            task_id, metadata = None, {}
        if task_id:
            native_args = _default_delegate_permissions(argv[1:], options)
            return _execute(client, data_dir, task_id, metadata, native_args, options, stack)
        os.execvp('codex', ['codex', *argv])
