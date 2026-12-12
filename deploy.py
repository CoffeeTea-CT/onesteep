#!/usr/bin/env python3
"""Build and install the signed standalone App and its command launchers."""
import argparse
from contextlib import ExitStack, nullcontext
import json
import plistlib
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import time
from tempfile import TemporaryDirectory
from http.client import RemoteDisconnected
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from build_app import APP_BUNDLE, publish_bundle
from package_app import RELEASE, staged_release
from runner.auth import owner_token
from runner.deployment import PREVIOUS_SERVICE_NAME, SERVICE_NAME, install_launchers, launcher_paths, service_spec
from runner.legacy_install import (BUNDLE_ID, PREVIOUS_APP_BUNDLE, default_data_dir,
                                   migrate_legacy_install, stop_legacy_service)
from runner.util import RunnerError, atomic, process_lock

SOURCE = Path(__file__).resolve().parent
DEST = default_data_dir()
APP = Path.home() / 'Applications' / APP_BUNDLE
LABEL = BUNDLE_ID
PLIST = Path.home() / 'Library/LaunchAgents' / (LABEL + '.plist')
DOMAIN = f'gui/{os.getuid()}'
SERVICE = f'{DOMAIN}/{LABEL}'
OPENER = build_opener(ProxyHandler({}))


def main():
    p = argparse.ArgumentParser()
    p.add_argument('action', choices=['plan', 'install', 'status', 'enable-service'])
    p.add_argument('--prefer-release', action='store_true', help='优先安装 release/LATEST 指向的签名包')
    p.add_argument('--dry-run', action='store_true', help='校验并显示安装来源，不修改本机安装')
    a = p.parse_args()
    if a.action != 'install' and (a.prefer_release or a.dry_run):
        p.error('--prefer-release 和 --dry-run 仅用于 install')
    plan = {'source': str(SOURCE), 'destination': str(DEST),
            'creates_service': True, 'registers_device': True, 'changes_other_tools': False,
            'runtime': str(bundle_resources() / 'python/bin/python3.12'), 'uv': shutil.which('uv')}
    if a.action in {'plan', 'status'}:
        plan.update(installation_status())
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return
    if a.action == 'enable-service':
        enable_service()
        return
    release = staged_release(RELEASE) if a.prefer_release else nullcontext()
    with release as app:
        if a.dry_run:
            version_file = app / 'Contents/Resources/runtime/VERSION' if app else SOURCE / 'VERSION'
            print(json.dumps({'source': 'release' if app else 'source',
                              'version': version_file.read_text().strip(), 'destination': str(APP)}))
            return
        install_runtime(plan, release_app=app)


def bundle_resources(app=None):
    return (app or APP) / 'Contents/Resources'


def installation_status():
    # 状态检查也能识别升级前的安装。安装目标始终是新路径。
    prior = APP.with_name(PREVIOUS_APP_BUNDLE)
    app = prior if not os.path.lexists(APP) and prior.is_dir() and not prior.is_symlink() else APP
    resources = bundle_resources(app)
    expected_service = PREVIOUS_SERVICE_NAME if app == prior else SERVICE_NAME
    result = dict(app=str(app), installed=False, bundle_version=None, service_name=expected_service,
                  launcher=str(resources / expected_service),
                  service_launcher=None, code=str(resources / 'runtime'), live_runtime=None)
    try:
        info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
        version = (resources / 'runtime/VERSION').read_text().strip()
        # 仍能识别升级前的安装，新的签名包必须使用已登记的启动文件。
        entry = resources / (expected_service if 'SteepServiceExecutable' in info else 'runner')
        result.update(bundle_version=version, launcher=str(entry), installed=(info.get('CFBundleIdentifier') == LABEL
                      and info.get('SteepServiceExecutable', expected_service) == expected_service
                      and version == info.get('CFBundleVersion') and entry.is_file() and os.access(entry, os.X_OK)
                      and (resources / 'python/bin/python3.12').is_file()))
    except (OSError, ValueError, plistlib.InvalidFileException):
        pass
    try:
        arguments = plistlib.loads(PLIST.read_bytes()).get('ProgramArguments', [])
        result['service_launcher'] = arguments[0] if arguments else None
    except (OSError, ValueError, plistlib.InvalidFileException):
        pass
    if result['installed'] and (DEST / 'device.json').is_file():
        try:
            runtime = local_api('/api/v2/state').get('runtime')
            if runtime:
                result['live_runtime'] = runtime
        except (OSError, URLError, ValueError, KeyError):
            pass
    return result


