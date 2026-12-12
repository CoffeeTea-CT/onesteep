"""One-time migration of the prior installation and environment names."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import plistlib
import subprocess
import time
import sys
from contextlib import contextmanager, nullcontext
from tempfile import TemporaryDirectory

from .util import RunnerError, atomic, canonical, process_lock

SUPPORT_DIRECTORY = Path('Library/Application Support/Steep')
BUNDLE_ID = 'dev.steep.app'
PREVIOUS_APP_BUNDLE = 'Steep.app'
LEGACY_SUPPORT_DIRECTORY = Path('Library/Application Support/CoffeeTea')
LEGACY_BUNDLE_ID = 'com.coffeetea.runner'
LEGACY_APP_BUNDLE = 'CoffeeTea 自动化.app'
LEGACY_ENV_PREFIX = 'COFFEETEA_'
INSTALL_MIGRATION_RECEIPT = 'install-migration.json'
_LEGACY_MARKER = 'managed-install.json'
_INTERNAL_SYNC = 'local-sync'


def normalize_environment(environ=None):
    """Prefer the current variable and warn without printing either value."""
    environment = os.environ if environ is None else environ
    for old in tuple(environment):
        if old.startswith(LEGACY_ENV_PREFIX):
            current = 'STEEP_' + old.removeprefix(LEGACY_ENV_PREFIX)
            environment.setdefault(current, environment[old])
            print(f'{old} 已弃用，请改用 {current}', file=sys.stderr)
            del environment[old]
    return environment


def default_data_dir():
    override = os.environ.get('STEEP_RUNNER_DATA_DIR')
    return Path(override).expanduser().resolve() if override else Path.home() / SUPPORT_DIRECTORY / 'Runner'


def legacy_support_dir(home=None):
    return (Path(home) if home is not None else Path.home()) / LEGACY_SUPPORT_DIRECTORY


def legacy_data_dir(home=None):
    return legacy_support_dir(home) / 'Runner'


def _read_binding(source):
    marker = source / _LEGACY_MARKER
    if not marker.exists():
        return None, None
    try:
        value = json.loads(marker.read_text())
        if not isinstance(value, dict):
            raise ValueError
        workspace = Path(value['workspace'])
        shared = Path(value.get('shared_dir', workspace / '.agent/automation/runner-sync'))
        old_data = Path(value.get('data_dir', source))
        if not workspace.is_absolute() or not shared.is_absolute() or old_data.resolve() != source.resolve():
            raise ValueError
    except (KeyError, OSError, ValueError, TypeError) as exc:
        raise RunnerError('旧版安装登记损坏，无法安全迁移') from exc
    return workspace, shared


def migrate_legacy_install(data_dir=None, *, home=None):
    """Copy under the old service lock and atomically publish the completed tree."""
    home = Path(home) if home is not None else Path.home()
    default = home / SUPPORT_DIRECTORY / 'Runner'
    target = Path(data_dir) if data_dir is not None else default
    if target.resolve() != default.resolve():
        return None
    source = legacy_data_dir(home)
    receipt = target / INSTALL_MIGRATION_RECEIPT
    if not source.exists() and not source.is_symlink() and not receipt.is_file():
        return None
    default.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with process_lock(default.parent / '.install-migration.lock'):
        if target.is_symlink() or source.is_symlink():
            raise RunnerError('运行数据目录不能是软链接')
        if receipt.is_file():
            root = json.loads(receipt.read_text())['workspace']
            return Path(root) if root else None
        if not source.is_dir():
            return None
        if target.exists() and any(target.iterdir()):
            raise RunnerError('Steep 数据目录已有内容，旧数据保留在原处')
        lock_path = source / 'service.lock'
        service_guard = lock_path.open('rb') if lock_path.exists() else nullcontext()
        with service_guard as old_lock, TemporaryDirectory(prefix='.runner-migration-', dir=default.parent) as temp:
            if old_lock is not None:
                deadline = time.monotonic() + 5
                while True:
                    try:
                        fcntl.flock(old_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError as exc:
                        if time.monotonic() >= deadline:
                            raise RunnerError('请先关闭旧版后台，再重试数据迁移') from exc
                        time.sleep(0.1)
            workspace, shared = _read_binding(source)
            stage = Path(temp) / 'Runner'
            controls = {_LEGACY_MARKER, 'service.lock', 'install.lock', 'standalone-install',
                        'runner', 'ct', 'VERSION'}
            shutil.copytree(source, stage, symlinks=True,
                            ignore=lambda folder, names: controls.intersection(names) if Path(folder) == source else ())
            stage.chmod(0o700)
            if shared is not None:
                if shared.is_relative_to(source):
                    shared = target / shared.relative_to(source)
                if shared != target / _INTERNAL_SYNC:
                    atomic(stage / 'sync-settings.json', canonical({'directory': str(shared)}).encode())
            atomic(stage / INSTALL_MIGRATION_RECEIPT, canonical({'workspace': str(workspace) if workspace else None}).encode())
            stage.rename(target)
    return workspace


def legacy_bundle_matches(path, identity):
    if path.name == PREVIOUS_APP_BUNDLE:
        return identity in (BUNDLE_ID, LEGACY_BUNDLE_ID)
    return path.name == LEGACY_APP_BUNDLE and identity == LEGACY_BUNDLE_ID


@contextmanager
def stop_legacy_service(data_dir, *, home=None):
    """Keep the retired service from restarting against the backup directory."""
    home = Path(home) if home is not None else Path.home()
    default = home / SUPPORT_DIRECTORY / 'Runner'
    if Path(data_dir).resolve() != default.resolve() or not legacy_data_dir(home).is_dir():
        yield False
        return
    plist = home / 'Library/LaunchAgents' / (LEGACY_BUNDLE_ID + '.plist')
    if not plist.is_file():
        yield False
        return
    try:
        spec = plistlib.loads(plist.read_bytes())
        if spec.get('Label') != LEGACY_BUNDLE_ID:
            raise ValueError
    except (ValueError, plistlib.InvalidFileException) as exc:
        raise RunnerError('旧版后台登记损坏，无法安全迁移') from exc
    domain = f'gui/{os.getuid()}'
    service = f'{domain}/{LEGACY_BUNDLE_ID}'
    command = ['/bin/launchctl']
    loaded = subprocess.run(command + ['print', service], capture_output=True).returncode == 0
    subprocess.run(command + ['disable', service], check=True, capture_output=True)
    try:
        if loaded:
            subprocess.run(command + ['bootout', service], check=True, capture_output=True)
        yield loaded
    except BaseException:
        # After publication, restarting the old service would diverge from the copied database.
        if loaded and not (Path(data_dir) / INSTALL_MIGRATION_RECEIPT).is_file():
            subprocess.run(command + ['enable', service], check=False, capture_output=True)
            subprocess.run(command + ['bootstrap', domain, str(plist)], check=False, capture_output=True)
        raise
