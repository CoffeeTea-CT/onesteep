"""受管节点的本机 CLI 适配器。"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import os
import re
from pathlib import Path
import shutil
import signal
import subprocess
from tempfile import TemporaryFile
from threading import Lock
from time import time
from typing import Protocol
from uuid import uuid4

from ..collaboration_matrix import AG_ENV, CLAUDE_ENV, CODEX_ENV, DSH_ENV
from ..util import RunnerError
from .rollout import rollout_path, runtime_observations
from .schema import session_uuid


@dataclass(frozen=True)
class AgentTurn:
    prompt: str
    cwd: Path
    task_id: str
    node_id: str
    actor: str
    tier: str
    sandbox: str
    model_policy: dict
    data_dir: Path
    tool_account: str
    session_id: str | None = None
    resume: bool = False
    independent: bool = False
    image_paths: tuple[str, ...] = ()
    workspace_root: Path | None = None
    model: str | None = None
    effort: str | None = None
    fast_mode: bool = True
    subagent_role: str | None = None
    add_dirs: tuple[str, ...] = ()
    native_workspace: bool = False
    collaboration: dict | None = None
    registry_root: Path | None = None
    verify_sandbox: bool = False
    delegation_mode: str | None = None
    allow_native_steer: bool = False
    execution_attempt: int | None = None

    @property
    def native_owner(self):
        return not self.independent and not self.subagent_role and self.tier != 'execution'


@dataclass
class TurnResult:
    text: str = ''
    session_id: str | None = None
    transcript_path: str | None = None
    model_confirmed: str | None = None
    effort_confirmed: str | None = None
    service_tier_confirmed: str | None = None
    read_files: list[str] = field(default_factory=list)
    usage: dict | None = None
    exit_code: int = 0
    error: str | None = None
    isolation: str | None = None


class AgentTurnRunner(Protocol):
    def run(self, turn: AgentTurn, observe) -> TurnResult: ...


def _file_path(value, cwd):
    path = Path(value).expanduser()
    return str((cwd / path).resolve())


def _protected_paths(turn):
    home = Path.home().resolve()
    reads = [turn.data_dir / name for name in ('plans', 'runner.db', 'runner.db-shm', 'runner.db-wal',
                                               'backups', 'device.json', 'direct-mention-grants')]
    from ..legacy_install import legacy_support_dir
    reads.extend((legacy_support_dir(home) / 'memory', turn.data_dir.parent / 'memory',
                  home / '.codex/sessions', home / '.codex/archived_sessions',
                  home / '.codex/state_5.sqlite', home / '.codex/state_5.sqlite-wal',
                  home / '.codex/state_5.sqlite-shm', home / '.codex/history.jsonl',
                  (turn.workspace_root or turn.cwd) / '.agent/private'))
    if turn.actor in {'codex', 'dsh'}:
        reads.append(home / '.claude/projects')
    dsh_home = Path(os.environ.get('DSH_HOME') or home / '.dsh').expanduser()
    reads.extend((dsh_home / 'sessions', dsh_home / 'storages/session_projcache'))
    if turn.delegation_mode == 'brief' and turn.workspace_root:
        reads.append(turn.workspace_root)
    return [path.resolve() for path in reads]


def _isolated(command, turn):
    if turn.actor != 'claude_code' or not (turn.independent or
                                          (turn.sandbox == 'read_only' and turn.subagent_role == 'execution')):
        return command
    locations = {str(path.resolve()) for path in (turn.workspace_root or turn.cwd, turn.cwd)}
    workspace = ' '.join(f'(subpath {json.dumps(path, ensure_ascii=False)})' for path in sorted(locations))
    if not Path('/usr/bin/sandbox-exec').is_file():
        raise RunnerError('Claude Code 只读运行需要本机文件隔离，无法启动 sandbox-exec')
    if not turn.independent:
        return ['/usr/bin/sandbox-exec', '-p',
                f'(version 1)(allow default)(deny file-write* {workspace})', *command]
    protected = ' '.join(f'(subpath {json.dumps(str(path), ensure_ascii=False)})'
                         for path in _protected_paths(turn))
    projects = json.dumps(str(Path.home().resolve() / '.claude/projects'), ensure_ascii=False)
    folder = re.sub(r'[^A-Za-z0-9-]', '-', str(turn.cwd.resolve()))
    current = json.dumps(str(Path.home().resolve() / '.claude/projects' / folder / f'{turn.session_id}.jsonl'),
                         ensure_ascii=False)
    sessions = f'(require-all (subpath {projects}) (require-not (literal {current})))'
    profile = (f'(version 1)(allow default)(deny file-read* {protected})'
               f'(deny file-read-data {sessions})'
               f'(deny file-write* {protected} {workspace})')
    return ['/usr/bin/sandbox-exec', '-p', profile, *command]


class LocalRunner:
    def __init__(self, binary=None):
        self.binary = binary
        self._lock = Lock()
        self._processes = {}
        self._cancelled = set()
        self._stopped = False

    @contextmanager
    def _process(self, command, turn, observe, *, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                 extra_env=None):
        parent_keys = {*AG_ENV, *CLAUDE_ENV, *CODEX_ENV, *DSH_ENV, 'STEEP_SUBAGENT_ROLE',
                       'STEEP_INDEPENDENT_PHASE', 'STEEP_TASK_ID', 'STEEP_NODE_ID',
                       'STEEP_TASK_OWNER', 'STEEP_TOOL_ACCOUNT', 'RUNNER_TASK_ID',
                       'STEEP_COLLABORATION_SNAPSHOT', 'STEEP_EXECUTION_ATTEMPT'}
        env = {key: value for key, value in os.environ.items() if key not in parent_keys}
        subagent = turn.subagent_role or ('execution' if turn.tier == 'execution' else None)
        if subagent:
            env['STEEP_SUBAGENT_ROLE'] = subagent
        env['STEEP_RUNNER_DATA_DIR'] = str(turn.data_dir)
        if turn.tool_account and turn.tool_account != 'local':
            # Older task snapshots explicitly selected a business-tool identity.
            env.update(STEEP_TOOL_ACCOUNT=turn.tool_account, LARK_CLI_ACCOUNT=turn.tool_account)
        if turn.independent:
            env['STEEP_INDEPENDENT_PHASE'] = 'peer_plan' if subagent == 'peer' else turn.task_id
        elif turn.task_id:
            env.update(STEEP_TASK_ID=turn.task_id, STEEP_NODE_ID=turn.node_id,
                       STEEP_TASK_OWNER=turn.actor)
            if turn.execution_attempt is not None:
                env['STEEP_EXECUTION_ATTEMPT'] = str(turn.execution_attempt)
        else:
            env['STEEP_TASK_OWNER'] = turn.actor
        if turn.native_owner:
            from .workspace_collaboration import SNAPSHOT_ENV, agent_environment, collaboration_snapshot
            root = turn.registry_root or os.environ.get('STEEP_WORKSPACE_ROOT') or turn.workspace_root or turn.cwd
            scope = turn.cwd if turn.collaboration is not None else turn.workspace_root or turn.cwd
            env.update(agent_environment(turn.data_dir, root, workspace_path=scope))
            if turn.task_id and turn.collaboration is not None:
                env[SNAPSHOT_ENV] = collaboration_snapshot(turn.collaboration)
        env.update(extra_env or {})
        with self._lock:
            if self._stopped or turn.node_id in self._cancelled:
                self._cancelled.discard(turn.node_id)
                raise InterruptedError('本轮已停止')
            process = subprocess.Popen(_isolated(command, turn), cwd=turn.cwd, env=env,
                                       stdin=stdin, stdout=subprocess.PIPE, stderr=stderr,
                                       start_new_session=True, encoding='utf-8', errors='replace')
            self._processes[turn.node_id] = process
        try:
            observe(pid=process.pid)
            yield process
        finally:
            with self._lock:
                if self._processes.get(turn.node_id) is process:
                    del self._processes[turn.node_id]
                    self._cancelled.discard(turn.node_id)
            if process.poll() is None:
                self._terminate(process)
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
            for stream in (process.stdin, process.stdout):
                if stream is not None and not stream.closed:
                    stream.close()

    def _events(self, command, turn, observe, consume, observe_stderr=None, *, stdin=subprocess.DEVNULL,
                extra_env=None):
        with TemporaryFile() as errors:
            with self._process(command, turn, observe, stdin=stdin, extra_env=extra_env,
                               stderr=errors if observe_stderr else subprocess.DEVNULL) as process:
                with process.stdout as stream:
                    for line in stream:
                        try:
                            event = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(event, dict):
                            consume(event)
                code = process.wait()
                if observe_stderr:
                    errors.seek(0)
                    for line in errors:
                        observe_stderr(line)
                return code

    @staticmethod
    def _terminate(process):
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    def stop_node(self, node_id):
        with self._lock:
            if process := self._processes.get(node_id):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                self._cancelled.add(node_id)

    def release_node(self, node_id):
        with self._lock:
            self._cancelled.discard(node_id)

    def stop(self):
        with self._lock:
            self._stopped = True
            for process in self._processes.values():
                self._terminate(process)


class ClaudeCodeRunner(LocalRunner):
    @staticmethod
    def new_session():
        return str(uuid4())

    def command(self, turn):
        binary = self.binary or shutil.which('claude') or str(Path.home() / '.local/bin/claude')
        command = [binary, '-p', turn.prompt, '--output-format', 'stream-json', '--verbose',
                   '--resume' if turn.resume else '--session-id', turn.session_id]
        trusted = False
        if turn.native_owner:
            from .workspace_collaboration import general_agent_instructions, native_project_trusted
            trusted = native_project_trusted(turn.actor, turn.cwd, workspace=turn.workspace_root)
            command += ['--append-system-prompt', general_agent_instructions()]
        if not trusted or turn.sandbox == 'read_only':
            command += ['--strict-mcp-config', '--setting-sources', 'user']
        if turn.model and turn.model != 'follow_client':
            command += ['--model', turn.model]
        if turn.effort:
            command += ['--effort', turn.effort]
        settings = {'disableAllHooks': True}
        if turn.native_owner:
            # 原生信任和工具许可继续生效。后台没有可答审批的人。
            mode = 'plan' if turn.sandbox == 'read_only' else 'dontAsk'
            if not trusted or turn.sandbox == 'read_only':
                command += ['--settings', json.dumps(settings)]
            return [*command, '--permission-mode', mode]
        try:
            local_settings = json.loads((Path.home() / '.claude/settings.json').read_text(encoding='utf-8'))
        except FileNotFoundError:
            local_settings = {}
        settings['enabledPlugins'] = {name: False for name in local_settings.get('enabledPlugins', {})}
        if turn.delegation_mode == 'brief':
            settings.update(autoMemoryEnabled=False, disableClaudeAiConnectors=True, disableArtifact=True)
            command += ['--permission-mode', 'plan', '--tools', '', '--no-session-persistence']
        elif turn.sandbox == 'read_only':
            if turn.independent or turn.subagent_role != 'execution':
                command += ['--permission-mode', 'plan', '--tools', 'Read,Glob,Grep']
            else:
                command += ['--permission-mode', 'dontAsk', '--tools', 'Read,Glob,Grep,Bash']
                settings['permissions'] = {'allow': [
                    'Bash(git status:*)', 'Bash(git diff:*)', 'Bash(git log:*)', 'Bash(git show:*)',
                    'Bash(git grep:*)', 'Bash(goanalyze:*)', 'Bash(jq:*)', 'Bash(rg:*)',
                    'Bash(ls:*)', 'Bash(python3:*)',
                ]}
        else:
            # 无人值守时从工具层仅开放本地读写与显式登记的终端入口。
            command += ['--permission-mode', 'dontAsk', '--tools', 'Read,Glob,Grep,Edit,Write,Bash']
            for directory in turn.add_dirs:
                command += ['--add-dir', directory]
            settings['permissions'] = {'allow': [
                'Read', 'Glob', 'Grep', 'Edit', 'Write', 'Bash(ct:*)', 'Bash(jq:*)',
                'Bash(~/.claude/aiops-curl.sh:*)', f'Bash({Path.home() / ".claude/aiops-curl.sh"}:*)',
                'Bash(goanalyze:*)', 'Bash(python3:*)',
                'Bash(git status:*)', 'Bash(git diff:*)', 'Bash(git log:*)', 'Bash(git show:*)',
                'Bash(git grep:*)', 'Bash(git rev-parse:*)', 'Bash(git ls-files:*)',
                'Bash(rg *)', 'Bash(ls *)', 'Bash(cat *)',
            ]}
        return [*command, '--settings', json.dumps(settings)]

    def run(self, turn, observe):
        result = TurnResult(session_id=turn.session_id)
        texts = []
        files = {}
        unrecognized = False

        def consume(event):
            nonlocal unrecognized
            kind = event.get('type')
            message = event.get('message')
            if not isinstance(message, dict):
                message = {}
            if event.get('session_id') and event['session_id'] != result.session_id:
                raise RunnerError('Claude Code 返回了不匹配的会话 ID')
            model = event.get('model') if kind == 'system' and event.get('subtype') == 'init' else message.get('model')
            if model and model not in {'unrecognized_model', '<synthetic>'}:
                result.model_confirmed = model
                observe(model_confirmed=model)
            if 'unrecognized_model' in json.dumps(event, ensure_ascii=False):
                unrecognized = True
            effort = event.get('reasoning_effort') or message.get('reasoning_effort')
            if isinstance(effort, str) and effort:
                result.effort_confirmed = effort
            content = message.get('content')
            if kind == 'assistant' and isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    if part.get('type') == 'text':
                        texts.append(part.get('text', ''))
                    if part.get('type') == 'tool_use' and turn.delegation_mode == 'brief':
                        raise RunnerError('材料限定的 Bot 发起了工具调用，本轮未取得有效回执')
                    if part.get('type') == 'tool_use' and part.get('name') == 'Read':
                        inputs = part.get('input')
                        path = inputs.get('file_path') if isinstance(inputs, dict) else None
                        if path:
                            files[_file_path(path, turn.cwd)] = None
                            observe(text=f'已读取 {len(files)} 个文件', read_files=list(files))
            if kind == 'result':
                output = event.get('result')
                result.text = output if isinstance(output, str) else ''
                result.usage = event.get('usage')
                if event.get('is_error'):
                    result.error = 'Claude Code 返回执行错误'

        def stderr(line):
            nonlocal unrecognized
            unrecognized = unrecognized or b'unrecognized_model' in line

        result.exit_code = self._events(self.command(turn), turn, observe, consume, stderr)
        if unrecognized:
            result.effort_confirmed = None
        result.text = result.text or '\n'.join(texts)
        result.read_files = list(files)
        projects = Path.home() / '.claude/projects'
        encoded = ''.join(char if char.isascii() and char.isalnum() else '-' for char in str(turn.cwd))
        path = projects / encoded / f'{turn.session_id}.jsonl'
        result.transcript_path = (str(path) if path.is_file() else
                                  next((str(item) for item in projects.glob(f'*/{turn.session_id}.jsonl')), None))
        return result


class CodexRunner(LocalRunner):
    def command(self, turn):
        from .workspace_collaboration import agent_binary, general_agent_instructions, native_project_trusted

        role = turn.model_policy.get(turn.tier, {})
        sandbox = turn.sandbox.replace('_', '-')
        command = [self.binary or agent_binary('codex') or 'codex', 'exec']
        if turn.resume:
            command.append('resume')
        command.append('--json')
        model = turn.model or role.get('model')
        if model and model != 'follow_client':
            command += ['-m', model]
        effort = turn.effort or role.get('effort')
        if effort:
            command += ['-c', 'model_reasoning_effort=' + json.dumps(effort)]
        command += ['-c', 'approval_policy="never"', '--skip-git-repo-check']
        trusted = turn.native_owner and native_project_trusted(turn.actor, turn.cwd, workspace=turn.workspace_root)
        if not trusted or turn.sandbox == 'read_only':
            command += ['--disable', 'hooks', '--disable', 'plugins', '-c', 'mcp_servers={}']
        if turn.native_owner:
            command += ['-c', 'developer_instructions=' + json.dumps(general_agent_instructions(), ensure_ascii=False)]
        elif not turn.native_workspace and model != 'follow_client':
            command += ['--ignore-user-config']
        if turn.fast_mode:
            command += ['-c', 'service_tier="priority"', '--enable', 'fast_mode']
        if turn.delegation_mode == 'brief':
            command += ['--ephemeral', '--ignore-rules', '-c', 'features.shell_tool=false',
                        '-c', 'features.unified_exec=false', '-c', 'project_doc_max_bytes=0',
                        '-c', 'web_search="disabled"', '-c', 'features.apps=false',
                        '-c', 'features.multi_agent=false', '-c', 'features.multi_agent_v2=false']
        if turn.independent:
            # macOS 无法嵌套 Seatbelt。把拒绝路径纳入 Codex 的原生只读配置。
            profile = 'permissions.steep_independent'
            denied = [f'{json.dumps(str(path), ensure_ascii=False)}="deny"' for path in _protected_paths(turn)]
            filesystem = ','.join(['":root"="read"', *denied])
            command += ['-c', 'default_permissions="steep_independent"',
                        '-c', f'{profile}.filesystem={{{filesystem}}}',
                        '-c', f'{profile}.network={{enabled=false}}']
        elif turn.resume:
            command += ['-c', f'sandbox_mode="{sandbox}"']
        else:
            command += ['-s', sandbox]
        if not turn.resume:
            command += ['-C', str(turn.cwd)]
        if turn.tier == 'execution' and role.get('instructions'):
            command += ['-c', 'developer_instructions=' + json.dumps(role['instructions'], ensure_ascii=False)]
        if turn.sandbox == 'workspace_write' and not turn.native_workspace:
            # ct 使用本机 HTTP。是否领取业务动作由引擎校验。
            command += ['-c', 'sandbox_workspace_write.network_access=true']
        if turn.sandbox == 'workspace_write' and not turn.independent and turn.add_dirs:
            command += ['-c', 'sandbox_workspace_write.writable_roots=' + json.dumps(turn.add_dirs, ensure_ascii=False)]
        for path in turn.image_paths:
            command += ['-i', path]
        command += ['--']
        if turn.resume:
            command.append(turn.session_id)
        return [*command, turn.prompt]

    def run(self, turn, observe):
        result = TurnResult(session_id=turn.session_id)
        started = time() - 1

        def consume(event):
            kind = event.get('type')
            if kind == 'thread.started' and session_uuid(event.get('thread_id')):
                session_id = event['thread_id']
                if result.session_id and session_id != result.session_id:
                    raise RunnerError('Codex 返回了不匹配的会话 ID')
                result.session_id = session_id
                observe(session_id=session_id)
            elif kind in {'item.started', 'item.completed'}:
                item = event.get('item') or {}
                item_type = item.get('type')
                if item_type == 'agent_message' and kind == 'item.completed':
                    result.text = item.get('text') or ''
                    observe(text='已生成回复', partial_output=result.text)
                elif item_type in {'command_execution', 'mcp_tool_call', 'file_change', 'web_search'}:
                    if turn.delegation_mode == 'brief':
                        raise RunnerError('材料限定的 Bot 发起了工具调用，本轮未取得有效回执')
                    labels = {'command_execution': '正在读取或核查资料', 'mcp_tool_call': '正在查询工具',
                              'file_change': '正在写入产物', 'web_search': '正在查找资料'}
                    if kind == 'item.started':
                        observe(text=labels[item_type])
                    elif turn.native_workspace and turn.subagent_role and item_type == 'command_execution':
                        output = str(item.get('aggregated_output') or '').lower()
                        if 'sandbox_apply' in output and 'operation not permitted' in output:
                            result.error = '当前会话的 macOS 沙箱阻止了 Bot 初始化其工具沙箱'
            elif kind == 'turn.completed':
                result.usage = event.get('usage')
            elif kind in {'turn.failed', 'error'}:
                if kind == 'turn.failed':
                    result.error = result.error or 'Codex 返回执行错误'
            elif kind == 'thread_settings_applied':
                settings = event.get('settings') or event.get('thread_settings') or event
                for attribute, value in (
                    ('model_confirmed', settings.get('model')),
                    ('effort_confirmed', settings.get('reasoning_effort') or settings.get('effort')),
                    ('service_tier_confirmed', settings.get('service_tier')),
                ):
                    if isinstance(value, str) and value:
                        setattr(result, attribute, value)

        result.exit_code = self._events(self.command(turn), turn, observe, consume)
        result.transcript_path = rollout_path(result.session_id)
        if result.transcript_path:
            observations = runtime_observations(result.transcript_path, started, time() + 1)
            for key, value in observations.items():
                if value and (key != 'usage' or not result.usage):
                    setattr(result, key, value)
        return result
