"""Run official ACP with native sign-in and an isolated, per-turn tool configuration."""
from contextlib import suppress
import json
import os
from pathlib import Path
import pwd
from queue import Empty, Full, Queue
import re
import shutil
import signal
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic

from ..collaboration_matrix import validate_partner_role_id
from ..util import RunnerError, safe_text
from .adapters import TurnResult
from .agy_workspace_reader import MAX_AUDIT_BYTES, ReadError, check_portable_scope
from .schema import session_uuid
from .workspace_files import protected

READER_AGENT = 'steep-workspace-reader'
READER_NAME = 'ctreadonly'
_AGY_BRIEF_AGENT = 'steep-brief-review'
_AGY_FAMILY = re.compile(r'(gemini-4-(?:neon|carbon|argon|hydrogen)|gemini-3\.8-flash|claude-(?:opus|sonnet)-5-5)-(low|medium|high|xhigh|max|ultra)')
_AGY_BRIEF_PROFILE = '''---
name: steep-brief-review
description: 按给定 Brief 独立拟定方案
mainAgent: true
subagent: false
excludeDefaultComponents: true
tools: []
mcpServers: []
commandExecutionPolicy: off
---
按任务书要求，只使用提供的文字材料独立拟定方案。无需调用工具，也不得读取任何本机资料或历史。
'''


def native_keychain(home):
    # Ask macOS only for the location of this user's default keychain. Never query an item.
    if home != Path(pwd.getpwuid(os.getuid()).pw_dir).resolve():
        return None
    try:
        result = subprocess.run(['/usr/bin/security', 'default-keychain', '-d', 'user'],
                                capture_output=True, text=True, timeout=3, check=True)
        path = Path(result.stdout.strip().strip('"')).resolve(strict=True)
        if path.parent == home / 'Library/Keychains' and path.is_file():
            return path
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass
    return None


def keychain_profile(executable, keychain, reader_python=None, *, restrict_exec=False):
    if not keychain and not restrict_exec:
        return ''
    binary = json.dumps(str(Path(executable).resolve()), ensure_ascii=False)
    reader = (f'(allow process-exec (require-all (literal {json.dumps(reader_python, ensure_ascii=False)}) (process-path {binary})))'
              if reader_python else '')
    profile = (f'(deny process-exec)'
               f'(allow process-exec (require-all (literal {binary}) (process-path "/usr/bin/sandbox-exec")))'
               f'{reader}')
    if not keychain:
        return profile
    path = json.dumps(str(keychain), ensure_ascii=False)
    # 仅允许 agy 启动系统安全助手，且只有该系统二进制可以读取已核验的钥匙串。
    return (profile
            + f'(allow process-exec (require-all (literal "/usr/bin/security") (process-path {binary})))'
            f'(allow file-read-data (require-all (process-path "/usr/bin/security") '
            f'(process-attribute is-platform-binary) (literal {path})))')


def reader_executable():
    if sys.platform == 'darwin':
        from ctypes import CDLL, byref, c_uint32, create_string_buffer

        # Apple 的 python3 可能是会再执行 Python.app 的启动器，Seatbelt 只允许直接启动实际解释器。
        path = create_string_buffer(4096)
        size = c_uint32(len(path))
        if CDLL(None)._NSGetExecutablePath(path, byref(size)) == 0:
            return str(Path(os.fsdecode(path.value)).resolve(strict=True))
        raise RunnerError('无法核验 Antigravity 只读读取器的本机 Python 解释器')
    return str(Path(sys.executable).resolve(strict=True))


def reader_server(cwd, excludes, audit, *, portable_boundaries=False):
    script = Path(__file__).with_name('agy_workspace_reader.py').resolve()
    args = ['-I', '-B', str(script), str(cwd)]
    if audit is not None:
        args += ['--audit', str(audit)]
    for directory in excludes:
        args.extend(('--exclude', str(directory)))
    if portable_boundaries:
        args.append('--portable-boundaries')
    return dict(name=READER_NAME, command=reader_executable(), args=args, env=[])


