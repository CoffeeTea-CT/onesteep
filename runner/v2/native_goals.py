"""直接对话的原生目标协议。目标和执行权限均保留在本机 Agent。"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import signal
import subprocess
from tempfile import TemporaryDirectory
from threading import Timer
from types import SimpleNamespace
from uuid import uuid4

from ..codex_appserver import CodexAppServer, CodexAppServerError, CodexAppServerRPCError
from ..util import RunnerError
from .dsh_runtime import _OFFICIAL_MODEL, _OFFICIAL_PROVIDER, _config as dsh_config, _selected as dsh_model, dsh_executable
from .dsh_sessions import _records as dsh_records, dsh_home, dsh_session_path
from .schema import session_uuid


GOAL_ACTIONS = {'create', 'edit', 'pause', 'resume', 'clear'}
MAX_CODEX_OBJECTIVE = 4000
_PROBE_THREAD = '00000000-0000-4000-8000-000000000000'
_GOAL_COMMAND = re.compile(r'^ {0,3}/(?:goal|目标|persistent|持续)(?:\s|$)', re.IGNORECASE)


def is_goal_command(text):
    return isinstance(text, str) and _GOAL_COMMAND.match(text) is not None


def goal_action(body):
    if set(body) - {'agent', 'workspace', 'thread_id', 'origin', 'action', 'objective', 'permission_mode'}:
        raise RunnerError('原生目标只接受目标正文与会话参数')
    action = body.get('action')
    if not isinstance(action, str) or action not in GOAL_ACTIONS:
        raise RunnerError('未知目标操作')
    objective = body.get('objective')
    if action in ('create', 'edit'):
        limit = MAX_CODEX_OBJECTIVE if body.get('agent') == 'codex' else 25000
        if (not isinstance(objective, str) or not (objective := objective.strip()) or '\x00' in objective
                or len(objective) > limit):
            raise RunnerError(f'目标正文须为 1–{limit} 字')
    elif objective is not None:
        raise RunnerError('此目标操作不接受正文')
    permission = body.get('permission_mode', 'default')
    if permission not in ('default', 'read_only', 'workspace_write', 'full_access'):
        raise RunnerError('目标的会话权限选择无效')
    return action, objective, permission


class CodexGoals:
    def __init__(self, executable, cwd, home):
        self.executable = executable
        self.cwd = Path(cwd)
        self.home = home

    def _server(self):
        return CodexAppServer.desktop(self.executable, self.cwd, self.home)

    @staticmethod
    def _request(server, method, **params):
        return server.request(method, params, timeout=8)

    def _read(self, server, thread_id):
        """用原生只读方法探测当前配置与版本，未打开的会话也可以查询。"""
        try:
            result = self._request(server, 'thread/goal/get', threadId=thread_id or _PROBE_THREAD)
        except CodexAppServerRPCError as exc:
            problem = exc.error if isinstance(exc.error, dict) else {}
            message = str(problem.get('message', '')).lower()
            if problem.get('code') == -32601 or 'goals feature is disabled' in message:
                return {'supported': False, 'goal': None}
            if not thread_id and 'thread not found' in message:
                return {'supported': True, 'goal': None}
            raise
        if not isinstance(result, dict) or 'goal' not in result:
            raise RunnerError('Codex 未返回原生目标状态')
        return dict(supported=True, goal=self._receipt(result, thread_id))

    @staticmethod
    def _receipt(result, thread_id):
        goal = result.get('goal') if isinstance(result, dict) else None
        if goal is not None and (not isinstance(goal, dict) or goal.get('threadId') != thread_id
                                 or not isinstance(goal.get('objective'), str) or not isinstance(goal.get('status'), str)):
            raise RunnerError('Codex 返回了无效的原生目标回执')
        return goal

    def read(self, thread_id):
        try:
            with self._server() as server:
                return self._read(server, thread_id)
        except FileNotFoundError:
            return {'supported': False, 'goal': None}
        except (CodexAppServerError, OSError) as exc:
            raise RunnerError('读取 Codex 原生目标失败，请核对本机客户端与会话状态') from exc

    def _start(self, server, objective, permission):
        # 只物化一个空会话。保存目标时已关闭此会话所属的 app-server，不会唤起模型。
        sandbox = 'read-only' if permission == 'read_only' else 'workspace-write'
        started = self._request(server, 'thread/start', cwd=str(self.cwd), sandbox=sandbox,
                                approvalPolicy='never')
        thread = started.get('thread') if isinstance(started, dict) else None
        if (not isinstance(thread, dict) or not session_uuid(thread.get('id'))
                or thread.get('cwd') != str(self.cwd) or thread.get('ephemeral') is not False):
            raise RunnerError('Codex 未返回与当前目录匹配的持久会话')
        self._request(server, 'thread/name/set', threadId=thread['id'], name=objective.splitlines()[0][:80])
        return thread['id']

    def _change(self, server, thread_id, action, objective):
        state = self._read(server, thread_id)
        if not state['supported']:
            raise RunnerError('当前 Codex 未启用原生目标')
        current = state['goal']
        if action == 'clear':
            result = self._request(server, 'thread/goal/clear', threadId=thread_id, origin='user')
            if not isinstance(result, dict) or type(result.get('cleared')) is not bool:
                raise RunnerError('Codex 未返回清除目标的回执')
            return dict(supported=True, goal=None, cleared=result['cleared'])
        if action == 'create' and current and current['status'] != 'complete':
            raise RunnerError('已有未完成的目标，请编辑或清除后再设定')
        if action != 'create' and current is None:
            raise RunnerError('当前会话还没有目标')
        params = dict(threadId=thread_id, origin='user')
        if action in ('create', 'edit'):
            params['objective'] = objective
        if action in ('create', 'pause', 'resume'):
            params['status'] = 'paused' if action == 'pause' else 'active'
        result = self._request(server, 'thread/goal/set', **params)
        goal = self._receipt(result, thread_id)
        if goal is None:
            raise RunnerError('Codex 未返回保存目标的回执')
        return dict(supported=True, goal=goal)

    def change(self, thread_id, action, objective, permission='default'):
        created = None
        try:
            if thread_id is None:
                if action != 'create':
                    raise RunnerError('请先设定本次对话的目标')
                with self._server() as server:
                    if not self._read(server, None)['supported']:
                        raise RunnerError('当前 Codex 未启用原生目标')
                    created = thread_id = self._start(server, objective, permission)
            with self._server() as server:
                result = self._change(server, thread_id, action, objective)
        except (CodexAppServerError, OSError) as exc:
            error = '保存 Codex 原生目标失败，请核对本机客户端与会话状态'
            if created:
                return dict(supported=True, created=created, error=error)
            raise RunnerError(error) from exc
        except RunnerError as exc:
            if created:
                return dict(supported=True, created=created, error=str(exc))
            raise
        return dict(result, created=created)


_DSH_REQUIRED = {
    'commands': '@deepseek-ai/dsh-commands',
    'command-goal': '@deepseek-ai/dsh-command-goal',
    'goal': '@deepseek-ai/dsh-goal',
    'sdk-jsonrpc-server': '@deepseek-ai/dsh-sdk-jsonrpc-server',
}
_DSH_COMMAND_ONLY = ('goal-round-driver', 'schedule', 'session-title-llm')


def _dsh_sdk_commands(version):
    # 读取已安装运行时版本。0.2.2-rc.5 的 SDK 首次在此接入验证了原生命令分发。
    match = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)(?:-rc\.(\d+))?', version.strip())
    if not match:
        return False
    release = tuple(map(int, match.groups()[:3]))
    return release > (0, 2, 2) or (release == (0, 2, 2) and (match[4] is None or int(match[4]) >= 5))


def _dsh_profile_supports_goals(profile, command_only):
    import yaml

    # 配置中会出现原生运行时表达式。只检查结构，不执行表达式。
    try:
        root = yaml.compose(profile, Loader=yaml.BaseLoader)
    except yaml.YAMLError:
        return False
    if not isinstance(root, yaml.SequenceNode):
        return False
    rows = {}
    for node in root.value:
        if isinstance(node, yaml.MappingNode):
            row = {key.value: value.value for key, value in node.value
                   if isinstance(key, yaml.ScalarNode) and isinstance(value, yaml.ScalarNode)}
            if 'id' in row:
                rows[row['id']] = row
    if command_only and any(rows.get(key, {}).get('disabled') != 'true' for key in _DSH_COMMAND_ONLY):
        return False
    return all(rows.get(key, {}).get('name') == package and rows[key].get('disabled') in (None, 'false')
               for key, package in _DSH_REQUIRED.items())


def _dsh_goal_record(thread_id, home):
    transcript = dsh_session_path(thread_id, home)
    if not transcript:
        raise RunnerError('DeepSeek Harness 未返回持久会话')
    goal = None
    try:
        for event in dsh_records(Path(transcript)):
            data = event.get('data')
            if not isinstance(data, dict):
                continue
            if event.get('type') == 'goal/change' and data.get('kind') == 'goal/change' and data.get('version') == 1:
                if data.get('operation') == 'clear':
                    goal = None
                elif (isinstance(data.get('goal'), dict) and isinstance(data['goal'].get('id'), str)
                      and isinstance(data['goal'].get('objective'), str)
                      and isinstance(data['goal'].get('phase'), str)):
                    goal = dict(data['goal'], threadId=thread_id, status=data['goal']['phase'],
                                roundsStarted=data.get('roundsStarted'), createdAt=data.get('createdAt'),
                                updatedAt=data.get('updatedAt'))
            elif goal and event.get('type') == 'user/message':
                source = data.get('source')
                if not isinstance(source, dict) and isinstance(data.get('message'), dict):
                    source = data['message'].get('source')
                if (isinstance(source, dict) and source.get('kind') == 'goal' and source.get('goalId') == goal['id']
                        and type(source.get('round')) is int):
                    goal['roundsStarted'] = source['round']
    except (ImportError, OSError) as exc:
        raise RunnerError('无法读回 DeepSeek Harness 原生目标') from exc
    return goal


class DshGoals:
    def __init__(self, cwd, home, history=None):
        self.cwd, self.home, self.history = cwd, home, history
        self.executable = dsh_executable(home)
        self.env = dict(os.environ, HOME=str(home), DSH_HOME=str(dsh_home(home)), DSH_TELEMETRY_DISABLED='1')

    def _supports(self, command, *, command_only=False):
        if not self.executable:
            return False
        try:
            version = self._inspect([self.executable, '--version'])
            return _dsh_sdk_commands(version) and _dsh_profile_supports_goals(
                self._inspect([*command, '--dump-config']), command_only)
        except (OSError, subprocess.SubprocessError, ValueError):
            return False

    def _inspect(self, command):
        return subprocess.run(command, cwd=self.cwd, env=self.env, capture_output=True, text=True, encoding='utf-8',
                              timeout=5, check=True).stdout

    def read(self, thread_id):
        supported = self._supports([self.executable, '--profile', 'sdk'])
        result = dict(supported=supported, goal=_dsh_goal_record(thread_id, self.home) if supported and thread_id else None)
        if (self.history or {}).get('sandbox_mode') == 'danger-full-access':
            result['can_change'] = False
        return result

    @contextmanager
    def _sdk(self, command):
        with subprocess.Popen(command, cwd=self.cwd, env=self.env, encoding='utf-8', errors='replace', bufsize=1,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              start_new_session=True) as process:
            def terminate():
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

            sequence = 0

            def request(method, params):
                nonlocal sequence
                sequence += 1
                process.stdin.write(json.dumps(dict(jsonrpc='2.0', id=sequence, method=method, params=params),
                                               ensure_ascii=False) + '\n')
                process.stdin.flush()
                for line in process.stdout:
                    response = json.loads(line)
                    if response.get('id') == sequence and 'method' not in response:
                        if 'error' in response or not isinstance(response.get('result'), dict):
                            break
                        return response['result']
                raise RunnerError(f'DeepSeek Harness 无法完成原生目标操作（{method}）')

            timer = Timer(18, terminate)
            timer.daemon = True
            timer.start()
            try:
                yield request
                request('shutdown', {})
                process.wait(timeout=4)
            finally:
                timer.cancel()
                terminate()

    def change(self, thread_id, action, objective, permission='default'):
        if not self.executable:
            raise RunnerError('找不到 DeepSeek Harness CLI')
        if not thread_id and action != 'create':
            raise RunnerError('请先设定本次对话的目标')
        if ((self.history or {}).get('sandbox_mode') == 'danger-full-access'
                or (not thread_id and permission == 'full_access')):
            raise RunnerError('请在 DeepSeek Harness 原生界面管理完全权限会话的目标')
        if action == 'create' and (objective.lower() in ('clear', 'pause', 'resume', 'edit')
                                   or re.match(r'^edit\s', objective, re.IGNORECASE)):
            # 创建只能使用 DSH 原生命令语法，拒绝会被解析为其他动作的正文。
            raise RunnerError('此正文会被 DeepSeek Harness 识别为目标操作，请补全目标描述')
        created = None if thread_id else 'session-' + str(uuid4())
        identity = thread_id or created
        line = '/goal ' + (objective if action == 'create' else 'edit ' + objective if action == 'edit' else action)
        try:
            with TemporaryDirectory(prefix='steep-dsh-goal-') as directory:
                patch = Path(directory) / 'goal-command.json'
                # 命令由原生 SDK 识别。临时进程只管理状态，禁用同会话自动执行及独立定时触发。
                patches = [dict(id=name, disabled=True) for name in _DSH_COMMAND_ONLY]
                if not thread_id:
                    mode = 'read-only' if permission == 'read_only' else 'workspace-write'
                    patches += [dict(id='sandbox-policy', config=dict(mode=mode, additionalWritableRoots=[])),
                                dict(id='approval', config=dict(policy='never')),
                                dict(id='permission', config=dict(defaultPreset=mode, presets={
                                    mode: dict(sandbox=mode, approval='never')}))]
                patch.write_text(json.dumps(patches), encoding='utf-8')
                command = [self.executable, '--profile', 'sdk', '--patch', str(patch)]
                if not self._supports(command, command_only=True):
                    raise RunnerError('当前 DeepSeek Harness SDK 未开放原生目标')
                history = self.history or {}
                model = dsh_model(SimpleNamespace(model=history.get('model'), effort=history.get('effort')),
                                  dsh_config(self.home, 'sdk')) or dict(provider=_OFFICIAL_PROVIDER, model=_OFFICIAL_MODEL)
                with self._sdk(command) as call:
                    hello = call('initialize', dict(model, cwd=str(self.cwd)))
                    if (hello.get('serverInfo') or {}).get('name') != 'deepseek-harness-sdk-runtime':
                        raise RunnerError('DeepSeek Harness SDK 握手不匹配')
                    if thread_id:
                        call('session/resume', dict(sessionId=identity))
                    receipt = call('session/query', dict(sessionId=identity, contentBlocks=[dict(type='text', text=line)]))
                    execution = receipt.get('execution')
                    result = execution.get('result') if isinstance(execution, dict) else None
                    if (receipt.get('kind') != 'command' or not isinstance(result, dict)
                            or not isinstance(execution.get('commandId'), str)):
                        raise RunnerError('DeepSeek Harness 未返回原生目标命令回执')
                    if result.get('kind') != 'success':
                        raise RunnerError('DeepSeek Harness 拒绝目标变更，请查看当前状态后重试')
            goal = _dsh_goal_record(identity, self.home)
            if (action == 'clear') != (goal is None):
                raise RunnerError('DeepSeek Harness 原生目标回执和持久状态不一致')
            return dict(supported=True, goal=goal, created=created)
        except (OSError, ValueError, RunnerError, subprocess.SubprocessError) as exc:
            error = (str(exc) if isinstance(exc, RunnerError) else
                     'DeepSeek Harness 原生目标操作失败，请核对本机 SDK 和会话状态')
            if created and dsh_session_path(created, self.home):
                return dict(supported=True, created=created, error=error)
            raise RunnerError(error) from exc
