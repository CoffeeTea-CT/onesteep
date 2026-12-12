"""调用官方 DeepSeek Harness headless 和 ACP，保留原生 Session 身份。"""
import base64
from dataclasses import replace
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Event, Lock, Thread, Timer

from ..util import RunnerError, safe_text
from .adapters import LocalRunner, TurnResult, _protected_paths
from .context_usage import acp_context
from .dsh_sessions import dsh_home, dsh_history, dsh_native_observations, dsh_session_id, dsh_session_path

_BUNDLED_CLI = 'DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh'
_MODEL_ID = re.compile(r'[\w.+:/-]+\Z', re.ASCII)
_OFFICIAL_PROVIDER = 'deepseek-official'
_OFFICIAL_MODEL = 'deepseek-flash'
_OFFICIAL_MODELS = ({'id': 'deepseek-flash', 'name': 'DeepSeek V4.1 Flash', 'inputModalities': ['text', 'image']},
                    {'id': 'deepseek-v4-pro', 'name': 'DeepSeek V4 Pro'})
_OFFICIAL_EFFORTS = ('off', 'low', 'high', 'max')
_TOKEN_FIELDS = dict(inputTokens='input_tokens', outputTokens='output_tokens', totalTokens='total_tokens',
                     cacheReadTokens='cache_read_input_tokens', cacheWriteTokens='cache_creation_input_tokens',
                     reasoningTokens='reasoning_tokens')
_MANAGED_EXTENSIONS = ('tool-plugin-manager', 'tool-bash', 'tool-web', 'tool-agent-team', 'tool-subagent',
                       'tool-subagent-fork', 'tool-subagent-control', 'tool-workflow')
_BRIEF_EXTENSIONS = ('mcp-manager', 'mcp-resources', 'tool-bash-persistent', 'tool-terminal', 'tool-skill',
                     'tool-session-query', 'tool-schedule', 'tool-office', 'tool-working-directory',
                     'tool-worktree', 'tool-str-replace-editor', 'tool-lsp', 'tool-fs', 'tool-fs-search')


def dsh_executable(home=None):
    home = Path(home or Path.home())
    candidates = (shutil.which('dsh'), home / '.local/bin/dsh', home / 'Applications' / _BUNDLED_CLI,
                  Path('/Applications') / _BUNDLED_CLI)
    return next((str(path) for path in candidates if path and Path(path).is_file() and os.access(path, os.X_OK)), None)


def _object(value):
    return value if isinstance(value, dict) else {}


def _model_id(value):
    return value if isinstance(value, str) and _MODEL_ID.fullmatch(value) and not value.startswith('/') else None


def _yaml(path):
    try:
        if path.stat().st_size > 2 * 1024 * 1024:
            return None
        text = path.read_text(encoding='utf-8')
    except (OSError, ValueError):
        return None
    try:
        import yaml
    except ModuleNotFoundError as exc:
        if exc.name != 'yaml':
            raise
        from .system_yaml import load_system_yaml

        try:
            return load_system_yaml(text, dsh=True)
        except ValueError:
            return None

    class DshYaml(yaml.SafeLoader):
        pass

    # DSH 允许在 YAML 中使用 JS 表达式。应用只读取数据，表达式仍由原生 CLI 处理。
    for prefix in ('!', 'tag:yaml.org,2002:'):
        DshYaml.add_multi_constructor(prefix, lambda loader, tag, node: None)
    # DSH 使用 YAML 1.2。off/on 在思考档位中是字符串。
    bool_tag = 'tag:yaml.org,2002:bool'
    DshYaml.yaml_implicit_resolvers = {
        key: [(tag, pattern) for tag, pattern in values if tag != bool_tag]
        for key, values in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }
    DshYaml.add_implicit_resolver(bool_tag, re.compile(r'^(?:true|false)$', re.I), list('tTfF'))
    try:
        return yaml.load(text, Loader=DshYaml)
    except (ValueError, yaml.YAMLError):
        return None


def _merge(base, incoming):
    result = dict(base)
    for key, value in incoming.items():
        result[key] = _merge(_object(result.get(key)), value) if isinstance(value, dict) else value
    return result