def launchctl(*args, check=True):
    return subprocess.run(['/bin/launchctl', *args], check=check, capture_output=True, text=True)


def service_loaded():
    return launchctl('print', SERVICE, check=False).returncode == 0


def local_api(path, *, csrf=None):
    device = json.loads((DEST / 'device.json').read_text())
    request = Request('http://127.0.0.1:8769' + path)
    request.add_header('Authorization', 'Bearer ' + owner_token(device))
    request.add_header('X-Runner-CLI', '1')
    if csrf is not None:
        request.data = b'{}'
        request.add_header('X-Runner-CSRF', csrf)
        request.add_header('Content-Type', 'application/json')
    with OPENER.open(request, timeout=2) as response:
        return json.load(response)


def stop_runner():
    if not DEST.exists():
        return
    # 只关闭能够证明同一设备身份的旧 Runner，不按端口杀进程。
    if (DEST / 'device.json').is_file():
        try:
            session = local_api('/api/session')
        except HTTPError:
            if not service_loaded():
                raise RunnerError('无法确认端口 8769 上的服务是否为本机的 OneSteep 后台服务')
        except URLError as exc:
            if not isinstance(exc.reason, (ConnectionRefusedError, ConnectionResetError, TimeoutError)):
                raise
        except (RemoteDisconnected, TimeoutError):
            pass
        else:
            device_id = json.loads((DEST / 'device.json').read_text())['id']
            if session.get('device_id') != device_id or not session.get('csrf'):
                raise RunnerError('端口 8769 上的 OneSteep 后台服务与当前设备不匹配')
            try:
                local_api('/api/shutdown', csrf=session['csrf'])
            except (RemoteDisconnected, ConnectionResetError, TimeoutError):
                pass
    if service_loaded():
        launchctl('bootout', SERVICE)
    until = time.monotonic() + 25
    while True:
        try:
            with process_lock(DEST / 'service.lock'):
                return
        except RunnerError:
            if time.monotonic() >= until:
                raise
            time.sleep(0.25)


def write_service_plist():
    atomic(PLIST, plistlib.dumps(service_spec(DEST, bundle_resources() / SERVICE_NAME)))


def enable_service(*, restart=True, verify_bundle=True):
    if not (DEST / 'device.json').is_file():
        raise RunnerError('请先打开 OneSteep 注册本机设备')
    if not PLIST.is_file():
        raise RunnerError('请先执行 deploy.py install 生成 LaunchAgent')
    if verify_bundle:
        installed = installation_status()
        if (not installed['installed'] or installed['app'] != str(APP)
                or installed['launcher'] != installed['service_launcher']):
            raise RunnerError('LaunchAgent 入口与签名 App 不一致，请重新部署')
        signature = subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(APP)],
                                   check=False, capture_output=True)
        if signature.returncode:
            raise RunnerError('App 签名校验失败，请重新部署')
    if restart:
        stop_runner()
    launchctl('bootout', SERVICE, check=False)
    launchctl('bootstrap', DOMAIN, str(PLIST))
    kick = launchctl('kickstart', '-k', SERVICE, check=False)
    until = time.monotonic() + 25
    while time.monotonic() < until:
        try:
            state = local_api('/api/v2/state')
            if state['service_ready'] and state['schema_version'] == 2:
                if verify_bundle:
                    runtime = state.get('runtime') or {}
                    resources = bundle_resources()
                    if (runtime.get('version') != installed['bundle_version']
                            or Path(runtime.get('python') or '/').resolve() != (resources / 'python/bin/python3.12').resolve()
                            or Path(runtime.get('code') or '/').resolve() != (resources / 'runtime').resolve()):
                        raise RunnerError('在线后台使用的解释器、代码或版本与签名 App 不一致')
                result = {'service_name': SERVICE_NAME, 'service_ready': True, 'label': LABEL, 'task_count': len(state['tasks']),
                          'runtime': state.get('runtime')}
                if kick.returncode:
                    result['kickstart_error'] = kick.stderr.strip()
                print(json.dumps(result, ensure_ascii=False))
                return
        except (URLError, OSError, ValueError, KeyError):
            pass
        time.sleep(0.25)
    raise RunnerError(f'LaunchAgent 未能在 25 秒内就绪，请查看 {DEST / "daemon.log"}')


