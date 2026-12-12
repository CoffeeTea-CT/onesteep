"""在临时 HOME 和真实回环 Runner 上运行工作区 WKWebView 验收。"""
import argparse
from base64 import b64decode
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace


APP = Path(__file__).resolve().parents[1]


def serve(root, data):
    from runner.server import App
    from runner.store import Store
    from runner.sync import device_identity

    store = Store(data, device_identity(data, '隔离 WKWebView 工作区验收'), root)
    app = App(store, None, SimpleNamespace(executable=None, stop=lambda: None), APP / 'ui')
    # 工作区管理走真实 Runner。验收进程禁用无关的同步、执行与飞书入口。
    app.background = lambda execute: None
    app.execution_loop = lambda: None
    app.start_feishu_v2 = lambda: None

    try:
        print(json.dumps({'ticket': app.auth.ticket(), 'owner': app.auth.owner}), flush=True)
        app.serve(port=0, execute=False)
    finally:
        store.db.close()


@contextmanager
def service(sandbox, root, data, env):
    entry = sandbox / 'app/tests/wk_workspace_e2e.py'
    # 两次独立进程共享验收数据目录，模拟退出及重新打开 App。
    with subprocess.Popen([sys.executable, '-B', str(entry), '--serve', str(root), str(data)],
                          cwd=sandbox, env=env, stdout=subprocess.PIPE, bufsize=0) as child:
        try:
            metadata = {}
            for _ in range(2):
                if not select.select([child.stdout], [], [], 12)[0]:
                    raise RuntimeError('隔离 Runner 启动超时')
                line = child.stdout.readline()
                if not line:
                    raise RuntimeError('隔离 Runner 在启动时已退出')
                metadata.update(json.loads(line))
            if not {'ticket', 'owner', 'url'} <= metadata.keys():
                raise RuntimeError('隔离 Runner 未返回验收入口')
            yield metadata
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


def selection(records, directory):
    return next(item for item in records if Path(item['path']) == directory)


