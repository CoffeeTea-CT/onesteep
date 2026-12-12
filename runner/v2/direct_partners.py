"""本机直接对话的独立只读 Bot。调用方已完成本轮提及确认。"""
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from uuid import uuid4

from ..collaboration_matrix import (CALLERS, COLLABORATION_TARGETS, bot_default_prompt, bot_roles_for,
                                    validate_bot_role_id)
from ..util import RunnerError
from .adapters import AgentTurn, ClaudeCodeRunner, CodexRunner, TurnResult
from .client import CTClient
from .collab_cli import request_foreground
from .dsh_runtime import DshRunner
from .workspace_collaboration import agent_binary, configured_bot_bindings, effective_collaboration

_TURN_SECONDS = 300
_POLL_SECONDS = .15
_STOP_SECONDS = 8
BOT_TASK_HEADER = '你是本轮独立只读 Bot。完成下面的任务并把证据交还主 Agent。'
# 旧版会话首句也用于识别后台只读子会话，避免升级后混入主会话列表。
BOT_TASK_HEADERS = (BOT_TASK_HEADER, '你是本轮独立只读搭档。完成下面的任务并把证据交还主 Agent。')
_INSTRUCTIONS = (
    BOT_TASK_HEADER +
    '不得写入文件、读取其他会话或其凭据、对外发送信息或继续委派。按本轮任务指定的方式交付。'
)


def _failure(message, code=2):
    return TurnResult(error=message, exit_code=code)


def _reference(target):
    if not isinstance(target, dict) or set(target) != {'kind', 'id'}:
        raise RunnerError('没有有效的本轮 Bot 标识')
    kind, identifier = target['kind'], target['id']
    if kind == 'agent' and isinstance(identifier, str) and identifier in COLLABORATION_TARGETS:
        return kind, identifier
    if kind == 'role':
        return kind, validate_bot_role_id(identifier)
    raise RunnerError('本轮 Bot 标识不可用')


def _directory_identity(path):
    try:
        if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir():
            raise ValueError
        info = path.stat()
        return info.st_dev, info.st_ino
    except (OSError, RuntimeError, ValueError):
        raise RunnerError('本轮 Bot 的工作目录已变更或不可用') from None


def _binding(registry, workspace, cwd):
    identifier = workspace.get('id') if isinstance(workspace, dict) else workspace
    entry = registry.get(identifier)
    matched = registry.for_path(cwd)
    if not entry or not matched or matched['id'] != identifier or matched['path'] != entry['path']:
        raise RunnerError('本轮 Bot 的工作区已解绑或目录不属于该工作区')
    if isinstance(workspace, dict) and workspace.get('path') != entry['path']:
        raise RunnerError('本轮 Bot 的工作区绑定已变更')
    root = Path(entry['path'])
    if not cwd.is_relative_to(root):
        raise RunnerError('本轮 Bot 的工作目录超出已绑定的工作区')
    return entry, (_directory_identity(root), _directory_identity(cwd))


def _selection(registry, entry, cwd, owner, kind, identifier):
    if owner not in CALLERS:
        raise RunnerError('无法核对本轮主 Agent 的 Bot 映射')
    if kind == 'agent':
        return {'kind': 'execution'}, {'agent': identifier, 'model': None, 'effort': None, 'fast_mode': False}
    # 本机对话不继承 daemon 进程中其他任务的协作环境。
    settings, _ = effective_collaboration(entry, cwd, root=registry.root, env={}, registry=registry, legacy_routes=False)
    definition = bot_roles_for(settings or {}).get(identifier)
    if not definition:
        raise RunnerError('本轮所选 Bot 已移除')
    binding = configured_bot_bindings(settings or {'owners': {}}, owner).get(identifier)
    if not binding:
        raise RunnerError('当前主 Agent 尚未绑定本轮所选 Bot')
    return definition, binding


def _receipt(kind, identifier, actor, result):
    if not isinstance(result, TurnResult):
        result = _failure('Bot 未返回有效回执')
    code = result.exit_code if type(result.exit_code) is int else 2
    error = result.error if isinstance(result.error, str) else ('Bot 执行失败' if result.error else None)
    if not code and not error and (not isinstance(result.text, str) or not result.text.strip()
                                  or not isinstance(result.session_id, str) or not result.session_id.strip()):
        code, error = 2, 'Bot 未返回完整答复与会话 ID'
    if code or error:
        return dict(kind=kind, id=identifier, agent=actor, text='', session_id=None,
                    model_confirmed=None, effort_confirmed=None, exit_code=code or 2,
                    error=error or f'Bot 执行失败（退出码 {code}）')
    receipt = dict(kind=kind, id=identifier, agent=actor, text=result.text, session_id=result.session_id,
                   model_confirmed=result.model_confirmed if isinstance(result.model_confirmed, str) else None,
                   effort_confirmed=result.effort_confirmed if isinstance(result.effort_confirmed, str) else None,
                   exit_code=0, error=None)
    if isinstance(result.isolation, str) and result.isolation:
        receipt['isolation'] = result.isolation
    return receipt


