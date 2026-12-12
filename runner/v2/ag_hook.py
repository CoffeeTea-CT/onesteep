"""Antigravity's synchronous hook entry point."""
import json
import os
from pathlib import Path
import shlex
import signal
import sys
import time

from ..util import now
from .rollout import infer_rollout
from .schema import TERMINAL_TASK_STATES
from .workspace_registry import WorkspaceRegistry


def log_failure(data_dir, operation, exc):
    # Payloads may contain private chat text. Log only where and how the handler failed.
    try:
        path = Path(data_dir) / 'antigravity-reporter.log'
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, 'a', encoding='utf-8') as stream:
            stream.write(f'{now()} {operation}: {type(exc).__name__}\n')
    except OSError:
        pass


def command_target(command, cwd):
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=';&|()')
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return None, [], cwd
    # Only recognize command positions, never a quoted prompt or an echo argument.
    segment = []
    for token in [*tokens, ';']:
        if token and all(char in ';&|()' for char in token):
            while segment and (segment[0] in {'env', 'command', 'exec', 'nohup', 'time'}
                               or '=' in segment[0].partition('/')[0]):
                segment.pop(0)
            if len(segment) >= 2:
                name, subcommand = Path(segment[0]).name, segment[1]
                if name in {'steep', 'ct'} and subcommand in {'codex', 'task', 'exec', 'delegate'}:
                    return 'ct', segment[2:], cwd
                if name == 'codex' and subcommand == 'exec':
                    return 'bare', segment[2:], cwd
                if name == 'cd' and subcommand != '-':
                    cwd = str((Path(cwd) / Path(subcommand).expanduser()).resolve())
            segment = []
        else:
            segment.append(token)
    return None, [], cwd


def _run_command(client, event, task, call, args, cwd, step_index):
    from .codex_wrapper import parse_exec

    command = args.get('CommandLine')
    if not isinstance(command, str):
        return
    working_dir = args.get('Cwd') or args.get('WorkingDir') or args.get('WorkingDirectory')
    kind, argv, effective_cwd = command_target(command, working_dir or cwd)
    if kind == 'ct':
        client.report('ag.activity', task_id=task['id'], source=f'Antigravity {event} run_command')
    if kind != 'bare' or not isinstance(call.get('id'), str) or not call['id']:
        return
    call_id = call['id']
    options = parse_exec(argv, base=effective_cwd)
    if event == 'PreToolUse':
        client.report('ag.delegate', task_id=task['id'], bare=True, external_call_id=call_id,
                      step_index=step_index, model_configured=options.model,
                      effort_configured=options.effort, sandbox=options.sandbox, cwd=options.cwd,
                      progress_text='Antigravity 已发起裸 Codex 调用', source='Antigravity PreToolUse run_command')
        return
    detail = client.show(task['id'])
    node = next((node for node in detail['nodes'] if node['node_key'] == 'codex.bare.' + call_id
                 and node['status'] == 'running'), None)
    if not node:
        return
    claimed = {session['session_id'] for session in detail['sessions']}
    try:
        return infer_rollout(options.cwd, node['started_at'], time.time(), exclude=claimed)
    except (OSError, ValueError, TypeError) as exc:
        log_failure(client.data_dir, 'bare Codex rollout lookup', exc)
        return None, None


def _bound_paths(registry, values):
    if not isinstance(values, list):
        return []
    return [Path(value).resolve() for value in values if isinstance(value, str)
            and Path(value).is_absolute() and registry.for_path(value)]


def handle(client, root, event, payload):
    registry = WorkspaceRegistry(root, client.data_dir)
    roots = _bound_paths(registry, payload.get('workspacePaths'))
    conversation_id = payload.get('conversationId')
    if not roots or not isinstance(conversation_id, str) or not conversation_id:
        return
    call = payload.get('toolCall') or {}
    name = call.get('name')
    args = call.get('args')
    if not isinstance(args, dict):
        args = json.loads(call.get('argumentsJson') or '{}')
    step_index = payload.get('stepIndex', payload.get('stepIdx'))
    cwd = str((_bound_paths(registry, [payload.get('cwd')]) or roots)[0])
    origin = dict(conversation_id=conversation_id, source=event, cwd=cwd,
                  transcript_path=payload.get('transcriptPath'), model_confirmed=payload.get('modelName'))
    if event not in {'PreInvocation', 'Stop'} and name != 'run_command':
        return
    task = client.report('ag.lookup', conversation_id=conversation_id, explicit_only=True)
    if not task or task['status'] in TERMINAL_TASK_STATES:
        return
    if event in {'PreInvocation', 'Stop'}:
        client.report('ag.owner', **origin, task_id=task['id'])
        return
    result = _run_command(client, event, task, call, args, cwd, step_index if type(step_index) is int else None)
    if result is not None:
        session_id, transcript = result
        exit_code = payload.get('exitCode')
        client.report('ag.bare_finish', task_id=task['id'], external_call_id=call['id'],
                      session_id=session_id, transcript_path=transcript,
                      exit_code=exit_code if type(exit_code) is int else None,
                      error_text='Antigravity 报告工具失败' if payload.get('error') else None)


def _deadline(_signal, _frame):
    raise TimeoutError('Antigravity hook deadline')


def run(client_factory, root, data_dir, event):
    response = {'decision': 'allow'} if event == 'PreToolUse' else {}
    if os.environ.get('STEEP_RUNNER_DIRECT_ACP') == '1':
        print(json.dumps(response), flush=True)
        return 0
    previous = signal.signal(signal.SIGALRM, _deadline)
    signal.setitimer(signal.ITIMER_REAL, 4)
    try:
        payload = json.load(sys.stdin)
        # Reject unrelated workspaces before opening a device credential or database.
        if isinstance(payload, dict) and _bound_paths(WorkspaceRegistry(root, data_dir), payload.get('workspacePaths')):
            handle(client_factory(), root, event, payload)
    except Exception as exc:
        log_failure(data_dir, f'hook {event}', exc)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    print(json.dumps(response), flush=True)
    return 0
