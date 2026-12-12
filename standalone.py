"""Entry point for the signed bundle."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys

CODE = Path(__file__).resolve().parent
RESOURCES = CODE.parent
SDK = RESOURCES / 'python/lark-sdk.zip'
sys.path[:0] = [str(CODE), str(SDK)]
from runner import RunnerError, __version__
from runner.deployment import SERVICE_NAME, install_launchers, register_service
from runner.legacy_install import default_data_dir, migrate_legacy_install, stop_legacy_service
from runner.util import process_lock


def prepare(data):
    from runner.sync import initialize_local

    data.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with process_lock(data.parent / '.standalone-setup.lock'):
        with stop_legacy_service(data):
            migrate_legacy_install(data)
            initialize_local(data, socket.gethostname())
            install_launchers(data, RESOURCES / SERVICE_NAME)
            register_service(data, RESOURCES / SERVICE_NAME)


def main():
    os.umask(0o077)
    bins = [str(Path.home() / '.local/bin'), '/opt/homebrew/bin', '/usr/local/bin', os.defpath]
    os.environ['PATH'] = os.pathsep.join(dict.fromkeys([os.environ.get('PATH', os.defpath), *bins]))
    os.environ['PYTHONPATH'] = os.pathsep.join([str(CODE), str(SDK)])
    args = sys.argv[1:]
    if args == ['runtime-info']:
        import cryptography
        import yaml
        import zstandard
        import lark_oapi
        print(json.dumps(dict(version=__version__, python=sys.executable, code=str(CODE),
                              sdk=str(Path(lark_oapi.__file__)), dependencies=True), ensure_ascii=False))
        return
    data = default_data_dir()
    if args == ['initialize-local']:
        from runner.sync import initialize_local
        migrate_legacy_install(data)
        initialize_local(data, socket.gethostname())
        return
    if args == ['prepare']:
        prepare(data)
        print(json.dumps({'data_dir': str(data)}))
        return
    if args[:1] in (['steep'], ['ct']):
        migrate_legacy_install(data)
        from runner.v2.ct_cli import main as ct_main
        sys.exit(ct_main(args[1:]))
    from runner.cli import main as cli_main
    cli_main()


if __name__ == '__main__':
    try:
        main()
    except (OSError, RunnerError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