def _stage_python(uv, runtime):
    subprocess.run([uv, 'venv', '--python', '3.12', str(runtime)], check=True)
    python = runtime / 'bin/python'
    install = [uv, 'pip', 'install', '--python', str(python), '-r', str(SOURCE / 'requirements.txt')]
    cached = subprocess.run([*install, '--offline'], check=False, capture_output=True)
    if cached.returncode:
        subprocess.run(install, check=True)
    return python


def _restore_controls(values):
    for path, old in values.items():
        if old is None:
            path.unlink(missing_ok=True)
        else:
            raw, mode = old
            atomic(path, raw)
            path.chmod(mode)


def _control_values():
    controls = {}
    for path in [*(DEST / name for name in ('runner', 'steep', 'ct', 'VERSION')), PLIST]:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise RunnerError(f'部署控制文件必须是普通文件：{path}')
        controls[path] = (path.read_bytes(), path.stat().st_mode & 0o777) if path.is_file() else None
    return controls


def _write_controls():
    launcher = DEST / 'runner'
    entry = bundle_resources() / SERVICE_NAME
    atomic(launcher, ('#!/bin/sh\nexec ' + shlex.quote(str(entry)) + ' "$@"\n').encode())
    launcher.chmod(0o700)
    install_launchers(DEST, entry)
    write_service_plist()
    atomic(DEST / 'VERSION', (bundle_resources() / 'runtime/VERSION').read_bytes())


def _save_links():
    return {path: path.readlink() if path.is_symlink() else None for path in launcher_paths(DEST, Path.home())}


def _restore_links(old_links):
    for path, installed in launcher_paths(DEST, Path.home()).items():
        if path.is_symlink() and path.readlink() == installed:
            path.unlink()
            if old_links[path] is not None:
                path.symlink_to(old_links[path])


def install_runtime(plan, *, release_app=None):
    if release_app is None:
        if not plan['uv']:
            raise RunnerError('缺少 uv，请先安装 uv')
        if not shutil.which('swiftc'):
            raise RunnerError('本机缺少 Swift 构建工具，签名 App 尚未构建')
    DEST.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    APP.parent.mkdir(parents=True, exist_ok=True)
    controls = old_links = None
    was_loaded = False
    legacy_loaded = False
    with process_lock(DEST.parent / '.install.lock'), ExitStack() as legacy:
        def quiesce():
            nonlocal controls, old_links, was_loaded, legacy_loaded
            legacy_loaded = legacy.enter_context(stop_legacy_service(DEST))
            migrate_legacy_install(DEST)
            controls = _control_values()
            old_links = _save_links()
            was_loaded = service_loaded()
            if was_loaded:
                stop_runner()

        try:
            with ExitStack() as stack:
                python = None
                if release_app is None:
                    temporary = stack.enter_context(TemporaryDirectory(
                        prefix='steep-build-dependencies-', suffix='.nosync'))
                    python = _stage_python(plan['uv'], Path(temporary) / '.venv.nosync')
                with publish_bundle(APP.parent, python, before_publish=quiesce, migrate_legacy=True,
                                    release_app=release_app):
                    if not (DEST / 'device.json').is_file():
                        subprocess.run([str(bundle_resources() / SERVICE_NAME), 'initialize-local'],
                                       env={**os.environ, 'STEEP_RUNNER_DATA_DIR': str(DEST)}, check=True, capture_output=True)
                    with process_lock(DEST / 'service.lock'):
                        _write_controls()
                    if was_loaded or legacy_loaded:
                        enable_service(restart=False)
        except BaseException:
            if controls is not None:
                if service_loaded():
                    stop_runner()
                _restore_controls(controls)
                _restore_links(old_links)
                if was_loaded and PLIST.is_file():
                    enable_service(restart=False, verify_bundle=False)
            raise

    status = installation_status()
    commands = {link.name: str(link) for link in launcher_paths(DEST, Path.home())}
    print(json.dumps(dict(status, version=status['bundle_version'], registered=(DEST / 'device.json').is_file(),
                          service_started=bool(was_loaded or legacy_loaded), **commands,
                          launch_agent=str(PLIST)), ensure_ascii=False))


if __name__ == '__main__':
    try:
        main()
    except (RunnerError, RuntimeError, OSError, ValueError, plistlib.InvalidFileException,
            subprocess.CalledProcessError) as exc:
        raise SystemExit(exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else str(exc))