def _run_local(runner, turn, stopped):
    done = Event()
    outcomes = []

    def observe(**event):
        if 'pid' in event and stopped():
            raise InterruptedError('Bot 启动期间本轮已停止')

    def work():
        try:
            outcomes.append(stopped() or runner.run(turn, observe))
        except Exception:
            outcomes.append(stopped() or _failure('本机 Bot 无法完成只读执行，请核对本机 Agent'))
        finally:
            try:
                runner.release_node(turn.node_id)
            finally:
                done.set()

    thread = Thread(target=work, name='direct-readonly-bot', daemon=True)
    thread.start()
    while not done.wait(_POLL_SECONDS):
        failure = stopped()
        if failure:
            try:
                runner.stop_node(turn.node_id)
            except OSError:
                pass
            if not done.wait(_STOP_SECONDS):
                # 关闭这次专用 runner，即使阻塞发生在 Popen 之前也不能再启动。
                try:
                    runner.stop()
                except OSError:
                    pass
                if not done.wait(2):
                    return _failure(f'{failure.error}，停止尚未确认', failure.exit_code)
            return failure
    return stopped() or (outcomes[0] if outcomes else _failure('本机 Bot 没有返回执行回执'))


def run_direct_bot(store, registry, workspace, cwd, owner, target, task_text, cancelled, *, home=None):
    """执行一个已明确选择的 Bot，返回可序列化回执，不接收模型或命令参数。"""
    kind = identifier = actor = None
    try:
        kind, identifier = _reference(target)
        if cancelled.is_set():
            return _receipt(kind, identifier, actor, _failure('本轮 Bot 已取消', 130))
        if not isinstance(task_text, str) or not task_text.strip():
            raise RunnerError('没有可交给 Bot 的本轮任务')
        cwd = Path(cwd)
        entry, identity = _binding(registry, workspace, cwd)
        definition, options = _selection(registry, entry, cwd, owner, kind, identifier)
        role = definition['kind']
        actor = options['agent']
        home = Path(home or Path.home())
        binary = agent_binary(actor, home)
        if not binary or not Path(binary).is_absolute():
            raise RunnerError('所选 Bot 在本机不可用')
        if Path(binary).resolve().is_relative_to(Path(entry['path'])):
            raise RunnerError('工作区内的可执行文件不能作为本机 Bot 启动入口')
        deadline = monotonic() + _TURN_SECONDS

        def stopped():
            if cancelled.is_set():
                return _failure('本轮 Bot 已取消', 130)
            if monotonic() >= deadline:
                return _failure('等待 Bot 答复超时，已停止本轮', 124)
            try:
                _, current = _binding(registry, entry, cwd)
                if current != identity:
                    return _failure('本轮 Bot 的工作目录已变更')
            except (OSError, RunnerError, ValueError):
                return _failure('本轮 Bot 的工作区已解绑或目录已变更')
            return None

        prompt = _INSTRUCTIONS + bot_default_prompt(definition) + '\n\n本轮任务\n' + task_text
        failure = stopped()
        if failure:
            return _receipt(kind, identifier, actor, failure)
        if actor == 'antigravity':
            result = request_foreground(lambda: CTClient(store.data_dir, registry.root), cwd=cwd,
                                        prompt=prompt, title='本机对话只读 Bot', role=role, sandbox='read_only',
                                        workspace=entry['id'], model=options.get('model'), effort=options.get('effort'),
                                        role_id=identifier if kind == 'role' else None, role_name=definition.get('name'),
                                        abort=lambda: stopped() is not None)
            result = stopped() or result
        else:
            runner = (DshRunner(binary, home=home) if actor == 'dsh' else
                      {'codex': CodexRunner, 'claude_code': ClaudeCodeRunner}[actor](binary))
            run_id = 'direct-partner-' + uuid4().hex
            tier = 'main' if role == 'peer' else 'execution'
            turn = AgentTurn(prompt, cwd, run_id, run_id, actor, tier, 'read_only',
                             {tier: {'instructions': _INSTRUCTIONS}}, store.data_dir,
                             'local',
                             session_id=runner.new_session() if actor == 'claude_code' else None,
                             independent=True, workspace_root=Path(entry['path']), registry_root=registry.root,
                             model=options.get('model'), effort=options.get('effort'),
                             fast_mode=actor == 'codex' and options.get('fast_mode') is True,
                             subagent_role=role, native_workspace=True)
            result = _run_local(runner, turn, stopped)
    except RunnerError as error:
        result = _failure(str(error) or '本轮 Bot 无法完成只读执行')
    except Exception:
        result = _failure('无法核对 Bot 环境或完成本轮只读执行')
    return _receipt(kind, identifier, actor, result)