def read_receipt(audit, root):
    try:
        with os.fdopen(os.open(audit, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
                raise ValueError
            data = stream.read(MAX_AUDIT_BYTES + 1)
            if len(data) > MAX_AUDIT_BYTES:
                raise ValueError
        paths = set()
        for line in data.splitlines():
            relative = json.loads(line)
            if not isinstance(relative, str) or not relative:
                raise ValueError
            path = Path(relative)
            if path.is_absolute() or '..' in path.parts or not path.parts or protected(path):
                raise ValueError
            paths.add(str(root / path))
        return sorted(paths)
    except (OSError, ValueError) as exc:
        raise RunnerError('工作区读取回执不完整，本次委派未完成。') from exc


def prepare_profile(temp, run_cwd, name, brief_profile, server):
    agents = run_cwd / '.agents/agents'
    agents.mkdir(parents=True)
    profile = brief_profile if server is None else (
        f'---\nname: {name}\ndescription: 读取指定工作区中的材料\nmainAgent: true\nsubagent: false\n'
        f'tools: []\nexcludeDefaultComponents: true\nmcpServers: [{{name: {READER_NAME}}}]\n'
        'commandExecutionPolicy: off\n---\n项目的真实根目录是 ctreadonly 映射的工作区。'
        '使用 read_resource 按需读取其中已有的 AGENTS.md 和项目工作入口，遵循其规则及本轮只读范围。'
        'ServerName 为 ctreadonly。Uri 为 ctworkspace://help 可获得帮助，'
        'ctworkspace://list/. 列出根目录，ctworkspace://read/ 后接编码后的工作区相对路径。'
        '需要检索时使用 ctworkspace://search/.?query= 后接编码的文字。\n')
    (agents / (name + '.md')).write_text(profile, encoding='utf-8')
    config = temp / 'gemini/steep-foreground'
    config.mkdir(parents=True)
    permissions = dict(deny=['read_file(*)', 'write_file(*)', 'command(*)', 'unsandboxed(*)',
                             'read_url(*)', 'execute_url(*)'])
    (config / 'settings.json').write_text(json.dumps(dict(permissions=permissions)), encoding='utf-8')


def agy_executable(home):
    binary = home / '.gemini/bin/agy'
    return str(binary) if os.access(binary, os.X_OK) and binary.is_file() else (
        shutil.which('agy') if home == Path.home() else None)


def agy_selection(model):
    match = _AGY_FAMILY.fullmatch(model or '')
    return match.groups() if match else (model, None)


class _AgyLoginRequired(RunnerError):
    pass


class AgyACP:
    """App 和本地命令共用的 ACP 进程与只读隔离。"""

    def __init__(self, home, executable, *, private_paths=(), nested_boundaries=(), portable=False):
        self.home, self.agy = home, executable
        self._agy_private_paths = private_paths
        self._nested_boundaries = nested_boundaries
        self._agy_portable = portable

    def _agy_boundaries(self, cwd):
        return [path for path in self._nested_boundaries if path != cwd and path.is_relative_to(cwd)]

    def _spawn(self, job, command):
        process = subprocess.Popen(command, cwd=job.get('process_cwd', job['cwd']), text=True, encoding='utf-8', errors='replace',
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   start_new_session=True, bufsize=1, env=job.get('env'))
        job['process'] = process
        stream = Queue(maxsize=512)

        def read():
            try:
                for line in process.stdout:
                    while not job.get('done'):
                        try:
                            stream.put(line, timeout=.2)
                            break
                        except Full:
                            continue
                    if job.get('done'):
                        return
            finally:
                while not job.get('done'):
                    try:
                        stream.put(None, timeout=.2)
                        return
                    except Full:
                        continue

        Thread(target=read, daemon=True).start()
        return process, stream

    @staticmethod
    def _write(process, value):
        process.stdin.write(json.dumps(value, ensure_ascii=False) + '\n')
        process.stdin.flush()

    def _receive(self, job, stream):
        while not job['cancel'].is_set():
            if monotonic() - job['started'] > 1800:
                raise RunnerError('本轮运行超时')
            try:
                line = stream.get(timeout=.15)
            except Empty:
                return {}
            if line is None:
                raise EOFError
            try:
                value = json.loads(line)
            except ValueError:
                return {}
            return value if isinstance(value, dict) else {}
        return {}

    def _agy_config_job(self, cwd):
        return dict(cwd=cwd, started=monotonic(), process=None, cancel=Event(), rpc=0)

    def _agy_rpc(self, job, process, stream, method, params, on_update=None, timeout=20):
        job['rpc'] = job.get('rpc', 0) + 1
        request_id = job['rpc']
        self._write(process, dict(jsonrpc='2.0', id=request_id, method=method, params=params))
        deadline = min(monotonic() + timeout, job.get('foreground_deadline', float('inf')))
        while not job['cancel'].is_set():
            if monotonic() > deadline:
                raise RunnerError(f'Antigravity {method} 响应超时')
            message = self._receive(job, stream)
            if message.get('id') == request_id and not message.get('method'):
                if 'error' in message:
                    error = message['error']
                    if job.get('foreground') and isinstance(error, dict) and error.get('code') == -32000:
                        raise _AgyLoginRequired('Antigravity 官方 ACP 需要先完成 Google 登录')
                    detail = safe_text(error.get('message') or '').strip()[:180] if isinstance(error, dict) else ''
                    raise RunnerError(f'Antigravity 无法完成 {method}' + (f'：{detail}' if detail else ''))
                return message.get('result') or {}
            if message.get('method') == 'session/update' and on_update:
                on_update(message.get('params') or {})
            elif 'id' in message and message.get('method'):
                if message['method'] == 'session/request_permission':
                    result = {'outcome': {'outcome': 'cancelled'}}
                    self._write(process, dict(jsonrpc='2.0', id=message['id'], result=result))
                else:
                    self._write(process, dict(jsonrpc='2.0', id=message['id'],
                                              error=dict(code=-32601, message='Method not supported')))
        return {}

    def run_foreground_agy(self, request, cancelled):
        """在已校验的绑定范围内，通过官方 ACP 运行单轮只读搭档。"""
        if not self.agy:
            raise RunnerError('本机未安装 Antigravity CLI')
        seatbelt = Path('/usr/bin/sandbox-exec')
        if not seatbelt.is_file():
            raise RunnerError('无法验证本机只读隔离，未运行 Antigravity')
        if cancelled.is_set():
            return {}
        cwd = Path(request['cwd'])
        model, effort = request['model'] or 'follow_client', request['effort']
        if model == 'follow_client' and effort:
            raise RunnerError('须指定 Antigravity 模型后才能选择思考档位')
        peer = request['role'] == 'peer'
        with TemporaryDirectory(prefix='steep-agy-foreground-') as temporary:
            temp = Path(temporary).resolve()
            cwd = cwd.resolve(strict=True)
            if cwd != Path(request['cwd']):
                raise RunnerError('协作目录已变化')
            run_cwd = temp / 'empty-workspace'
            run_cwd.mkdir(mode=0o700)
            name = _AGY_BRIEF_AGENT if peer else READER_AGENT
            audit = temp / 'reads.jsonl'
            server = None
            if not peer:
                audit.touch(mode=0o600, exist_ok=False)
                server = reader_server(cwd, self._agy_boundaries(cwd), audit, portable_boundaries=self._agy_portable)
            prepare_profile(temp, run_cwd, name, _AGY_BRIEF_PROFILE, server)
            profile = self._foreground_agy_profile(run_cwd, temp, original=cwd, reader=server is not None)
            profile += keychain_profile(self.agy, native_keychain(self.home), server['command'] if server else None,
                                        restrict_exec=self._agy_portable)
            settings = json.dumps(str(temp / 'gemini/steep-foreground/settings.json'), ensure_ascii=False)
            profile += f'(deny file-write* (literal {settings}))'
            if server:
                log = json.dumps(str(audit), ensure_ascii=False)
                python = json.dumps(server['command'], ensure_ascii=False)
                profile += f'(deny file-write* (require-all (literal {log}) (require-not (process-path {python}))))'
            env = {key: os.environ[key] for key in ('LANG', 'LC_ALL', 'LC_CTYPE', 'SHELL', 'TERM') if key in os.environ}
            env.update(HOME=str(self.home), TMPDIR=str(temp), PATH=os.defpath, STEEP_RUNNER_DIRECT_ACP='1')
            if self._agy_portable:
                env['STEEP_SUBAGENT_ROLE'] = request['role']
                if peer:
                    env['STEEP_INDEPENDENT_PHASE'] = 'peer_plan'
            command = [str(seatbelt), '-p', profile, self.agy, 'acp', '--sandbox', '--disable-telemetry',
                       '--include-default-customizations=false', '--app-data-dir', 'steep-foreground',
                       '--gemini-dir', str(temp / 'gemini'),
                       '--log-file', str(temp / 'acp.log'), '--agent', name]
            result = self._foreground_agy_turn(command, run_cwd, request['prompt'], model, cancelled, env,
                                               requested_effort=effort, independent=peer,
                                               reader=server)
            if peer and result.get('exit_code') == 0:
                result['isolation'] = 'brief_only'
            elif server and result.get('exit_code') == 0:
                # Only the bounded reader records file access. Model text isn't an access receipt.
                result['read_files'] = read_receipt(audit, cwd)
            return result

    def _foreground_agy_profile(self, cwd, temp, *, original=None, reader=False, private_runtime=False):
        def rules(paths):
            return ' '.join(f'(subpath {json.dumps(str(path), ensure_ascii=False)})' for path in paths)

        # 只开放本轮 cwd、隔离运行目录与必要系统文件。原生会话和本机凭据目录不可读。
        native = self.home / '.gemini'
        system = ('/System', '/bin', '/sbin', '/usr/bin', '/usr/lib', '/usr/libexec', '/usr/share',
                  '/Library/Apple', '/Library/Preferences', '/Library/Developer/CommandLineTools', '/private/etc', '/dev')
        readable = rules((cwd, temp, *system)) + ' (literal "/")'
        private = [*self._agy_private_paths, (original or cwd) / '.agent/private']
        if reader:
            python = json.dumps(reader_executable(), ensure_ascii=False)
            libraries = (Path(sys.base_prefix) / 'lib', Path(__file__).resolve().parents[1])
            app_dir = Path(__file__).resolve().parents[2]
            literals = {app_dir, app_dir / 'VERSION', *original.parents, *temp.parents}
            ancestors = ' '.join(f'(literal {json.dumps(str(path), ensure_ascii=False)})'
                                 for path in sorted(literals))
            readable += (f' (literal {python}) (require-all (process-path {python}) '
                         f'(require-any {rules((original, *libraries))} {ancestors}))')
            private.extend(self._agy_boundaries(original))
        else:
            private.extend((original,) if original else self._agy_boundaries(cwd))
        private.extend((native / 'antigravity', native / 'antigravity-cli', native / 'antigravity-oauth-token'))
        forbidden = rules(private)
        if private_runtime:
            forbidden = f'(require-all (require-any {forbidden}) (require-not {rules((temp,))}))'
        dotted = '#"/([.]git|[.]ssh|[.]aws|[.]codex|[.]claude|[.]env[^/]*|[.]antigravity_cockpit)(/|$)"'
        return (f'(version 1)(allow default)(deny file-read-data (require-all '
                f'(require-not (require-any {readable} (literal {json.dumps(str(Path(self.agy).resolve()))})))))'
                f'(deny file-write* (require-not (require-any (subpath {json.dumps(str(temp))}) (literal "/dev/null"))) '
                f'(subpath {json.dumps(str(cwd))}))'
                f'(deny file-read-data {forbidden} (regex {dotted}))')

    @staticmethod
    def _foreground_agy_model(opened, wanted, effort):
        models = opened.get('models') or {}
        current = models.get('currentModelId')
        if wanted == 'follow_client':
            return current if isinstance(current, str) else None
        available = [row['modelId'] for row in models.get('availableModels', [])
                     if isinstance(row, dict) and isinstance(row.get('modelId'), str)]
        candidates = [model for model in available
                      if (model == wanted or agy_selection(model)[0] == wanted)
                      and (not effort or agy_selection(model)[1] == effort)]
        if not candidates:
            raise RunnerError('Antigravity 会话未提供所选模型或思考档位，请重新选择后发起')
        if current in candidates:
            return current
        if wanted in candidates:
            return wanted
        return next((model for model in candidates if agy_selection(model)[1] == 'medium'), candidates[0])

    def _foreground_agy_turn(self, command, cwd, text, model, cancelled, env, *, requested_effort=None,
                             independent=False, reader=None):
        job = dict(self._agy_config_job(cwd), cancel=cancelled, env=env, foreground=True)
        job['foreground_deadline'] = job['started'] + 300
        process = None
        sid = None
        reply = []
        count = 0
        interrupted = False

        def update(params):
            nonlocal count, interrupted
            if params.get('sessionId') != sid:
                return
            item = params.get('update') or {}
            kind = item.get('sessionUpdate')
            if independent and kind in ('tool_call', 'tool_call_update'):
                interrupted = True
                raise RunnerError('独立 Peer 发起了工具调用，本轮无法作为独立方案采用')
            if kind == 'agent_message_chunk' and isinstance(item.get('content'), dict):
                chunk = item['content'].get('text')
                if not isinstance(chunk, str):
                    return
                count += len(chunk)
                if count > 128_000:
                    raise RunnerError('Antigravity 返回内容超过本机委派上限')
                reply.append(chunk)

        try:
            if cancelled.is_set():
                return {}
            process, stream = self._spawn(job, command)
            self._agy_rpc(job, process, stream, 'initialize', dict(protocolVersion=1, clientCapabilities={}))
            if cancelled.is_set():
                return {}
            params = dict(cwd=str(cwd), mcpServers=[reader] if reader else [])
            try:
                opened = self._agy_rpc(job, process, stream, 'session/new', params)
            except _AgyLoginRequired as error:
                raise RunnerError('Antigravity 未能复用本机登录。请在官方 agy 中检查登录状态后重试。') from error
            sid = opened.get('sessionId')
            if cancelled.is_set():
                return {}
            if not session_uuid(sid):
                raise RunnerError('Antigravity 未返回新建会话标识')
            selected = self._foreground_agy_model(opened, model, requested_effort)
            if model != 'follow_client':
                self._agy_rpc(job, process, stream, 'session/set_model', dict(sessionId=sid, modelId=selected))
            if cancelled.is_set():
                return {}
            prefix = ('你是方案搭档，请按任务书独立出方案。只使用下面给定的 Brief，不读取项目、其他方案或历史。' if independent
                      else '在只读范围执行这一轮工作，使用指定目录和下面的材料。')
            prompt = prefix + '不要写文件、启动后台任务或递归委派。无法完成时说明原因。\n\n' + text
            result = self._agy_rpc(job, process, stream, 'session/prompt',
                                   dict(sessionId=sid, prompt=[dict(type='text', text=prompt)]), update, timeout=300)
            body = safe_text(''.join(reply)).strip()
            if cancelled.is_set():
                return {}
            # Some official CLI errors arrive as a warning message followed by end_turn.
            warning = re.fullmatch(r'⚠\ufe0f?[ \t]*(.+)', body)
            if warning:
                detail = warning[1].lower()
                if 'failed_precondition' in detail and 'location is not supported' in detail:
                    raise RunnerError('Antigravity 服务拒绝本次请求：当前地区不支持该模型服务。')
                if re.match(r'(failed to construct executor\b|failed to resolve components\b|'
                            r'[a-z_]+\s*\(code \d{3}\)\s*:)', detail):
                    raise RunnerError('Antigravity 服务或工具配置未就绪，本次委派没有返回结果。')
            if result.get('stopReason') != 'end_turn' or not body:
                raise RunnerError('Antigravity 未返回完整协作结果')
            try:
                self._agy_rpc(job, process, stream, 'session/close', dict(sessionId=sid), timeout=3)
            except (EOFError, OSError, RunnerError):
                pass
            confirmed, effort = agy_selection(selected)
            return dict(text=body, session_id=sid, model_confirmed=confirmed, effort_confirmed=effort,
                        read_files=[], error=None, exit_code=0)
        except (KeyboardInterrupt, RunnerError):
            interrupted = True
            raise
        except (EOFError, BrokenPipeError) as error:
            code = process.poll() if process else None
            if process and code is None:
                try:
                    code = process.wait(timeout=.2)
                except subprocess.TimeoutExpired:
                    pass
            suffix = f'（退出码 {code}）' if code is not None else ''
            raise RunnerError(f'Antigravity ACP 进程提前结束{suffix}，本次委派未完成') from error
        finally:
            process = job['process']
            if process and process.poll() is None and (cancelled.is_set() or interrupted) and session_uuid(sid):
                try:
                    self._write(process, dict(jsonrpc='2.0', method='session/cancel', params=dict(sessionId=sid)))
                except (OSError, ValueError):
                    pass
            job['done'] = True
            if process:
                with suppress(OSError):
                    process.stdin.close()
                try:
                    process.wait(timeout=.25)
                except subprocess.TimeoutExpired:
                    self._terminate(process)
                finally:
                    with suppress(OSError):
                        process.stdout.close()

    @staticmethod
    def _terminate(process):
        if process and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=2)
            except ProcessLookupError:
                pass
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()


def run_local_agy_partner(*, workspace_root, cwd, prompt, role, model=None, effort=None,
                          role_id=None, role_name=None, nested_boundaries=(), cancelled=None, home=None):
    """通过官方 ACP 按需运行已核验工作区中的本地只读搭档。"""
    cancelled = cancelled if cancelled is not None else Event()
    if cancelled.is_set():
        return TurnResult(error='已取消 Antigravity 委派', exit_code=130)
    if os.environ.get('STEEP_INDEPENDENT_PHASE') or os.environ.get('STEEP_SUBAGENT_ROLE'):
        return TurnResult(error='搭档会话不能递归发起 Antigravity 委派', exit_code=2)
    try:
        if role not in ('peer', 'execution'):
            raise RunnerError('Antigravity 只接受独立 Peer 或只读 Execution')
        validate_partner_role_id(role_id or role)
        if role_name not in (None, '') and (not isinstance(role_name, str) or not role_name.strip()
                                           or len(role_name) > 80 or any(char in role_name for char in '\r\n\t\0')):
            raise RunnerError('搭档显示名须为单行文字')
        for key, value, limit in (('prompt', prompt, 25_000), ('model', model, 160), ('effort', effort, 80)):
            if key != 'prompt' and value in (None, ''):
                continue
            if not isinstance(value, str) or not value.strip() or len(value) > limit or '\0' in value:
                raise RunnerError(f'委派的 {key} 无效')
        root, directory = Path(workspace_root), Path(cwd)
        if (not root.is_absolute() or root == Path('/') or root.resolve(strict=True) != root or not root.is_dir()
                or not directory.is_relative_to(root) or directory.resolve(strict=True) != directory
                or not directory.is_dir() or protected(directory)):
            raise RunnerError('Antigravity 协作目录超出本次绑定范围或目录已变化')
        boundaries = tuple(Path(path).resolve() for path in nested_boundaries)
        if any(path != root and path.is_relative_to(root) and directory.is_relative_to(path) for path in boundaries):
            raise RunnerError('Antigravity 协作目录位于另一个工作区内')
        try:
            check_portable_scope(root, directory)
        except (ReadError, OSError) as error:
            raise RunnerError('Antigravity 协作目录位于另一个工作区内或边界不可核对') from error
        home = Path(home or Path.home()).resolve()
        binary = home / '.gemini/bin/agy'
        if not os.access(binary, os.X_OK) or not binary.is_file():
            raise RunnerError('本机未安装 Antigravity CLI，请先通过官方渠道安装 agy')
        acp = AgyACP(home, str(binary), private_paths=(home / 'Library/Application Support/Steep/Runner',),
                     nested_boundaries=boundaries, portable=True)
        result = acp.run_foreground_agy(dict(cwd=str(directory), role=role, prompt=prompt, model=model, effort=effort),
                                        cancelled)
        if not cancelled.is_set():
            return TurnResult(**result)
    except KeyboardInterrupt:
        cancelled.set()
    except RunnerError as error:
        if not cancelled.is_set():
            return TurnResult(error=str(error), exit_code=2)
    except (OSError, RuntimeError, ValueError):
        if not cancelled.is_set():
            return TurnResult(error='本机无法启动 Antigravity ACP 或访问协作目录', exit_code=2)
    return TurnResult(error='已取消 Antigravity 委派', exit_code=130)