def _config(home, profile='desktop'):
    root = dsh_home(home)
    model_plugins = ('llm-pi-ai', 'llm-deepseek', 'llm-deepseek-account', 'agent-default-model')
    config = {}
    profiles = [root / 'profiles/desktop/cordis.patch.yml']
    if profile != 'desktop':
        profiles.append(root / 'profiles' / profile / 'cordis.patch.yml')
    profiles.append(root / 'cordis.patch.yml')
    for path in profiles:
        rows = _yaml(path)
        if not isinstance(rows, list):
            continue
        for row in rows:
            row = _object(row)
            name = row.get('id')
            if name in model_plugins:
                config[name] = _merge(config.get(name, {}), _object(row.get('config')))
    return config


def _default(config):
    entry = _object(config.get('agent-default-model'))
    return (entry.get('provider'), entry.get('model'), entry.get('reasoningEffort'))


def _catalog_model(provider, row, default, default_effort, official=False):
    row = _object(row)
    model = _model_id(row.get('id'))
    if not model:
        return None
    effort_map = row.get('reasoningEfforts')
    if isinstance(effort_map, dict):
        levels = [key for key in effort_map if _model_id(key)]
    elif isinstance(effort_map, list):
        levels = [value for value in effort_map if _model_id(value)]
    else:
        levels = list(_OFFICIAL_EFFORTS) if official else []
    modality = row.get('inputModalities') or row.get('input')
    identifier = f'{provider}/{model}'
    label = row.get('name') if isinstance(row.get('name'), str) else model
    return dict(id=identifier, label=label, efforts=levels, default_effort=default_effort if
                identifier == default and default_effort in levels else None, supports_fast_mode=False,
                supports_images=isinstance(modality, list) and 'image' in modality)


def dsh_catalog(home=None):
    binary = dsh_executable(home)
    if not binary:
        return dict(available=False, models=[], default_model=None, default_effort=None, fast_mode=False)
    config = _config(home)
    provider, model, effort = _default(config)
    provider, model = _model_id(provider) or _OFFICIAL_PROVIDER, _model_id(model) or _OFFICIAL_MODEL
    default = f'{provider}/{model}'
    models = {}
    official_rows = _object(config.get('llm-deepseek')).get('models') or _OFFICIAL_MODELS
    for row in official_rows if isinstance(official_rows, (tuple, list)) else _OFFICIAL_MODELS:
        if entry := _catalog_model(_OFFICIAL_PROVIDER, row, default, effort, official=True):
            models[entry['id']] = entry
    providers = _object(_object(config.get('llm-pi-ai')).get('providers'))
    for provider_id, setting in providers.items():
        rows = _object(setting).get('models')
        if not _model_id(provider_id) or not isinstance(rows, list):
            continue
        for row in rows:
            if entry := _catalog_model(provider_id, row, default, effort):
                models[entry['id']] = entry
    if default not in models:
        models[default] = _catalog_model(provider, dict(id=model), default, effort)
    items = [models[default], *(row for key, row in models.items() if key != default)]
    return dict(available=True, models=items, default_model=default, default_effort=items[0]['default_effort'],
                fast_mode=False)


def _selected(turn, config):
    model = turn.model
    provider, default_model, default_effort = _default(config)
    explicit = model not in (None, '', 'follow_client')
    if explicit:
        if not _model_id(model) or '/' not in model:
            raise RunnerError('DeepSeek Harness 模型须使用原生 provider/model 标识')
        provider, model = model.split('/', 1)
        if not provider or not model:
            raise RunnerError('DeepSeek Harness 模型须使用原生 provider/model 标识')
    else:
        model = default_model
    effort = turn.effort or (default_effort if not explicit else None)
    if effort and not _model_id(effort):
        raise RunnerError('DeepSeek Harness 思考档位无效')
    if not provider and not model and not effort:
        return {}
    value = dict(provider=provider or _OFFICIAL_PROVIDER, model=model or _OFFICIAL_MODEL)
    if effort:
        value['reasoningEffort'] = effort
    return value


def _writable_dirs(turn):
    if turn.sandbox != 'workspace_write' or turn.independent:
        return []
    dirs = []
    for raw in turn.add_dirs:
        folder = Path(raw)
        if not folder.is_absolute() or not folder.resolve().is_dir():
            raise RunnerError('DeepSeek Harness 授权目录必须存在且是绝对路径')
        path = str(folder.resolve())
        if path not in dirs:
            dirs.append(path)
    return dirs


