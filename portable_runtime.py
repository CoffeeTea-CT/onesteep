"""把可重定位的 macOS Python 和此产品声明的依赖装入分发包。在产品 venv 内运行。"""
import csv
import importlib.util
import io
import json
import os
import py_compile
from importlib import metadata
from pathlib import Path, PurePosixPath
import platform
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile

SOURCE = Path(__file__).resolve().parent
STDLIB_ZIP_NAME = 'python312.zip'
STDLIB_REAL_PATHS = {'config-3.12-darwin', 'lib-dynload', 'venv', 'turtledemo'}


def _python(target):
    if sys.platform != 'darwin' or sys.version_info[:2] != (3, 12):
        raise RuntimeError('分享版使用 macOS Python 3.12 构建')
    base = Path(sys.base_prefix)
    if not (base / 'BUILD').is_file():
        raise RuntimeError('需要 uv 的可重定位 CPython 发行版')
    (target / 'bin').mkdir(parents=True)
    shutil.copy2(base / 'bin/python3.12', target / 'bin/python3.12')
    _stdlib(base / 'lib/python3.12', target / 'lib/python3.12')


def _stdlib(source, destination):
    """压缩标准库源码，保留扩展、许可证和按磁盘路径取资源的模块。"""
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.mkdir(parents=True)
    archive_path = destination.parent / STDLIB_ZIP_NAME
    with ZipFile(archive_path, 'w', ZIP_DEFLATED, compresslevel=9) as archive:
        for root, directories, files in os.walk(source):
            directories[:] = sorted(directory for directory in directories if directory not in {
                '__pycache__', 'site-packages', 'idlelib', 'ensurepip', 'test'
            })
            root_path = Path(root)
            relative_root = root_path.relative_to(source)
            for name in sorted(files):
                path = root_path / name
                relative = relative_root / name
                if name.endswith(('.pyc', '.pyo')) or name.startswith('_tkinter.'):
                    continue
                if relative.match('_sysconfigdata_*.py') and len(relative.parts) == 1:
                    archive.writestr(relative.as_posix(), _relocatable_sysconfig(path, source.parent.parent))
                    continue
                if path.suffix == '.py' and not _needs_real_module_path(relative):
                    archive.write(path, relative.as_posix())
                    continue
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)


def _relocatable_sysconfig(path, prefix):
    """uv 会把构建机路径写入配置。随包分发时改用接收方的 Python 目录。"""
    marker = '@ONESTEEP_PYTHON_PREFIX@'
    source = path.read_text(encoding='utf-8')
    if str(prefix) not in source:
        return source
    return source.replace(str(prefix), marker) + (
        '\nimport sys as _sys\n'
        'build_time_vars = {k: v.replace("@ONESTEEP_PYTHON_PREFIX@", _sys.base_prefix) '
        'if isinstance(v, str) else v for k, v in build_time_vars.items()}\n'
    )


def _needs_real_module_path(relative):
    return relative.parts[0] in STDLIB_REAL_PATHS or relative == Path('turtle.py')


def _copy_python_library_if_needed(resources, base):
    """只在包内 Mach-O 明确依赖时附带 libpython。"""
    library = resources / 'lib/libpython3.12.dylib'
    library.parent.mkdir(parents=True, exist_ok=True)
    source_library = base / 'lib/libpython3.12.dylib'
    binaries = [resources / 'bin/python3.12']
    binaries.extend(path for path in resources.rglob('*')
                    if path.is_file() and path.suffix in {'.so', '.dylib'}
                    and path != library)
    try:
        for binary in binaries:
            result = subprocess.run(['/usr/bin/otool', '-L', str(binary)],
                                    capture_output=True, text=True, check=True)
            if any('libpython3.12.dylib' in line for line in result.stdout.splitlines()[1:]):
                shutil.copy2(source_library, library)
                return True
    except (OSError, subprocess.SubprocessError):
        # 无法确认依赖闭包时沿用保守的随包库策略。
        shutil.copy2(source_library, library)
        return True
    return False


def _macho_binaries(resources):
    yield resources / 'bin/python3.12'
    yield from (path for path in resources.rglob('*')
                if path.is_file() and path.suffix in {'.so', '.dylib'})


