#!/usr/bin/env python3
"""构建含运行时的签名 App；不自动运行、不修改系统权限。"""
import argparse
from contextlib import contextmanager
import gzip
import json
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile
import platform
import hashlib
import shutil

from build_cloud import build as build_cloud
from event_sdk import compact_event_sdk
from runner.deployment import SERVICE_NAME
from runner.legacy_install import (BUNDLE_ID, LEGACY_APP_BUNDLE, PREVIOUS_APP_BUNDLE,
                                   default_data_dir, legacy_bundle_matches)

SOURCE = Path(__file__).resolve().parent
APP_NAME = 'OneSteep'
APP_BUNDLE = f'{APP_NAME}.app'
BUILD = Path.home() / 'Library/Caches' / APP_NAME / 'build.nosync'


def bundle_hash(app):
    return {str(p.relative_to(app)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(app.rglob('*')) if p.is_file() and p.name != '.DS_Store'}


def _installed_bundles(paths):
    """只接管已识别的安装，记录目录身份以防构建期间被替换。"""
    found = {}
    for app in paths:
        if app.is_symlink():
            raise RuntimeError(f'应用路径不能是软链接：{app}')
        if not app.exists():
            continue
        info = app / 'Contents/Info.plist'
        if not app.is_dir() or info.parent.is_symlink() or info.is_symlink() or not info.is_file():
            raise RuntimeError(f'应用路径或登记信息异常，停止替换：{app}')
        metadata = plistlib.loads(info.read_bytes())
        identity = metadata.get('CFBundleIdentifier') if isinstance(metadata, dict) else None
        if not (identity == BUNDLE_ID if app.name == APP_BUNDLE else legacy_bundle_matches(app, identity)):
            raise RuntimeError(f'应用身份不匹配，停止替换：{app}')
        stat = app.stat()
        found[app] = (stat.st_dev, stat.st_ino)
    return found


@contextmanager
def publish_bundle(destination, runtime_root=None, workspace=None, *, before_publish=None,
                   migrate_legacy=False, release_app=None):
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / APP_BUNDLE
    replaceable = [target]
    if migrate_legacy:
        replaceable.extend([destination / PREVIOUS_APP_BUNDLE, destination / LEGACY_APP_BUNDLE])
    installed = _installed_bundles(replaceable)

    def prepare_publish():
        if _installed_bundles(replaceable) != installed:
            raise RuntimeError('构建期间应用路径发生变化，请核对后重试')
        if before_publish:
            before_publish()

    marker = destination / '.steep-build.json'
    if marker.is_symlink():
        raise RuntimeError(f'安装记录不能是软链接：{marker}')
    if release_app is None:
        version = (SOURCE / 'VERSION').read_bytes()
        source_files = [SOURCE / name for name in ('build_app.py', 'build_cloud.py', 'portable_runtime.py', 'event_sdk.py', 'standalone.py',
                                                   'macos/RunnerApp.swift', 'macos/LocalFileMenu.swift', 'macos/AppIcon.icns',
                                                   'requirements.txt', 'README.md', 'LICENSE',
                                                   'THIRD_PARTY_NOTICES.txt', 'THIRD_PARTY_RUNTIME.txt')]
        source_files += [p for folder in ('runner', 'ui') for p in sorted((SOURCE / folder).rglob('*'))
                         if p.is_file() and '__pycache__' not in p.parts and p.suffix != '.pyc']
        stamp = hashlib.sha256(version + platform.machine().encode())
        for path in source_files:
            stamp.update(str(path.relative_to(SOURCE)).encode())
            stamp.update(path.read_bytes())
        signature = stamp.hexdigest()
    else:
        release_files = json.dumps(bundle_hash(release_app), sort_keys=True).encode()
        signature = 'release:' + hashlib.sha256(release_files).hexdigest()
    # 旧包尚在时，即使新包与安装记录一致，也必须走迁移事务。
    if marker.is_file() and set(installed) == {target}:
        try:
            known = json.loads(marker.read_text())
        except (OSError, ValueError):
            known = {}
        if known.get('source') == signature and known.get('files') == bundle_hash(target):
            if subprocess.run(['codesign', '--verify', '--deep', '--strict', str(target)], capture_output=True).returncode == 0:
                prepare_publish()
                yield target
                return
    with tempfile.TemporaryDirectory(prefix='.runner-build-', suffix='.nosync', dir=destination) as temp:
        temporary = Path(temp)
        if release_app is None:
            staged = _build(temporary, runtime_root, workspace, version.decode().strip())
        else:
            staged = temporary / APP_BUNDLE
            subprocess.run(['/usr/bin/ditto', '--norsrc', str(release_app), str(staged)], check=True)
            subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(staged)], check=True)
        receipt = temporary / 'build.json'
        receipt.write_text(json.dumps({'source': signature, 'files': bundle_hash(staged)}))
        prepare_publish()
        backup = temporary / 'previous'
        backup.mkdir()
        moved = []
        published = False
        try:
            if _installed_bundles(replaceable) != installed:
                raise RuntimeError('切换期间应用路径发生变化，请核对后重试')
            for app in installed:
                app.rename(backup / app.name)
                moved.append(app)
            staged.rename(target)
            published = True
            yield target
            os.replace(receipt, marker)
        except BaseException:
            if published:
                target.rename(temporary / 'failed.app')
            for app in reversed(moved):
                (backup / app.name).rename(app)
            raise