def legacy_fixture(root):
    route = root / LEGACY_ROUTING_PATH
    route.parent.mkdir(parents=True)
    route.write_text('''accounts: {work: pm, personal: {creative}}
workspaces:
  pm: {directory: Primary-Project, default_workflow: workflow.yaml}
  {creative}: {directory: Creative-Project, default_workflow: workflow.yaml}
  other: {directory: Secondary-Project, default_workflow: workflow.yaml}
  core: {directory: ".", default_workflow: workflow.yaml}
cross_account: {allow_auto_route: false}
''', encoding='utf-8')
    scopes = {'pm': 'Primary-Project', LEGACY_CREATIVE_WORKSPACE_ID: 'Creative-Project', 'other': 'Secondary-Project', 'core': '.'}
    for key, name in scopes.items():
        directory = root / name
        directory.mkdir(exist_ok=True)
        (directory / 'workflow.yaml').write_text(
            f'id: fixture.{key}\nowner:\n  default: codex\n  allowed: [codex, claude_code, dsh]\n',
            encoding='utf-8')
    codex = dict(agent='codex', model='gpt-6.2-sol', effort='medium', fast_mode=False)
    claude = dict(agent='claude_code', model='non-devin/deepseek-v4-pro', effort='high', fast_mode=False)
    matrix = dict(schema=1, daily_memory={key: codex[key] for key in ('agent', 'model', 'effort')}, workspaces={
        key: {'default_owner': codex, 'owners': {
            agent: dict(execution=codex, **({'peer': claude} if key == 'pm' else {}))
            for agent in ('codex', 'claude_code', 'dsh', 'antigravity')}}
        for key in ('pm', LEGACY_CREATIVE_WORKSPACE_ID, 'other')})
    location = root / '.agent/profile/collaboration-matrix.json'
    location.parent.mkdir()
    location.write_text(json.dumps(matrix, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return location, matrix


def acceptance(output):
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='steep-workspace-e2e-') as temporary:
        sandbox = Path(temporary).resolve()
        paths = {name: sandbox / name for name in ('home', 'tmp', 'codex', 'dsh', 'swift-cache', 'app', 'projects')}
        for directory in paths.values():
            directory.mkdir()
        env = {**os.environ, 'HOME': str(paths['home']), 'TMPDIR': str(paths['tmp']),
               'CODEX_HOME': str(paths['codex']), 'DSH_HOME': str(paths['dsh']), 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'}
        env['PYTHONPATH'] = os.pathsep.join(filter(None, (str(paths['app']), os.environ.get('PYTHONPATH'))))
        for directory in ('runner', 'ui'):
            shutil.copytree(APP / directory, paths['app'] / directory, ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copyfile(APP / 'VERSION', paths['app'] / 'VERSION')
        testdir = paths['app'] / 'tests'
        testdir.mkdir()
        for file in ('wk_workspace_e2e.py', 'wk_workspace_e2e.swift'):
            shutil.copyfile(APP / 'tests' / file, testdir / file)
        executable = sandbox / 'wk-workspaces'
        subprocess.run(['/usr/bin/swiftc', '-module-cache-path', str(paths['swift-cache']),
                        str(testdir / 'wk_workspace_e2e.swift'), '-o', str(executable)],
                       cwd=sandbox, env=env, check=True)

        root = sandbox / 'Steep 工作区验收'
        matrix_path, initial_matrix = legacy_fixture(root)
        pm_note = root / 'Primary-Project' / '验收.md'
        pm_note.write_text('PM 目录原文', encoding='utf-8')
        existing = paths['projects'] / '已有验收项目'
        existing.mkdir()
        local_path = existing / '.steep/collaboration.json'
        local_path.parent.mkdir()
        local_initial = {'version': 1, 'default_owner': 'dsh', 'owners': {},
                         'partner_roles': {'audit': {'name': '资料校验', 'kind': 'execution'}},
                         'role_defaults': {'audit': {'agent': 'dsh', 'trigger': '任务书明确后执行'}}}
        local_path.write_text(json.dumps(local_initial, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        note = existing / '保留.md'
        note.write_text('已有目录原文', encoding='utf-8')
        rules = existing / 'AGENTS.md'
        original_rules = b'# Fixture rules\n\nExisting project instructions.\n'
        rules.write_bytes(original_rules)
        created = paths['projects'] / '新建验收项目'
        settings_created = paths['projects'] / '设置新增项目'
        forbidden = paths['projects'] / '普通网页不可绑定'
        data = sandbox / 'runner-state'
        fixture = dict(output=str(output), existing=str(existing), created=str(created),
                       forbidden=str(forbidden), pm=str(root / 'Primary-Project'), settingsCreated=str(settings_created))

        def run(phase):
            with service(sandbox, root, data, env) as address:
                subprocess.run([str(executable)], cwd=sandbox, env=env,
                               input=json.dumps(dict(fixture, **address, phase=phase)),
                               text=True, check=True, timeout=45)
            return json.loads((data / 'registered-workspaces.json').read_text(encoding='utf-8'))['workspaces']

        disk = run('change')
        assert created.is_dir() and not list(created.iterdir()), '新建的目录必须是真实空目录'
        assert note.read_text(encoding='utf-8') == '已有目录原文', '解绑改动了原项目'
        assert pm_note.read_text(encoding='utf-8') == 'PM 目录原文', '移除预设改动了 PM 文件'
        assert not forbidden.exists(), '网页凭据越权创建了目录'
        assert selection(disk, root / 'Primary-Project')['active'] is False, 'PM 解绑状态没有持久化'
        original = selection(disk, existing)
        project = selection(disk, created)
        assert original['active'] and project['active'], '新工作区没有持久登记'
        fixture.update(existingID=original['id'], createdID=project['id'])
        reopened = run('restart')
        assert selection(reopened, root / 'Primary-Project')['active'] is True, 'PM 重绑没有持久化'
        assert selection(reopened, existing)['id'] == original['id'], '重启改变了已有项目 ID'
        assert selection(reopened, created)['id'] == project['id'], '重启改变了新建项目 ID'
        print('实际目录、保留文件、注册状态和进程重启验证通过。', flush=True)
        retained_yaml = {path: path.read_bytes() for path in [
            root / 'workflow.yaml', root / 'Creative-Project/workflow.yaml', root / 'Secondary-Project/workflow.yaml',
        ]}
        after_settings = run('settings')
        assert settings_created.is_dir() and not list(settings_created.iterdir()), '设置中新建目录未保留在磁盘'
        assert selection(after_settings, settings_created)['active'] is False, '设置中的移除没有保存'
        roles_path = root / '.agent/profile/roles.json'
        roles = json.loads(roles_path.read_text(encoding='utf-8'))['roles']
        avatar = roles['ui'].pop('avatar')
        assert avatar.startswith('data:image/png;base64,')
        raster = b64decode(avatar.split(',')[1], validate=True)
        assert raster[:8] == b'\x89PNG\r\n\x1a\n' and len(raster) <= 32768
        assert int.from_bytes(raster[16:20]) == int.from_bytes(raster[20:24]) == 96
        assert roles['ui']['name'] == '资料核对搭档' and roles['ui']['purpose'] == '关注界面交互'
        assert roles['ui']['agent'] == 'dsh' and roles['audit']['agent'] == 'dsh'
        assert roles['peer']['agent'] == roles['execution']['agent'] == 'antigravity'
        assert all(path.read_bytes() == expected for path, expected in retained_yaml.items()), '其他目录的工作流被改动'
        run('settings-reopen')
        assert 'ui' not in json.loads(roles_path.read_text(encoding='utf-8'))['roles']
        assert json.loads(matrix_path.read_text(encoding='utf-8')) == initial_matrix, '旧矩阵被全局角色设置改写'
        assert json.loads(local_path.read_text(encoding='utf-8')) == local_initial, '原有项目配置被全局角色设置改写'
        assert rules.read_bytes() == original_rules, '搭档操作改动了原目录规则'
        print('设置端到端通过，包含自定义搭档新建、放弃、改名、重开和移除。原有角色及目录规则保持原样。', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, help='本机验收截图目录')
    parser.add_argument('--serve', type=Path, nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve:
        serve(*args.serve)
    elif args.output:
        acceptance(args.output.resolve())
    else:
        parser.error('需要 --output 验收截图目录')
