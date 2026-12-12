import argparse
import json
import os
from pathlib import Path
import platform
import sys

from . import __version__
from .engine import Engine
from .capabilities import probe_codex
from .backup import create_backup, restore_backup
from .legacy_install import default_data_dir, migrate_legacy_install, normalize_environment
from .server import App
from .store import Store
from .sync import Sync, device_identity, initialize_local, prepare_sync_directory, sync_directory
from .util import RunnerError, process_lock


def main():
    normalize_environment()
    parser = argparse.ArgumentParser(description='OneSteep 后台服务')
    parser.add_argument('--workspace', type=Path)
    parser.add_argument('--data-dir', type=Path, default=default_data_dir())
    parser.add_argument('--shared-dir', type=Path)
    parser.add_argument('--name', default=platform.node())
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('init', help='仅在第一台Mac显式初始化')
    sub.add_parser('join', help='加入已存在的同步系统')
    sub.add_parser('status')
    sub.add_parser('doctor')
    sub.add_parser('sync')
    rename = sub.add_parser('rename-device')
    rename.add_argument('label')
    backup = sub.add_parser('backup')
    backup.add_argument('--output', type=Path, required=True)
    backup.add_argument('--password-file', type=Path, required=True)
    restore = sub.add_parser('restore')
    restore.add_argument('--input', type=Path, required=True)
    restore.add_argument('--password-file', type=Path, required=True)
    hand = sub.add_parser('handoff')
    hand.add_argument('target')
    serve = sub.add_parser('serve')
    serve.add_argument('--port', type=int, default=8769)
    serve.add_argument('--execute', action='store_true', help='允许执行后台模型任务')
    serve.add_argument('--no-feishu', action='store_true', help='关闭本机飞书通道')
    serve.add_argument('--local-quota-mb', type=int, default=2048)
    serve.add_argument('--log-limit-mb', type=int, default=64)
    args = parser.parse_args()
    args.data_dir = args.data_dir.expanduser().resolve()
    args.workspace = (args.workspace or args.data_dir / 'workspace').expanduser().resolve()
    if args.command == 'restore':
        print(json.dumps(restore_backup(args.input, args.data_dir, args.password_file.read_text().rstrip('\r\n'), args.name), ensure_ascii=False))
        return
    if args.command == 'doctor':
        shared = args.shared_dir or sync_directory(args.data_dir)
        print(json.dumps({'version': __version__, 'python': platform.python_version(), 'workspace_exists': args.workspace.is_dir(),
                          'codex': probe_codex(), 'configured': (args.data_dir / 'device.json').exists(),
                          'shared_channel': (shared / 'channel.json').exists()}, ensure_ascii=False, indent=2))
        return
    legacy_root = migrate_legacy_install(args.data_dir)
    if args.command == 'serve' and args.shared_dir is None:
        initialize_local(args.data_dir, args.name)
    if args.command not in {'init', 'join'} and not (args.data_dir / 'device.json').exists():
        raise RunnerError('本机尚未注册；首次系统用 init，其他机器用 join')
    with process_lock(args.data_dir / 'service.lock'):
        shared = args.shared_dir or prepare_sync_directory(args.data_dir)
        if args.workspace == args.data_dir / 'workspace':
            args.workspace.mkdir(mode=0o700, exist_ok=True)
        device = device_identity(args.data_dir, args.name)
        store = Store(args.data_dir, device, workspace=args.workspace)
        sync = Sync(store, shared)
        if args.command == 'init':
            sync.initialize()
            result = {'device': sync.public_device(), 'ownership': store.owner(), 'registered': True}
        elif args.command == 'join':
            sync.register()
            result = {'device': sync.public_device(), 'ownership': store.owner(), 'registered': True, 'sync': store.meta('sync')}
        elif args.command == 'status':
            app = App(store, sync, Engine(store, sync, args.workspace), Path(__file__).resolve().parents[1] / 'ui',
                      legacy_root=legacy_root)
            result = app.state()
        elif args.command == 'backup':
            result = create_backup(store, args.output, args.password_file.read_text().rstrip('\r\n'))
        elif args.command == 'sync':
            if store.owner()['can_execute'] and not store.meta('sync', {}).get('errors'):
                sync.publish()
            result = sync.sync()
        elif args.command == 'rename-device':
            result = sync.rename_device(args.label)
        elif args.command == 'handoff':
            sync.sync()
            sync.publish(target=args.target)
            result = store.owner()
        elif args.command == 'serve':
            engine = Engine(store, sync, args.workspace, local_quota=args.local_quota_mb * 1024 * 1024,
                            log_limit=args.log_limit_mb * 1024 * 1024)
            app = App(store, sync, engine, Path(__file__).resolve().parents[1] / 'ui', legacy_root=legacy_root)
            app.bootstrap_ready = False
            app.feishu_channels.allowed = not (args.no_feishu or os.environ.get('STEEP_RUNNER_NO_FEISHU') == '1')
            app.bootstrap = sync.register
            app.serve(args.port, args.execute)
            return
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (RunnerError, ValueError, OSError) as e:
        print(json.dumps({'error': str(e)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(2)