def build(destination, runtime_root, workspace=None):
    with publish_bundle(destination, runtime_root, workspace) as target:
        return target


def _build(destination, runtime_root, workspace, version):
    app = destination / APP_BUNDLE
    contents = app / 'Contents'
    binary = contents / 'MacOS' / APP_NAME
    resources = contents / 'Resources'
    binary.parent.mkdir(parents=True, exist_ok=True)
    resources.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='runner-swift-', suffix='.nosync') as cache:
        arch = 'arm64' if platform.machine() == 'arm64' else 'x86_64'
        main = Path(cache) / 'main.swift'
        shutil.copyfile(SOURCE / 'macos/RunnerApp.swift', main)
        subprocess.run(['swiftc', '-Osize', '-swift-version', '5', '-target', arch + '-apple-macosx13.0', '-module-cache-path', cache,
                        '-framework', 'Cocoa', '-framework', 'ServiceManagement', str(main),
                        str(SOURCE / 'macos/LocalFileMenu.swift'), '-o', str(binary)], check=True)
    shutil.copyfile(SOURCE / 'macos/AppIcon.icns', resources / 'AppIcon.icns')
    info = {'CFBundleName': APP_NAME, 'CFBundleDisplayName': APP_NAME,
            'SteepServiceExecutable': SERVICE_NAME,
            'CFBundleIdentifier': BUNDLE_ID, 'CFBundleExecutable': APP_NAME,
            'CFBundlePackageType': 'APPL', 'CFBundleVersion': version, 'CFBundleShortVersionString': version, 'CFBundleIconFile': 'AppIcon',
            'LSUIElement': False, 'NSHighResolutionCapable': True, 'LSMinimumSystemVersion': '13.0',
            'CFBundleURLTypes': [{'CFBundleURLName': BUNDLE_ID + '.chat',
                                  'CFBundleURLSchemes': ['steep'], 'CFBundleTypeRole': 'Viewer'}],
            'NSAppTransportSecurity': {'NSAllowsLocalNetworking': True}}
    (contents / 'Info.plist').write_bytes(plistlib.dumps(info))
    runtime = Path(runtime_root)
    python = runtime if runtime.is_file() else runtime / 'runtime/bin/python'
    subprocess.run([str(python), '-I', '-B',
                    str(SOURCE / 'portable_runtime.py'), str(resources)], check=True)
    compact_event_sdk(resources / 'python/lark-sdk.zip')
    build_cloud(resources)
    (resources / 'cloud-helper.sha256').unlink()
    ui = resources / 'runtime/ui'
    subprocess.run(['sips', '-z', '64', '64', str(SOURCE / 'ui/app-icon.png'),
                    '--out', str(ui / 'app-icon.png')], check=True, capture_output=True)
    editor = ui / 'vendor-editor.js'
    editor.with_suffix('.js.gz').write_bytes(gzip.compress(editor.read_bytes(), compresslevel=9, mtime=0))
    editor.unlink()
    (resources / 'launch-config.json').write_text(json.dumps({'mode': 'portable'}))
    subprocess.run(['codesign', '--force', '--deep', '--sign', '-', str(app)], check=True, capture_output=True)
    # 在 APFS 安装盘上使用系统透明压缩。普通 ZIP 分发仍读取各文件的完整内容。
    packed = destination / 'compressed' / app.name
    copy = subprocess.run(['/usr/bin/ditto', '--hfsCompression', '--noclone', str(app), str(packed)],
                          capture_output=True)
    if copy.returncode == 0 and subprocess.run(
            ['codesign', '--verify', '--deep', '--strict', str(packed)], capture_output=True).returncode == 0:
        app = packed
        resources = app / 'Contents/Resources'
    else:
        subprocess.run(['codesign', '--verify', '--deep', '--strict', str(app)], check=True)
    receipt = json.loads(subprocess.check_output([str(resources / SERVICE_NAME), 'runtime-info'], text=True))
    if (receipt['version'] != version or Path(receipt['python']).resolve() != (resources / 'python/bin/python3.12').resolve()
            or Path(receipt['code']).resolve() != (resources / 'runtime').resolve()):
        raise RuntimeError('包内运行时校验失败')
    return app


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=BUILD)
    parser.add_argument('--runtime-root', type=Path, default=default_data_dir())
    parser.add_argument('--workspace', type=Path, default=SOURCE.parent)
    args = parser.parse_args()
    print(build(args.output, args.runtime_root, args.workspace))