class _Acp:
    def __init__(self, process, update):
        self.process = process
        self.update = update
        self.sequence = 0

    def _send(self, value):
        self.process.stdin.write(json.dumps(dict(jsonrpc='2.0', **value), ensure_ascii=False) + '\n')
        self.process.stdin.flush()

    def request(self, method, params):
        self.sequence += 1
        request_id = self.sequence
        self._send(dict(id=request_id, method=method, params=params))
        for raw in self.process.stdout:
            try:
                response = _object(json.loads(raw))
            except ValueError:
                continue
            if response.get('id') == request_id and 'method' not in response:
                if 'error' in response:
                    error = _object(response['error'])
                    detail = safe_text(_object(error.get('data')).get('details')).strip()
                    if not detail:
                        detail = safe_text(error.get('message')).strip()
                    if 'already owned by an active write handle' in detail.casefold():
                        raise RunnerError('这条 DSH 会话正被另一个 DeepSeek Harness 窗口占用，请在原窗口切走或关闭该会话后重试')
                    if detail:
                        raise RunnerError(f'DeepSeek Harness 拒绝 {method}：{detail[:180]}')
                    raise RunnerError(f'DeepSeek Harness 拒绝 {method}，请检查原会话状态、工作目录和模型配置')
                return _object(response.get('result'))
            if response.get('method') == 'session/update':
                self.update(_object(response.get('params')))
            elif 'id' in response and 'method' in response:
                if response['method'] == 'session/request_permission':
                    self._send(dict(id=response['id'], result={'outcome': {'outcome': 'cancelled'}}))
                else:
                    self._send(dict(id=response['id'], error={'code': -32601, 'message': 'Method not found'}))
        raise InterruptedError('DeepSeek Harness ACP 已关闭')


