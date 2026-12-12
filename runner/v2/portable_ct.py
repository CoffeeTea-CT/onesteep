"""同步工作区中的一次性角色委派入口。"""
import argparse
import json
import os
from pathlib import Path
import sys
from tempfile import gettempdir

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runner import RunnerError
from runner.legacy_install import default_data_dir, normalize_environment
from runner.v2 import collab_cli
from runner.v2.workspace_files import protected
from runner.v2.workspace_scope_markers import has_workspace_marker


def _has_workspace_marker(directory):
    try:
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    try:
        return has_workspace_marker(descriptor)
    except OSError as exc:
        raise RunnerError(f'无法核对工作区边界标记，请检查目录或符号链接：{directory}') from exc
    finally:
        os.close(descriptor)


def _workspace(root, path):
    if not path.is_relative_to(root) or protected(path):
        raise RunnerError('请在同步工作区内运行协作入口')
    for directory in (path, *path.parents):
        if directory == root:
            return dict(id='.', path=str(root), name=root.name)
        if _has_workspace_marker(directory):
            return dict(id=directory.relative_to(root).as_posix(), path=str(directory),
                        name=directory.name)


class NativeWorkspace:
    def __init__(self, root, params):
        self.root = root
        origin = Path.cwd().resolve()
        self.entry = _workspace(root, origin)
        path = origin / (params.get('cwd') or origin).expanduser()
        self.cwd = path.resolve(strict=True)
        if (not self.cwd.is_dir() or not self._same_workspace(path, self.cwd)
                or params.get('workspace') not in (None, self.entry['id'])):
            raise RunnerError('委派目录须属于发起调用的工作区')
        bound = os.environ.get('STEEP_BOUND_WORKSPACE')
        if bound and not self.cwd.is_relative_to(Path(bound).resolve(strict=True)):
            raise RunnerError('委派目录须位于当前会话绑定的工作区内')
        for key in ('input_file', 'prompt_file', 'out'):
            if params.get(key):
                raw = self.cwd / params[key].expanduser()
                destination = raw.resolve()
                if raw.is_relative_to(root) or destination.is_relative_to(root):
                    allowed = self._same_workspace(raw.parent, destination.parent)
                else:
                    allowed = destination.is_relative_to(Path(gettempdir()).resolve())
                if protected(raw) or protected(destination) or not allowed:
                    raise RunnerError('本轮材料和输出须位于当前工作区或临时目录内')
                params[key] = destination

    def _same_workspace(self, supplied, resolved):
        lexical = Path(os.path.normpath(supplied))
        return (not protected(supplied) and _workspace(self.root, resolved) == self.entry
                and (not lexical.is_relative_to(self.root) or _workspace(self.root, lexical) == self.entry))

    def request_partner(self, _client_factory, *, cwd, prompt, role, sandbox, model, effort,
                        role_id, role_name, **_managed):
        from runner.v2.agy_partner_access import run_local_agy_partner

        if sandbox != 'read_only':
            raise RunnerError(collab_cli.ANTIGRAVITY_ACCESS_ERROR)
        return run_local_agy_partner(workspace_root=Path(self.entry['path']), cwd=cwd, prompt=prompt,
                                     role=role, model=model, effort=effort, role_id=role_id, role_name=role_name)


def main():
    parser = argparse.ArgumentParser(prog='steep', description='用当前 Mac 的 Agent 在同步工作区内协作')
    commands = parser.add_subparsers(dest='command', required=True)
    collab_cli.add_generic_commands(commands)
    collab_cli.add_commands(commands)
    params = vars(parser.parse_args())
    command = params.pop('command')
    try:
        normalize_environment()
        root = Path(os.environ.get('STEEP_WORKSPACE_ROOT') or Path.cwd()).expanduser().resolve()
        data_dir = default_data_dir()
        if (os.environ.get('STEEP_INDEPENDENT_PHASE') or
                (os.environ.get('STEEP_SUBAGENT_ROLE') and command in collab_cli.PRIVATE_SUBAGENT_COMMANDS)):
            raise RunnerError('搭档子进程禁止递归委派')
        if (params.get('tier') or any(os.environ.get(key) for key in
                ('STEEP_TASK_ID', 'STEEP_NODE_ID', 'RUNNER_TASK_ID', 'STEEP_COLLABORATION_SNAPSHOT'))
                or any(os.path.lexists(data_dir / name) for name in ('steep', 'ct', 'device.json', 'registered-workspaces.json'))):
            raise RunnerError('受管任务和已有本机登记须使用已安装的 OneSteep 入口')
        native = NativeWorkspace(root, params)
        if command == 'agents':
            print(json.dumps(collab_cli.capabilities(root, data_dir, params, native=native), ensure_ascii=False))
            return 0
        if command == 'delegate':
            if not (params['agent'] or params['role']):
                raise RunnerError('请用 --role 选择角色，或用 --agent 指定本地客户端')
            return collab_cli.run_generic_delegate(params, root, data_dir, None, native=native)
        return collab_cli.run(command, params, root, data_dir, None, native=native)
    except (OSError, ValueError, RuntimeError, RunnerError) as exc:
        print(json.dumps(dict(error=str(exc)), ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == '__main__':
    if sys.version_info < (3, 9):
        sys.exit('工作区协作入口需要 Python 3.9 或更新版本。')
    sys.exit(main())