def _thin_macho_binaries(resources):
    """在暂存目录把通用二进制裁为当前 Mac 的单一架构。"""
    architecture = platform.machine()
    architecture = {'aarch64': 'arm64', 'amd64': 'x86_64'}.get(architecture, architecture)
    for binary in _macho_binaries(resources):
        result = subprocess.run(['/usr/bin/lipo', '-archs', str(binary)],
                                capture_output=True, text=True, check=True)
        architectures = set(result.stdout.split())
        if architecture not in architectures:
            raise RuntimeError(f'运行时二进制不含当前架构 {architecture}：{binary}')
        if len(architectures) <= 1:
            continue
        temporary = binary.with_name(binary.name + f'.{architecture}.thin')
        try:
            subprocess.run(['/usr/bin/lipo', '-thin', architecture, str(binary),
                            '-output', str(temporary)], check=True, capture_output=True)
            temporary.chmod(stat.S_IMODE(binary.stat().st_mode))
            os.replace(temporary, binary)
        finally:
            temporary.unlink(missing_ok=True)


def _strip_known_symbols(resources):
    """移除解释器和 cryptography 扩展中不参与链接的调试与本地符号。"""
    candidates = [resources / 'bin/python3.12',
                  resources / 'lib/python3.12/site-packages/cryptography/hazmat/bindings/_rust.abi3.so']
    for binary in candidates:
        if binary.is_file():
            subprocess.run(['/usr/bin/strip', '-S', '-x', str(binary)],
                           check=True, capture_output=True)


def _precompile_startup_stdlib(python, runtime):
    """为 Runner 实际加载的大型标准库源码追加 unchecked-hash pyc。"""
    archive_path = python / 'lib/python312.zip'
    discovery_script = (
        'import importlib.util, json, sys\n'
        'from pathlib import Path\n'
        'sys.path.insert(0, sys.argv[1])\n'
        'from runner import cli\n'
        'archive = Path(sys.executable).resolve().parent.parent / "lib/python312.zip"\n'
        'prefix = archive.as_posix() + "/"\n'
        'modules = sorted({filename.split(prefix, 1)[1] for module in tuple(sys.modules.values())\n'
        '                  if (filename := getattr(module, "__file__", None))\n'
        '                  and filename.startswith(prefix) and filename.endswith(".py")})\n'
        'print(json.dumps({"magic": importlib.util.MAGIC_NUMBER.hex(), "modules": modules}))\n'
    )
    before = archive_path.stat().st_size
    with tempfile.TemporaryDirectory(prefix='ct-stdlib-discovery-', suffix='.nosync') as temporary:
        working_directory = Path(temporary)
        home = working_directory / 'home'
        codex_home = working_directory / 'codex'
        home.mkdir()
        codex_home.mkdir()
        result = subprocess.run(
            [str(python / 'bin/python3.12'), '-I', '-B', '-c', discovery_script, str(runtime)],
            cwd=working_directory,
            env={'PATH': os.defpath, 'HOME': str(home), 'CODEX_HOME': str(codex_home),
                 'TMPDIR': str(working_directory)},
            capture_output=True, text=True, check=True)
        discovery = json.loads(result.stdout)
        if discovery.get('magic') != importlib.util.MAGIC_NUMBER.hex():
            raise RuntimeError('标准库 pyc 编译器与分享版 Python ABI 不匹配')
        module_names = discovery.get('modules')
        if not isinstance(module_names, list):
            raise RuntimeError('读取标准库模块清单失败')

        compiled = 0
        with ZipFile(archive_path, 'a', ZIP_DEFLATED, compresslevel=9) as archive:
            existing = set(archive.namelist())
            with tempfile.TemporaryDirectory(prefix='ct-stdlib-pyc-', suffix='.nosync', dir=working_directory) as compile_root:
                temporary_root = Path(compile_root)
                for module_name in module_names:
                    relative = PurePosixPath(module_name)
                    pyc_name = module_name + 'c'
                    if (relative.is_absolute() or '..' in relative.parts or relative.suffix != '.py'
                            or module_name not in existing or pyc_name in existing
                            or archive.getinfo(module_name).file_size < 8192):
                        continue
                    source = temporary_root.joinpath(*relative.parts)
                    bytecode = source.with_name(source.name + 'c')
                    source.parent.mkdir(parents=True, exist_ok=True)
                    source.write_bytes(archive.read(module_name))
                    py_compile.compile(
                        str(source), str(bytecode), dfile=relative.as_posix(), doraise=True,
                        invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
                    archive.write(bytecode, pyc_name)
                    existing.add(pyc_name)
                    compiled += 1
    return {'modules': compiled, 'bytes_added': archive_path.stat().st_size - before}


def _packages(target):
    requirements = (SOURCE / 'requirements.txt').read_text().splitlines()
    pending = [line.split('==')[0] for line in requirements if line and not line.startswith('#')]
    included = set()
    with ZipFile(target / 'lark-sdk.zip', 'w', ZIP_DEFLATED) as sdk:
        while pending:
            dist = metadata.distribution(pending.pop())
            name = dist.metadata['Name'].lower()
            if name in included:
                continue
            included.add(name)
            for requirement in dist.requires or ():
                # 只打包本机解析并已安装的运行依赖。extras 是可选的文档与测试工具。
                dependency, _, condition = requirement.partition(';')
                if re.search(r'\bextra\b', condition):
                    continue
                candidate = re.match(r'[\w.-]+', dependency.strip()).group()
                try:
                    metadata.distribution(candidate)
                except metadata.PackageNotFoundError:
                    if condition:
                        continue
                    raise
                pending.append(candidate)
            site = Path(dist.locate_file('')).resolve()
            for row in csv.reader(io.StringIO(dist.read_text('RECORD') or '')):
                relative = Path(row[0])
                if (relative.is_absolute() or '..' in relative.parts
                        or relative.suffix in {'.pyc', '.pyi'}
                        or relative.parts[:2] == ('Crypto', 'SelfTest')
                        or (name == 'lark-oapi' and relative.parts[-1:] == ('RECORD',)
                            and relative.parts[0].endswith('.dist-info'))):
                    continue
                source = site / relative
                if not source.is_file() or not source.resolve().is_relative_to(site):
                    raise RuntimeError(f'依赖文件不可打包：{relative}')
                if relative.parts[0] == 'lark_oapi':
                    sdk.write(source, relative.as_posix())
                else:
                    dest = target / 'lib/python3.12/site-packages' / relative
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, dest)
    return sorted(included)