class _DshNativeSteerBridge:
    """Private, one-run bridge to the official DSH Agent.steer plugin."""

    def __init__(self, temp, observe, run_id):
        self.path = temp / 's'
        if len(os.fsencode(self.path)) >= 100:
            raise RunnerError('DeepSeek Harness 插话套接字路径过长')
        self.token = secrets.token_hex(32)
        self.observe = observe
        self.run_id = run_id
        self.session_id = None
        self._active = None
        self._connected = Event()
        self._closed = Event()
        self._write_lock = Lock()
        self._state_lock = Lock()
        self._conn = None
        self._commands = {}
        self._bind_reply = None
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.settimeout(.2)
        self._server.bind(str(self.path))
        os.chmod(self.path, 0o600)
        self._server.listen(1)
        self._thread = Thread(target=self._serve, name='ct-dsh-steer-bridge', daemon=True)
        self._thread.start()

    def _write(self, value):
        raw = (json.dumps(value, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
        with self._write_lock:
            conn = self._conn
            if self._closed.is_set() or conn is None:
                return False
            try:
                conn.sendall(raw)
                return True
            except OSError:
                return False

    def _serve(self):
        conn = None
        stream = None
        try:
            while not self._closed.is_set():
                try:
                    conn, _ = self._server.accept()
                    break
                except TimeoutError:
                    continue
                except OSError:
                    return
            if conn is None:
                return
            conn.settimeout(2)
            stream = conn.makefile('rb')
            raw = stream.readline(256 * 1024 + 1)
            if len(raw) > 256 * 1024:
                return
            try:
                hello = _object(json.loads(raw))
            except (TypeError, ValueError):
                return
            if (hello.get('type') != 'hello' or not isinstance(hello.get('token'), str)
                    or not secrets.compare_digest(hello['token'], self.token)):
                try:
                    conn.sendall(b'{"type":"hello_ack","ok":false}\n')
                except OSError:
                    pass
                return
            self._conn = conn
            if not self._write({'type': 'hello_ack', 'ok': True}):
                return
            conn.settimeout(None)
            self._connected.set()
            while not self._closed.is_set():
                raw = stream.readline(256 * 1024 + 1)
                if not raw or len(raw) > 256 * 1024:
                    return
                try:
                    self._message(_object(json.loads(raw)))
                except (TypeError, ValueError):
                    continue
        except OSError:
            return
        finally:
            self._connected.clear()
            with self._state_lock:
                active = self._active
                session_id = self.session_id
                self._active = None
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
            self._conn = None
            if active and session_id:
                try:
                    self.observe(session_id=session_id, native_steer=None)
                except Exception:
                    pass

    def _message(self, message):
        kind = message.get('type')
        if kind == 'bound':
            with self._state_lock:
                pending = self._bind_reply
                if pending and message.get('command_id') == pending['command_id']:
                    pending['ok'] = (message.get('ok') is True and
                                     message.get('session_id') == self.session_id)
                    pending['event'].set()
            return
        if kind == 'active':
            session_id = message.get('session_id')
            turn_id = message.get('turn_id')
            if (not isinstance(session_id, str) or not isinstance(turn_id, str)
                    or message.get('run_id') != self.run_id):
                return
            with self._state_lock:
                if self.session_id != session_id or self._closed.is_set():
                    return
                if self._active == turn_id:
                    return
                self._active = turn_id
            self.observe(session_id=session_id, turn_id=turn_id, native_steer=self.native_steer)
            return
        if kind == 'inactive':
            session_id = message.get('session_id')
            with self._state_lock:
                if self.session_id != session_id or self._active is None:
                    return
                self._active = None
            self.observe(session_id=session_id, native_steer=None)
            return
        if kind == 'steer_result':
            request_id = message.get('request_id')
            with self._state_lock:
                pending = self._commands.get(request_id)
                if pending is None:
                    return
                state = message.get('state')
                pending['receipt'] = {'state': state} if state in ('unconfirmed', 'rejected') else None
                pending['event'].set()
                if state == 'rejected':
                    self._commands.pop(request_id, None)
            return
        if kind == 'steer_status':
            request_id = message.get('request_id')
            state = message.get('state')
            if state not in ('accepted', 'rejected'):
                return
            with self._state_lock:
                pending = self._commands.pop(request_id, None)
            if pending:
                pending['receipt'] = {'state': state}
                pending['event'].set()
                try:
                    pending['report_status'](state)
                except Exception:
                    pass

    def bind(self, session_id):
        if not isinstance(session_id, str):
            return False
        if not self._connected.wait(3) or self._closed.is_set():
            return False
        command_id = secrets.token_hex(16)
        reply = {'command_id': command_id, 'event': Event(), 'ok': False}
        with self._state_lock:
            self.session_id = session_id
            self._bind_reply = reply
        if not self._write({'type': 'bind', 'command_id': command_id, 'session_id': session_id,
                            'run_id': self.run_id}):
            return False
        if not reply['event'].wait(2):
            return False
        return reply['ok']

    def native_steer(self, text, request_id, report_status):
        if not isinstance(text, str) or not text.strip() or len(text) > 25_000:
            return {'state': 'rejected'}
        with self._state_lock:
            turn_id = self._active
            session_id = self.session_id
            if self._closed.is_set() or not self._connected.is_set() or not turn_id or not session_id:
                return {'state': 'rejected'}
            if request_id in self._commands:
                return {'state': 'unconfirmed'}
            pending = {'event': Event(), 'receipt': None, 'report_status': report_status}
            self._commands[request_id] = pending
        if not self._write({'type': 'steer', 'run_id': self.run_id, 'session_id': session_id,
                            'turn_id': turn_id, 'request_id': request_id, 'text': text}):
            with self._state_lock:
                self._commands.pop(request_id, None)
            return {'state': 'rejected'}
        if pending['event'].wait(1):
            receipt = pending['receipt']
            if receipt and receipt['state'] == 'rejected':
                return receipt
            if receipt and receipt['state'] == 'unconfirmed':
                return receipt
        return {'state': 'unconfirmed'}

    def close(self):
        if self._closed.is_set():
            return
        self._closed.set()
        with self._state_lock:
            active = self._active
            session_id = self.session_id
            self._active = None
        if active and session_id:
            try:
                self.observe(session_id=session_id, native_steer=None)
            except Exception:
                pass
        try:
            self._server.close()
        except OSError:
            pass
        conn = self._conn
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        with self._state_lock:
            pending = list(self._commands.values())
            self._commands.clear()
        for command in pending:
            command['event'].set()
        with self._write_lock:
            if self._conn is conn:
                self._conn = None
        self._thread.join(timeout=.5)
        try:
            self.path.unlink()
        except OSError:
            pass


class DshRunner(LocalRunner):
    def __init__(self, binary=None, *, home=None):
        super().__init__(binary)
        self.home = home

    @staticmethod
    def _interrupt(process):
        if process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGINT)
        except ProcessLookupError:
            return

        def finish():
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

        timer = Timer(6, finish)
        timer.daemon = True
        timer.start()

    def stop_node(self, node_id):
        with self._lock:
            if process := self._processes.get(node_id):
                self._interrupt(process)
            else:
                self._cancelled.add(node_id)

    def stop(self):
        with self._lock:
            self._stopped = True
            for process in self._processes.values():
                self._interrupt(process)

    def _patch(self, turn, profile, temp, selection, config, writable, steer_bridge=None):
        mode = 'read-only' if turn.independent else turn.sandbox.replace('_', '-')
        patches = []
        for name in ('llm-pi-ai', 'llm-deepseek', 'llm-deepseek-account'):
            if config.get(name):
                patches.append(dict(id=name, config=config[name]))
        if selection:
            patches.append(dict(id='agent-default-model', config=selection))
            if profile == 'acp':
                patches.append(dict(id='acp', config={k: selection[k] for k in ('provider', 'model')}))
        if profile == 'acp':
            patches.extend((dict(id='sandbox-policy', config=dict(mode=mode, additionalWritableRoots=writable)),
                            dict(id='approval', config=dict(policy='never'))))
        # 任何本机自定义展示模式都不能改变受管轮次的内建文件权限。
        patches.append(dict(id='permission', config=dict(defaultPreset=mode, presets={
            mode: dict(sandbox=mode, approval='never'),
        })))
        if turn.independent:
            patches.extend(dict(id=name, disabled=True) for name in _MANAGED_EXTENSIONS)
            patches.extend((dict(id='session-persistence-jsonl', config=dict(root=str(temp / 'sessions'))),
                            dict(id='session-projection-cache', disabled=True)))
        if turn.delegation_mode == 'brief':
            patches.extend(dict(id=name, disabled=True) for name in _BRIEF_EXTENSIONS)
        if steer_bridge is not None:
            source = Path(__file__).with_name('dsh_native_steer_plugin.mjs')
            plugin = temp / 'steer-plugin.mjs'
            shutil.copyfile(source, plugin)
            os.chmod(plugin, 0o600)
            patches.append(dict(insert=[dict(id='steep-native-steer', name=str(plugin),
                                config=dict(socketPath=str(steer_bridge.path), token=steer_bridge.token),
                                inject=['agents'])]))
        patch = temp / 'run.yml'
        with open(patch, 'w', encoding='utf-8', opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
            json.dump(patches, stream, ensure_ascii=False)
        return patch

    def _private_command(self, turn, command, temp=None):
        if not turn.independent:
            return command
        seatbelt = Path('/usr/bin/sandbox-exec')
        if not seatbelt.is_file():
            raise RunnerError('DeepSeek Harness 只读协作需要本机文件隔离，找不到 sandbox-exec')
        denied_reads = _protected_paths(turn)
        root = dsh_home(self.home)
        denied_reads += [root / 'sessions', root / 'storages/session_projcache']
        denied_writes = set(denied_reads) | {(turn.workspace_root or turn.cwd).resolve(), turn.cwd.resolve()}
        def rule(paths):
            return ' '.join(f'(subpath {json.dumps(str(path), ensure_ascii=False)})' for path in sorted(set(paths)))
        profile = (f'(version 1)(allow default)(deny file-read* {rule(denied_reads)})'
                   f'(deny file-write* {rule(denied_writes)})')
        if turn.delegation_mode == 'brief':
            executable = Path(command[0]).resolve()
            runtime = next((folder for folder in executable.parents if folder.suffix == '.app'), executable.parent)
            system = tuple(map(Path, ('/System', '/usr/lib', '/usr/libexec', '/usr/bin', '/bin', '/private/etc', '/dev')))
            readable = rule((turn.cwd.resolve(), runtime, root, temp, *system))
            profile += f'(deny file-read-data (require-not (require-any {readable} (literal "/"))))'
        return [str(seatbelt), '-p', profile, *command]

    def run(self, turn, observe):
        native_full = (turn.sandbox == 'danger_full_access' and not turn.task_id and turn.tier == 'owner'
                       and turn.native_owner and turn.verify_sandbox)
        if turn.actor != 'dsh' or (turn.sandbox not in {'read_only', 'workspace_write'} and not native_full):
            raise RunnerError('DeepSeek Harness 没有对应的执行角色或权限模式')
        if turn.resume and (not dsh_session_id(turn.session_id) or turn.independent):
            raise RunnerError('DeepSeek Harness 续接要求有效的原生会话 ID；独立方案必须新建会话')
        binary = self.binary or dsh_executable(self.home)
        if not binary:
            raise RunnerError('本机找不到 DeepSeek Harness CLI')
        # ACP 是原生图片输入入口。其他受管任务用逐轮强制权限的 headless。
        profile = 'acp' if not turn.task_id or turn.image_paths else 'headless'
        if turn.native_owner and turn.task_id:
            from .workspace_collaboration import wrap_agent_prompt
            turn = replace(turn, prompt=wrap_agent_prompt(turn.prompt))
        config = _config(self.home, profile)
        selected = _selected(turn, config)
        writable = _writable_dirs(turn)
        env = dict(DSH_HOME=str(dsh_home(self.home)), DSH_TELEMETRY_DISABLED='1',
                   DSH_PERMISSION_MODE=('read-only' if turn.independent else turn.sandbox.replace('_', '-')))
        if self.home is not None:
            env['HOME'] = str(Path(self.home).expanduser().resolve())
        with TemporaryDirectory(prefix='steep-dsh-') as temporary:
            temp = Path(temporary).resolve()
            steer_bridge = None
            if (turn.allow_native_steer is True and profile == 'acp' and not turn.task_id
                    and turn.actor == 'dsh' and turn.tier == 'owner' and turn.native_owner
                    and not turn.independent):
                try:
                    steer_bridge = _DshNativeSteerBridge(temp, observe, turn.node_id)
                except (OSError, RunnerError):
                    steer_bridge = None
            patch = self._patch(turn, profile, temp, selected, config, writable, steer_bridge)
            command = self._private_command(turn, [str(binary), '--profile', profile, '--patch', str(patch)], temp)
            try:
                if profile == 'acp':
                    result = self._run_acp(command, turn, observe, env, selected, steer_bridge)
                else:
                    result = self._run_headless(command, turn, observe, env, writable)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise RunnerError('DeepSeek Harness CLI 启动或通讯失败') from exc
            finally:
                if steer_bridge is not None:
                    steer_bridge.close()
            transcript = dsh_session_path(result.session_id, self.home, root=temp if turn.independent else None)
            if not turn.independent:
                result.transcript_path = transcript
            if transcript:
                model, effort, usage = dsh_native_observations(transcript)
                result.model_confirmed = model or result.model_confirmed
                result.effort_confirmed = effort if model else result.effort_confirmed
                if not result.usage and usage:
                    self._usage(result, usage, observe)
                if result.model_confirmed:
                    observe(model_confirmed=result.model_confirmed, effort_confirmed=result.effort_confirmed)
        return result

    @staticmethod
    def _bind(result, identity, observe):
        if not dsh_session_id(identity) or (result.session_id and identity != result.session_id):
            raise RunnerError('DeepSeek Harness 返回了不匹配的原生会话 ID')
        if not result.session_id:
            result.session_id = identity
            observe(session_id=identity)

    @staticmethod
    def _usage(result, usage, observe):
        sample = {dest: usage[src] for src, dest in _TOKEN_FIELDS.items() if type(usage.get(src)) is int}
        if sample:
            total = result.usage or {}
            result.usage = {key: total.get(key, 0) + sample.get(key, 0) for key in total.keys() | sample.keys()}
            observe(usage=result.usage)

    @staticmethod
    def _tool_observer(turn, result, observe):
        calls, files = {}, {}

        def consume(event):
            if not turn.task_id:
                observe(tool_event=event)
                return
            call_id, kind = event.get('callId'), event.get('type')
            if not isinstance(call_id, str):
                return
            if kind == 'tool_call':
                inputs = _object(event.get('input'))
                tool = event.get('tool')
                path = inputs.get('path') or inputs.get('file_path')
                if tool in ('read', 'read_image', 'Read', 'read_file', 'fs_read') and isinstance(path, str) and path:
                    calls[call_id] = path
                observe(text='正在读取或核查资料')
            elif event.get('status') == 'completed' and (path := calls.pop(call_id, None)):
                files[str((turn.cwd / path).resolve())] = None
                result.read_files = list(files)
                observe(text=f'已读取 {len(files)} 个文件', read_files=result.read_files)

        return consume

    def _run_headless(self, command, turn, observe, env, writable):
        result = TurnResult(session_id=turn.session_id if turn.resume else None)
        on_tool = self._tool_observer(turn, result, observe)
        partial = ''
        final = False
        mode = env['DSH_PERMISSION_MODE']
        command += ['--json', '--permission-mode', mode, '--approval-policy', 'never']
        if turn.resume:
            command += ['--session-id', turn.session_id]
        for directory in writable:
            command += ['--add-dir', directory]

        def consume(event):
            nonlocal partial, final
            kind = event.get('type')
            if kind in ('session', 'final'):
                self._bind(result, event.get('sessionId'), observe)
            if kind == 'final':
                final = True
                result.text = event['text'] if isinstance(event.get('text'), str) else ''
                if _object(event.get('reason')).get('kind') != 'completed':
                    result.error = 'DeepSeek Harness 运行中断或返回执行错误'
            elif kind == 'error':
                result.error = 'DeepSeek Harness 无法完成执行，请检查原会话和模型配置'
            elif kind == 'text' and isinstance(event.get('text'), str):
                partial += event['text']
                observe(partial_output=partial)
            elif kind == 'thinking' and isinstance(event.get('text'), str):
                if not turn.task_id:
                    observe(thinking=event['text'])
            elif kind in {'tool_call', 'tool_result'}:
                if turn.delegation_mode == 'brief':
                    raise RunnerError('材料限定的 Bot 发起了工具调用，本轮未取得有效回执')
                on_tool(event)
            elif kind == 'status' and event.get('phase') == 'step_end':
                self._usage(result, _object(event.get('usage')), observe)

        # 通过 stdin 支持长 Brief 和以 -- 开头的正文，避免命令行泄露任务内容。
        with TemporaryFile(mode='w+b') as prompt:
            prompt.write(turn.prompt.encode('utf-8'))
            prompt.seek(0)
            result.exit_code = self._events([*command, '--', '-'], turn, observe, consume,
                                            stdin=prompt, extra_env=env)
        if not final:
            result.text = partial
            result.error = result.error or 'DeepSeek Harness 未返回执行回执'
            result.exit_code = result.exit_code or 1
        return result

    def _run_acp(self, command, turn, observe, env, selection, steer_bridge=None):
        result = TurnResult(session_id=turn.session_id if turn.resume else None)
        on_tool = self._tool_observer(turn, result, observe)
        mode = env['DSH_PERMISSION_MODE']
        full = mode == 'danger-full-access'
        if turn.resume:
            history = dsh_history(turn.session_id, self.home, include_messages=False)
            previous = history.get('sandbox_mode') if history else None
            if (history is None or Path(history['cwd']).resolve() != turn.cwd.resolve()
                    or (full and (previous != 'danger-full-access' or history.get('approval_policy') != 'never'))
                    or (not full and previous == 'danger-full-access')
                    or (turn.sandbox == 'read_only' and previous == 'workspace-write')
                    or (turn.verify_sandbox and previous not in (None, mode))):
                raise RunnerError('DeepSeek Harness 原会话目录或权限与本轮不兼容')

        def update(event):
            if event.get('sessionId') != result.session_id:
                return
            payload = _object(event.get('update'))
            kind = payload.get('sessionUpdate')
            chunk = _object(payload.get('content'))
            if kind == 'usage_update' and not turn.task_id:
                observe(context_usage=acp_context(payload))
            elif kind in ('agent_message_chunk', 'agent_thought_chunk') and isinstance(chunk.get('text'), str):
                if kind == 'agent_message_chunk':
                    result.text += chunk['text']
                    observe(partial_output=result.text)
                elif not turn.task_id:
                    observe(thinking=chunk['text'])
            elif kind in ('tool_call', 'tool_call_update'):
                tool = dict(type='tool_call' if kind == 'tool_call' else 'tool_result',
                            callId=payload.get('toolCallId'), tool=payload.get('title'),
                            status=payload.get('status'), input=payload.get('rawInput'),
                            kind=payload.get('kind'), locations=payload.get('locations'), content=payload.get('content'),
                            result='\n'.join(str(_object(_object(block).get('content')).get('text', ''))
                                             for block in (payload.get('content') or [])))
                on_tool(tool)

        with self._process(command, turn, observe, stdin=subprocess.PIPE, extra_env=env) as process:
            rpc = _Acp(process, update)
            hello = rpc.request('initialize', dict(protocolVersion=1, clientCapabilities={}))
            args = dict(cwd=str(turn.cwd.resolve()), mcpServers=[])
            if turn.resume:
                opened = rpc.request('session/resume', dict(args, sessionId=turn.session_id))
                identity = result.session_id
            else:
                opened = rpc.request('session/new', args)
                identity = opened.get('sessionId')
            if turn.resume or turn.verify_sandbox:
                active = dsh_history(identity, self.home, include_messages=False)
                if (not active or (turn.verify_sandbox and active.get('sandbox_mode') != mode)
                        or (full and active.get('approval_policy') != 'never')
                        or (not full and active.get('sandbox_mode') == 'danger-full-access')
                        or (turn.sandbox == 'read_only' and active.get('sandbox_mode') == 'workspace-write')):
                    raise RunnerError('DeepSeek Harness 未确认本轮所选权限')
            if not turn.resume:
                self._bind(result, identity, observe)
            if steer_bridge is not None:
                steer_bridge.bind(identity)
            session = dict(sessionId=result.session_id)
            options = opened.get('configOptions') or []
            if selection and turn.resume and turn.model not in (None, '', 'follow_client'):
                model_value = json.dumps([selection['provider'], selection['model']], separators=(',', ':'))
                changed = rpc.request('session/set_config_option', dict(session, configId='model', value=model_value))
                options = changed.get('configOptions') or options
            if selection.get('reasoningEffort') and (turn.effort or not turn.resume):
                effort = selection['reasoningEffort']
                option = next((_object(row) for row in options if _object(row).get('id') == 'reasoning_effort'), {})
                if option.get('currentValue') != effort:
                    changed = rpc.request('session/set_config_option', dict(session, configId='reasoning_effort', value=effort))
                    options = changed.get('configOptions') or options
            self._confirm_options(result, options)
            prompt = [dict(type='text', text=turn.prompt)]
            if turn.image_paths:
                capabilities = _object(_object(hello.get('agentCapabilities')).get('promptCapabilities'))
                if not capabilities.get('image'):
                    raise RunnerError('当前 DeepSeek Harness 模型未声明图片输入能力')
                for raw in turn.image_paths:
                    path = Path(raw)
                    mime = mimetypes.guess_type(path.name)[0]
                    if not mime or not mime.startswith('image/'):
                        raise RunnerError('DeepSeek Harness 只支持图片附件')
                    prompt.append(dict(type='image', mimeType=mime, data=base64.b64encode(path.read_bytes()).decode('ascii')))
            finish = rpc.request('session/prompt', dict(session, prompt=prompt))
            rpc.request('session/close', session)
            process.stdin.close()
            result.exit_code = process.wait(timeout=8)
            if finish.get('stopReason') != 'end_turn':
                result.exit_code = result.exit_code or 1
                result.error = 'DeepSeek Harness 对话已停止或未完成'
        return result

    @staticmethod
    def _confirm_options(result, options):
        for option in map(_object, options):
            current = option.get('currentValue')
            if option.get('id') == 'model' and isinstance(current, str):
                try:
                    provider, model = json.loads(current)
                except (TypeError, ValueError):
                    continue
                if _model_id(provider) and _model_id(model):
                    result.model_confirmed = f'{provider}/{model}'
            elif option.get('id') == 'reasoning_effort' and _model_id(current):
                result.effort_confirmed = current
