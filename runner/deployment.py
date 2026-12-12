"""代码安装与运行数据分离；无改动不轮换备份，保留一个上一版本。"""
import hashlib
import json
from pathlib import Path
import os
import plistlib
import shlex
import subprocess
import shutil
import tempfile
from contextlib import nullcontext

from .util import RunnerError, atomic, canonical, process_lock

MARKER = '.runner-code-manifest.json'
SERVICE_NAME = 'OneSteep 后台服务'
PREVIOUS_SERVICE_NAME = 'Steep 后台服务'


def hashes(root):
    root = Path(root)
    if any(p.is_symlink() for p in root.rglob('*')):
        raise RunnerError('代码副本中存在软链接，需核查后再部署')
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob('*')) if p.is_file() and not p.is_symlink()
            and '__pycache__' not in p.parts and p.suffix != '.pyc' and p.name not in {MARKER, '.DS_Store'}}


def install_code(source, destination, lock_held=False):
    source, destination = Path(source), Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    with (nullcontext() if lock_held else process_lock(destination / 'service.lock')):
        with tempfile.TemporaryDirectory(prefix='.runner-stage-', dir=destination) as temp:
            stage = Path(temp) / 'app'
            stage.mkdir()
            for folder in ('runner', 'ui'):
                shutil.copytree(source / folder, stage / folder, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            for filename in ('README.md', 'VERSION'):
                shutil.copy2(source / filename, stage / filename)
            desired = hashes(stage)
            current, previous = destination / 'app', destination / 'app-previous'
            if current.is_symlink() or previous.is_symlink():
                raise RunnerError('部署目录不能是软链接')
            if current.exists() and hashes(current) == desired:
                return {'changed': False, 'files': len(desired)}
            if previous.exists():
                marker = previous / MARKER
                if marker.is_file():
                    saved = json.loads(marker.read_text())
                    if saved.get('kind') != 'runner-code' or saved.get('files') != hashes(previous):
                        raise RunnerError('上一版本含未登记改动，保留现场，不自动清理')
                    shutil.rmtree(previous)  # 只清理由本安装器登记且未改动的旧代码。
                else:
                    legacy = destination / 'app-legacy-before-managed'
                    if legacy.exists():
                        raise RunnerError('已有未登记旧副本，需先核查；不继续积累备份')
                    previous.rename(legacy)
            atomic(stage / MARKER, canonical({'kind': 'runner-code', 'files': desired}).encode())
            if current.exists():
                # 首次接管旧安装时保留完整旧代码；不触及任何兄弟运行数据。
                if not (current / MARKER).exists():
                    atomic(current / MARKER, canonical({'kind': 'runner-code', 'files': hashes(current)}).encode())
                current.rename(previous)
            try:
                stage.rename(current)
            except BaseException:
                if previous.exists() and not current.exists():
                    previous.rename(current)
                raise
            return {'changed': True, 'files': len(desired), 'previous_retained': previous.exists()}


def launcher_paths(data, home):
    bin_dir = Path(home) / '.local/bin'
    return {bin_dir / name: data / name for name in ('steep', 'ct')}


def install_launchers(data, entry, home=None):
    from .legacy_install import legacy_data_dir

    home = Path(home) if home is not None else Path.home()
    links = launcher_paths(data, home)
    legacy_ct = legacy_data_dir(home) / 'ct'
    for link, target in links.items():
        if os.path.lexists(link) and not (link.is_symlink() and
                (link.resolve() == target.resolve() or (link.name == 'ct' and link.resolve() == legacy_ct.resolve()))):
            raise RunnerError(f'{link} 已被其他命令占用')
    script = f'#!/bin/sh\nexec {shlex.quote(str(entry))} steep "$@"\n'.encode()
    for link, target in links.items():
        if not target.is_file() or target.read_bytes() != script or target.is_symlink():
            atomic(target, script)
        target.chmod(0o700)
        link.parent.mkdir(parents=True, exist_ok=True)
        if link.is_symlink() and link.resolve() == target.resolve():
            continue
        if link.is_symlink():
            temporary = link.parent / ('.' + link.name + '-upgrade')
            try:
                temporary.symlink_to(target)
                temporary.replace(link)
            finally:
                if temporary.is_symlink() and temporary.readlink() == target:
                    temporary.unlink(missing_ok=True)
        else:
            link.symlink_to(target)


def service_spec(data, launcher):
    from .legacy_install import BUNDLE_ID

    home = Path.home()
    path_entries = [home / '.gemini/bin', home / '.gemini/antigravity/bin', home / '.local/bin',
                    '/opt/homebrew/bin', '/usr/local/bin', os.defpath, '/usr/sbin', '/sbin']
    environment = {'PATH': os.pathsep.join(map(str, path_entries)), 'STEEP_RUNNER_DATA_DIR': str(data)}
    if os.environ.get('STEEP_RUNNER_DRY_RUN_OUTBOX') == '1':
        environment['STEEP_RUNNER_DRY_RUN_OUTBOX'] = '1'
    log = str(data / 'daemon.log')
    return dict(Label=BUNDLE_ID, AssociatedBundleIdentifiers=[BUNDLE_ID],
                ProgramArguments=[str(launcher), 'serve', '--execute'],
                RunAtLoad=True, KeepAlive=True, ThrottleInterval=10, EnvironmentVariables=environment,
                StandardErrorPath=log, StandardOutPath=log, Umask=0o077)


def register_service(data, launcher):
    from .legacy_install import BUNDLE_ID

    plist = Path.home() / 'Library/LaunchAgents' / (BUNDLE_ID + '.plist')
    raw = plistlib.dumps(service_spec(data, launcher))
    old = plist.read_bytes() if plist.is_file() else None
    domain = f'gui/{os.getuid()}'
    service = domain + '/' + BUNDLE_ID
    command = ['/bin/launchctl']
    registered = subprocess.run(command + ['print', service], capture_output=True).returncode == 0
    if old != raw:
        if old:
            previous = plistlib.loads(old)
            prior = previous.get('ProgramArguments', [])
            # 兼容原有签名包登记的旧启动文件，保留同一个服务标识。
            allowed = tuple(f'.app/Contents/Resources/{name}'
                            for name in ('runner', PREVIOUS_SERVICE_NAME, SERVICE_NAME))
            if (previous.get('Label') != BUNDLE_ID or not isinstance(prior, list) or not prior
                    or not isinstance(prior[0], str) or not prior[0].endswith(allowed)):
                raise RunnerError('OneSteep 后台服务的登记信息不匹配，请检查安装位置')
        atomic(plist, raw)
        if registered:
            subprocess.run(command + ['bootout', service], check=True, capture_output=True)
            registered = False
    if not registered:
        subprocess.run(command + ['bootstrap', domain, str(plist)], check=True, capture_output=True)