def build(resources):
    python = resources / 'python'
    _python(python)
    packages = _packages(python)
    _copy_python_library_if_needed(python, Path(sys.base_prefix))
    _thin_macho_binaries(python)
    _strip_known_symbols(python)
    app = resources / 'runtime'
    app.mkdir()
    shutil.copytree(SOURCE / 'runner', app / 'runner', ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.swift'))
    shutil.copytree(SOURCE / 'ui', app / 'ui')
    shutil.copy2(SOURCE / 'VERSION', app / 'VERSION')
    for name in ('README.md', 'LICENSE', 'THIRD_PARTY_NOTICES.txt', 'THIRD_PARTY_RUNTIME.txt'):
        shutil.copy2(SOURCE / name, app / name)
    shutil.copy2(SOURCE / 'standalone.py', app / 'standalone.py')
    _precompile_startup_stdlib(python, app)
    (app / 'THIRD-PARTY.txt').write_text(
        'CPython 许可证见 python/lib/python3.12/LICENSE.txt。各依赖许可证随 dist-info 分发。\n'
        '包内飞书 SDK 为官方事件监听子集，官方许可文件随包保留。\n'
        + '\n'.join(packages))
    info = plistlib.loads((resources.parent / 'Info.plist').read_bytes())
    launcher = resources / info['SteepServiceExecutable']
    launcher.write_text('#!/bin/sh\nset -eu\nbundle_resources=$(cd -P "$(dirname "$0")" && pwd)\n'
                        'exec "$bundle_resources/python/bin/python3.12" -I -B "$bundle_resources/runtime/standalone.py" "$@"\n')
    launcher.chmod(0o755)


if __name__ == '__main__':
    build(Path(sys.argv[1]))
