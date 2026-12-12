from pathlib import Path
import importlib.util
import json
import marshal
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import portable_runtime


class PortableRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='ct-portable-runtime-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_stdlib_sources_are_compressed_and_runtime_assets_keep_disk_paths(self):
        source = self.root / 'source'
        target = self.root / 'resources/python/lib/python3.12'
        files = {
            'encodings/__init__.py': 'encoding bootstrap',
            'json/__init__.py': 'json package',
            'lib-dynload/_sqlite3.so': 'native extension',
            'config-3.12-darwin/Makefile': 'build configuration',
            'venv/scripts/common/activate': 'venv template',
            'turtledemo/demo.py': 'demo package',
            'turtle.py': 'configuration aware module',
            'LICENSE.txt': 'CPython license',
            'json/data.bin': 'package data',
            'test/test_support.py': 'test module',
            'idlelib/idle.py': 'excluded editor',
            'ensurepip/__init__.py': 'excluded bootstrap tool',
            'json/__pycache__/__init__.cpython-312.pyc': 'excluded bytecode',
            '_tkinter.cpython-312-darwin.so': 'excluded Tk binding',
        }
        for relative, content in files.items():
            path = source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding='utf-8')

        portable_runtime._stdlib(source, target)

        archive_path = target.parent / portable_runtime.STDLIB_ZIP_NAME
        with ZipFile(archive_path) as archive:
            names = set(archive.namelist())
        self.assertIn('encodings/__init__.py', names)
        self.assertIn('json/__init__.py', names)
        self.assertNotIn('turtle.py', names)
        self.assertNotIn('venv/scripts/common/activate', names)
        self.assertNotIn('lib-dynload/_sqlite3.so', names)
        self.assertFalse((target / 'idlelib').exists())
        self.assertFalse((target / 'ensurepip').exists())
        self.assertFalse((target / '_tkinter.cpython-312-darwin.so').exists())
        self.assertFalse((target / 'test/test_support.py').exists())
        self.assertEqual((target / 'LICENSE.txt').read_text(encoding='utf-8'), 'CPython license')
        self.assertEqual((target / 'config-3.12-darwin/Makefile').read_text(), 'build configuration')
        self.assertEqual((target / 'lib-dynload/_sqlite3.so').read_text(), 'native extension')
        self.assertEqual((target / 'json/data.bin').read_text(), 'package data')

    def test_bundled_sysconfig_uses_runtime_prefix_without_builders_directory(self):
        import sys
        prefix = self.root / 'build user' / 'python'
        source = prefix / 'lib/python3.12'
        source.mkdir(parents=True)
        file = source / '_sysconfigdata__darwin_darwin.py'
        file.write_text(f"build_time_vars = {{'BINDIR': '{prefix}/bin', 'MAJOR': 3}}\n", encoding='utf-8')
        target = self.root / 'app/lib/python3.12'
        portable_runtime._stdlib(source, target)
        with ZipFile(target.parent / portable_runtime.STDLIB_ZIP_NAME) as z:
            data = z.read(file.name)
        self.assertNotIn(str(prefix).encode(), data)
        namespace = {}
        exec(compile(data, file.name, 'exec'), namespace)
        self.assertEqual(namespace['build_time_vars'], {'BINDIR': sys.base_prefix + '/bin', 'MAJOR': 3})

    def test_shared_python_library_is_omitted_when_no_binary_links_it(self):
        resources = self.root / 'python'
        executable = resources / 'bin/python3.12'
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b'python')
        source_library = self.root / 'base/lib/libpython3.12.dylib'
        source_library.parent.mkdir(parents=True)
        source_library.write_bytes(b'library')
        result = subprocess.CompletedProcess(
            [], 0, stdout='python:\n\t/usr/lib/libSystem.B.dylib\n', stderr='')

        with patch.object(portable_runtime.subprocess, 'run', return_value=result) as run:
            included = portable_runtime._copy_python_library_if_needed(resources, self.root / 'base')

        self.assertFalse(included)
        self.assertFalse((resources / 'lib/libpython3.12.dylib').exists())
        run.assert_called_once()

    def test_shared_python_library_is_kept_when_a_binary_links_it(self):
        resources = self.root / 'python'
        executable = resources / 'bin/python3.12'
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b'python')
        source_library = self.root / 'base/lib/libpython3.12.dylib'
        source_library.parent.mkdir(parents=True)
        source_library.write_bytes(b'library')
        result = subprocess.CompletedProcess(
            [], 0, stdout='python:\n\t@rpath/libpython3.12.dylib (compatibility version 3.12.0)\n', stderr='')

        with patch.object(portable_runtime.subprocess, 'run', return_value=result):
            included = portable_runtime._copy_python_library_if_needed(resources, self.root / 'base')

        self.assertTrue(included)
        self.assertEqual((resources / 'lib/libpython3.12.dylib').read_bytes(), b'library')

    def test_shared_library_is_kept_if_otool_is_unavailable(self):
        resources = self.root / 'python'
        executable = resources / 'bin/python3.12'
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b'python')
        source_library = self.root / 'base/lib/libpython3.12.dylib'
        source_library.parent.mkdir(parents=True)
        source_library.write_bytes(b'library')

        with patch.object(portable_runtime.subprocess, 'run', side_effect=FileNotFoundError):
            included = portable_runtime._copy_python_library_if_needed(resources, self.root / 'base')

        self.assertTrue(included)
        self.assertEqual((resources / 'lib/libpython3.12.dylib').read_bytes(), b'library')

    def test_package_copy_excludes_type_stubs_and_crypto_self_tests_but_keeps_metadata(self):
        root = self.root / 'source'
        site = root / 'site-packages'
        files = {
            'Crypto/Cipher/AES.py': 'from Crypto.Cipher import _raw_aes',
            'Crypto/Cipher/_raw_aes.abi3.so': 'native extension',
            'Crypto/SelfTest/Cipher/test_AES.py': 'test only',
            'cryptography/hazmat/__init__.pyi': 'type stub',
            'cryptography/hazmat/bindings/_rust.abi3.so': 'native extension',
            'cryptography-50.dist-info/METADATA': 'Name: cryptography\nVersion: 50',
            'cryptography-50.dist-info/LICENSE': 'third party license',
        }
        for relative, content in files.items():
            path = site / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding='utf-8')

        rows = [
            'Crypto/Cipher/AES.py,,',
            'Crypto/Cipher/_raw_aes.abi3.so,,',
            'Crypto/SelfTest/Cipher/test_AES.py,,',
            'cryptography/hazmat/__init__.pyi,,',
            'cryptography/hazmat/bindings/_rust.abi3.so,,',
            'cryptography-50.dist-info/METADATA,,',
            'cryptography-50.dist-info/LICENSE,,',
        ]
        distribution = SimpleNamespace(metadata={'Name': 'cryptography'}, requires=[])
        distribution.locate_file = lambda name: site / name
        distribution.read_text = lambda name: chr(10).join(rows) if name == 'RECORD' else None
        resources = root / 'resources/python'
        resources.mkdir(parents=True)
        requirements_root = root / 'app'
        requirements_root.mkdir()
        (requirements_root / 'requirements.txt').write_text('cryptography==50.0.2' + chr(10))

        with patch.object(portable_runtime, 'SOURCE', requirements_root):
            with patch.object(portable_runtime.metadata, 'distribution', return_value=distribution):
                included = portable_runtime._packages(resources)

        copied = resources / 'lib/python3.12/site-packages'
        self.assertEqual(included, ['cryptography'])
        self.assertTrue((copied / 'Crypto/Cipher/AES.py').is_file())
        self.assertTrue((copied / 'Crypto/Cipher/_raw_aes.abi3.so').is_file())
        self.assertFalse((copied / 'Crypto/SelfTest').exists())
        self.assertFalse((copied / 'cryptography/hazmat/__init__.pyi').exists())
        self.assertEqual((copied / 'cryptography-50.dist-info/METADATA').read_text(),
                         'Name: cryptography\nVersion: 50')
        self.assertEqual((copied / 'cryptography-50.dist-info/LICENSE').read_text(),
                         'third party license')

    def test_universal_binaries_are_thinned_to_current_architecture(self):
        resources = self.root / 'python'
        executable = resources / 'bin/python3.12'
        extension = resources / 'lib/python3.12/site-packages/Crypto/Cipher/_raw_aes.abi3.so'
        executable.parent.mkdir(parents=True)
        extension.parent.mkdir(parents=True)
        executable.write_bytes(b'python')
        extension.write_bytes(b'universal extension')
        extension.chmod(0o755)

        def fake_lipo(arguments, **kwargs):
            if arguments[1] == '-archs':
                architectures = 'arm64' if arguments[-1] == str(executable) else 'arm64 x86_64'
                return subprocess.CompletedProcess(arguments, 0, stdout=architectures, stderr='')
            Path(arguments[-1]).write_bytes(Path(arguments[3]).read_bytes() + b' arm64')
            return subprocess.CompletedProcess(arguments, 0, stdout='', stderr='')

        with patch.object(portable_runtime.platform, 'machine', return_value='arm64'):
            with patch.object(portable_runtime.subprocess, 'run', side_effect=fake_lipo) as run:
                portable_runtime._thin_macho_binaries(resources)

        self.assertEqual(executable.read_bytes(), b'python')
        self.assertEqual(extension.read_bytes(), b'universal extension arm64')
        self.assertEqual(extension.stat().st_mode & 0o777, 0o755)
        self.assertEqual(run.call_count, 3)
        self.assertFalse(extension.with_name(extension.name + '.arm64.thin').exists())

    def test_lark_sdk_record_is_omitted_but_license_and_metadata_are_copied(self):
        root = self.root / 'source'
        site = root / 'site-packages'
        files = {
            'lark_oapi/__init__.py': 'SDK module',
            'lark_oapi-1.9.0.dist-info/RECORD': 'large stale file list',
            'lark_oapi-1.9.0.dist-info/METADATA': 'Name: lark-oapi',
            'lark_oapi-1.9.0.dist-info/WHEEL': 'Root-Is-Purelib: true',
            'lark_oapi-1.9.0.dist-info/licenses/LICENSE': 'official SDK license',
        }
        for relative, content in files.items():
            path = site / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding='utf-8')
        rows = [
            'lark_oapi/__init__.py,,',
            'lark_oapi-1.9.0.dist-info/RECORD,,',
            'lark_oapi-1.9.0.dist-info/METADATA,,',
            'lark_oapi-1.9.0.dist-info/WHEEL,,',
            'lark_oapi-1.9.0.dist-info/licenses/LICENSE,,',
        ]
        distribution = SimpleNamespace(metadata={'Name': 'lark-oapi'}, requires=[])
        distribution.locate_file = lambda name: site / name
        distribution.read_text = lambda name: chr(10).join(rows) if name == 'RECORD' else None
        resources = root / 'resources/python'
        resources.mkdir(parents=True)
        requirements_root = root / 'app'
        requirements_root.mkdir()
        (requirements_root / 'requirements.txt').write_text('lark-oapi==1.9.0' + chr(10))

        with patch.object(portable_runtime, 'SOURCE', requirements_root):
            with patch.object(portable_runtime.metadata, 'distribution', return_value=distribution):
                included = portable_runtime._packages(resources)

        copied = resources / 'lib/python3.12/site-packages/lark_oapi-1.9.0.dist-info'
        self.assertEqual(included, ['lark-oapi'])
        self.assertTrue((copied / 'METADATA').is_file())
        self.assertTrue((copied / 'WHEEL').is_file())
        self.assertTrue((copied / 'licenses/LICENSE').is_file())
        self.assertFalse((copied / 'RECORD').exists())
        with ZipFile(resources / 'lark-sdk.zip') as archive:
            self.assertEqual(archive.read('lark_oapi/__init__.py'), b'SDK module')

    def test_only_known_large_binaries_are_stripped(self):
        resources = self.root / 'python'
        executable = resources / 'bin/python3.12'
        extension = resources / 'lib/python3.12/site-packages/cryptography/hazmat/bindings/_rust.abi3.so'
        unrelated = resources / 'lib/python3.12/site-packages/yaml/_yaml.cpython-312-darwin.so'
        for path in (executable, extension, unrelated):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'binary')

        with patch.object(portable_runtime.subprocess, 'run') as run:
            portable_runtime._strip_known_symbols(resources)

        self.assertEqual(run.call_count, 2)
        self.assertEqual([call.args[0][1:3] for call in run.call_args_list],
                         [['-S', '-x'], ['-S', '-x']])
        self.assertTrue(all('yaml' not in call.args[0][-1] for call in run.call_args_list))

    def test_startup_stdlib_pyc_is_unchecked_keeps_source_and_uses_relative_filename(self):
        python = self.root / 'python'
        executable = python / 'bin/python3.12'
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b'python')
        archive_path = python / 'lib/python312.zip'
        archive_path.parent.mkdir(parents=True)
        large_source = 'VALUE = 7\n' + '#' * 9000
        small_source = 'VALUE = 3\n'
        unused_source = 'VALUE = 9\n' + '#' * 9000
        with ZipFile(archive_path, 'w') as archive:
            archive.writestr('json/large_module.py', large_source)
            archive.writestr('json/small_module.py', small_source)
            archive.writestr('unused/large_module.py', unused_source)
        runtime = self.root / 'runtime'
        runtime.mkdir()
        discovery = subprocess.CompletedProcess(
            [], 0,
            stdout=json.dumps({
                'magic': importlib.util.MAGIC_NUMBER.hex(),
                'modules': ['json/large_module.py', 'json/small_module.py'],
            }),
            stderr='')

        with patch.object(portable_runtime.subprocess, 'run', return_value=discovery) as run:
            result = portable_runtime._precompile_startup_stdlib(python, runtime)

        arguments = run.call_args.args[0]
        environment = run.call_args.kwargs['env']
        self.assertEqual(arguments[1:3], ['-I', '-B'])
        self.assertEqual(Path(environment['HOME']).parent, Path(environment['TMPDIR']))
        self.assertEqual(Path(environment['CODEX_HOME']).parent, Path(environment['TMPDIR']))
        self.assertEqual(result['modules'], 1)
        self.assertGreater(result['bytes_added'], 0)
        with ZipFile(archive_path) as archive:
            self.assertEqual(archive.read('json/large_module.py').decode(), large_source)
            self.assertEqual(archive.read('json/small_module.py').decode(), small_source)
            self.assertNotIn('json/small_module.pyc', archive.namelist())
            self.assertNotIn('unused/large_module.pyc', archive.namelist())
            bytecode = archive.read('json/large_module.pyc')
        self.assertEqual(int.from_bytes(bytecode[4:8], 'little'), 1)
        code = marshal.loads(bytecode[16:])
        self.assertEqual(code.co_filename, 'json/large_module.py')
        values = {}
        exec(code, values)
        self.assertEqual(values['VALUE'], 7)


if __name__ == '__main__':
    unittest.main()
