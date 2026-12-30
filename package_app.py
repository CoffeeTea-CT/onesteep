"""将当前版本的签名 App 打包为跨 Mac 安装所用的发布文件。"""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import re
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from build_app import APP_BUNDLE, APP_NAME, SOURCE
from runner.deployment import SERVICE_NAME
from runner.legacy_install import BUNDLE_ID
from runner.util import process_lock

RELEASE = SOURCE / 'release'
VERSION_PATTERN = r'[0-9]+\.[0-9]+\.[0-9]+'


def version_parts(version):
    if not re.fullmatch(VERSION_PATTERN, version):
        raise ValueError(f'{APP_NAME} 版本格式无效：{version}')
    return tuple(map(int, version.split('.')))


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def verify_app(app, version):
    info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
    resources = app / 'Contents/Resources'
    binary = app / 'Contents/MacOS' / APP_NAME
    if (app.name != APP_BUNDLE or app.is_symlink() or info.get('CFBundleIdentifier') != BUNDLE_ID
            or any(info.get(key) != APP_NAME for key in ('CFBundleName', 'CFBundleDisplayName', 'CFBundleExecutable'))
            or not binary.is_file() or binary.is_symlink() or not os.access(binary, os.X_OK)
            or not any('steep' in entry.get('CFBundleURLSchemes', []) for entry in info.get('CFBundleURLTypes', []))
            or json.loads((resources / 'launch-config.json').read_bytes()) != {'mode': 'portable'}
            or not (resources / 'python/bin/python3.12').is_file()):
        raise ValueError(f'请选择内置运行时的 {APP_NAME} App')
    if (info.get('CFBundleShortVersionString') != version or info.get('CFBundleVersion') != version
            or (resources / 'runtime/VERSION').read_text().strip() != version):
        raise ValueError(f'App 版本与预期的 {version} 不一致')
    for plugin in ('dsh_native_steer_plugin.mjs', 'dsh_rename_plugin.mjs'):
        if not (resources / 'runtime/runner/v2' / plugin).is_file():
            raise ValueError(f'{APP_NAME} App 缺少 DeepSeek Harness 插件 {plugin}')
    launcher = resources / SERVICE_NAME
    if (info.get('SteepServiceExecutable') != SERVICE_NAME or not launcher.is_file()
            or launcher.is_symlink() or not os.access(launcher, os.X_OK)):
        raise ValueError(f'{SERVICE_NAME}启动文件缺失或不可执行')
    subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(app)], check=True)


def package(app, directory):
    app = app.resolve(strict=True)
    directory = directory.resolve()
    version = (SOURCE / 'VERSION').read_text().strip()
    version_parts(version)
    verify_app(app, version)
    if any(path.is_symlink() for path in app.rglob('*')):
        raise ValueError('App 内含未预期的符号链接')
    directory.mkdir(parents=True, exist_ok=True)
    scratch = directory.parent / 'build.nosync'
    scratch.mkdir(parents=True, exist_ok=True)
    archive = directory / f'{APP_NAME}-{version}.zip'
    with process_lock(scratch / '.steep-release.lock'), TemporaryDirectory(
            prefix='steep-package-', suffix='.nosync', dir=scratch) as temporary:
        stage = Path(temporary)
        path = stage / archive.name
        subprocess.run(['/usr/bin/ditto', '-c', '-k', '--keepParent', str(app), str(path)], check=True)
        with TemporaryDirectory(prefix='steep-verify-', suffix='.nosync') as verification:
            extract_app(path, Path(verification), version)
        latest = stage / 'LATEST'
        latest.write_text(f'{version} {sha256(path)}\n')
        os.replace(path, archive)
        os.replace(latest, directory / latest.name)
    return archive


def extract_app(archive, directory, version):
    try:
        with ZipFile(archive) as bundle:
            for member in bundle.infolist():
                path = PurePosixPath(member.filename)
                if (not path.parts or path.parts[0] not in {APP_BUNDLE, '__MACOSX'}
                        or '..' in path.parts or stat.S_ISLNK(member.external_attr >> 16)):
                    raise ValueError(f'{APP_NAME} 发布包包含意外的归档路径或符号链接')
    except BadZipFile as exc:
        raise ValueError(f'{APP_NAME} 发布包不是有效的 ZIP') from exc
    subprocess.run(['/usr/bin/ditto', '-x', '-k', str(archive), str(directory)], check=True)
    app = directory / APP_BUNDLE
    verify_app(app, version)
    return app


@contextmanager
def staged_release(directory):
    required = (SOURCE / 'VERSION').read_text().strip()
    try:
        version, digest = (directory / 'LATEST').read_text().split()
    except FileNotFoundError:
        yield None
        return
    except ValueError as exc:
        raise ValueError('release/LATEST 格式错误，应包含版本和 SHA-256') from exc
    if version_parts(version) < version_parts(required):
        yield None
        return
    if not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise ValueError('release/LATEST 的 SHA-256 格式错误')
    archive = directory / f'{APP_NAME}-{version}.zip'
    with TemporaryDirectory(prefix='steep-release-', suffix='.nosync') as temporary:
        copy = Path(temporary) / archive.name
        try:
            shutil.copyfile(archive, copy)
        except FileNotFoundError:
            yield None
            return
        if sha256(copy) != digest:
            raise ValueError(f'{APP_NAME} 发布包 SHA-256 不匹配，请等待 iCloud 同步完成后重试')
        yield extract_app(copy, Path(temporary) / 'unpacked', version)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--app', type=Path, default=Path.home() / 'Applications' / APP_BUNDLE)
    parser.add_argument('--output', type=Path, default=RELEASE)
    args = parser.parse_args()
    try:
        print(package(args.app, args.output))
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        raise SystemExit(str(exc))
