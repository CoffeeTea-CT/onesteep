from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sqlite3
import stat
import tempfile
import unittest
from unittest.mock import patch

import build_app
import deploy
import package_app
import standalone

from runner import RunnerError
from runner.deployment import SERVICE_NAME, install_launchers, register_service, service_spec
from runner.legacy_install import (BUNDLE_ID, LEGACY_APP_BUNDLE, LEGACY_BUNDLE_ID, LEGACY_ENV_PREFIX,
                                   PREVIOUS_APP_BUNDLE, legacy_data_dir, migrate_legacy_install, normalize_environment)
from runner.sync import initialize_local, sync_directory


class BundleInstallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='steep-bundle-install-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.dest = self.home / 'Library/Application Support/Steep/Runner'
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        self.plist = self.home / 'Library/LaunchAgents' / f'{BUNDLE_ID}.plist'
        self.app = self.home / 'Applications/OneSteep.app'
        self.previous = self.app.with_name(PREVIOUS_APP_BUNDLE)
        self.shared = self.root / 'shared'
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(os.environ, {'HOME': str(self.home), 'TMPDIR': str(self.root),
                                                        'CODEX_HOME': str(self.root / 'codex')}, clear=True))
        self.stack.enter_context(patch.multiple(deploy, DEST=self.dest, APP=self.app, PLIST=self.plist))

    @staticmethod
    def fake_app(location, version, identity=BUNDLE_ID, service=SERVICE_NAME):
        contents = location / 'Contents'
        resources = contents / 'Resources'
        python = resources / 'python/bin/python3.12'
        python.parent.mkdir(parents=True)
        python.write_bytes(b'python')
        (resources / 'runtime').mkdir()
        (resources / 'runtime/VERSION').write_text(version)
        (resources / 'launch-config.json').write_text('{"mode":"portable"}')
        (resources / service).write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        (resources / service).chmod(0o755)
        binary = contents / 'MacOS' / location.stem
        binary.parent.mkdir()
        binary.write_bytes(b'fixture')
        binary.chmod(0o755)
        plugin = resources / 'runtime/runner/v2/dsh_native_steer_plugin.mjs'
        plugin.parent.mkdir(parents=True)
        plugin.touch()
        plugin.with_name('dsh_rename_plugin.mjs').touch()
        (contents / 'Info.plist').write_bytes(plistlib.dumps(
            {'CFBundleIdentifier': identity, 'CFBundleVersion': version, 'CFBundleShortVersionString': version,
             'CFBundleName': location.stem, 'CFBundleDisplayName': location.stem,
             'CFBundleExecutable': location.stem, 'SteepServiceExecutable': service,
             'CFBundleURLTypes': [{'CFBundleURLSchemes': ['steep']}]}))
        return location

    def test_bundle_replacement_quiesces_after_build_and_rolls_back_inside_transaction(self):
        old = self.fake_app(self.app, 'old')
        order = []

        def stage(directory, *_):
            order.append('build')
            return self.fake_app(directory / self.app.name, 'new')

        with patch.object(build_app, '_build', side_effect=stage):
            with self.assertRaisesRegex(ValueError, 'activation'):
                with build_app.publish_bundle(self.app.parent, self.root / 'unused',
                                              before_publish=lambda: order.append('stop')) as published:
                    self.assertEqual(order, ['build', 'stop'])
                    self.assertEqual((published / 'Contents/Resources/runtime/VERSION').read_text(), 'new')
                    raise ValueError('activation')
            self.assertEqual((old / 'Contents/Resources/runtime/VERSION').read_text(), 'old')
            with build_app.publish_bundle(self.app.parent, self.root / 'unused') as published:
                self.assertEqual(published, self.app)
            self.assertEqual((self.app / 'Contents/Resources/runtime/VERSION').read_text(), 'new')
        self.assertEqual([p for p in self.app.parent.iterdir() if p.name.startswith('.runner-build')], [])

    def test_service_and_both_cli_names_use_the_signed_bundle(self):
        self.fake_app(self.app, 'test')
        deploy._write_controls()
        resources = self.app / 'Contents/Resources'
        plist = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(plist['Label'], BUNDLE_ID)
        self.assertEqual(plist['AssociatedBundleIdentifiers'], ['dev.steep.app'])
        self.assertEqual(SERVICE_NAME, 'OneSteep 后台服务')
        self.assertEqual(plist['ProgramArguments'], [str(resources / SERVICE_NAME), 'serve', '--execute'])
        for name in ('steep', 'ct'):
            alias = self.home / '.local/bin' / name
            control = self.dest / name
            self.assertEqual(alias.resolve(), control)
            self.assertEqual(stat.S_IMODE(control.stat().st_mode), 0o700)
            args = subprocess.check_output([str(alias), 'agents', 'argument with spaces'], text=True)
            self.assertEqual(args.splitlines(), ['steep', 'agents', 'argument with spaces'])
        self.assertFalse((self.dest / 'managed-install.json').exists())

    def test_upgrade_old_registration_and_reopen_without_restarting_service(self):
        resources = self.fake_app(self.app, 'new') / 'Contents/Resources'
        old = service_spec(self.dest, self.previous / 'Contents/Resources/Steep 后台服务')
        old.pop('AssociatedBundleIdentifiers')
        self.plist.parent.mkdir(parents=True)
        self.plist.write_bytes(plistlib.dumps(old))
        with patch('runner.deployment.subprocess.run') as launch:
            launch.return_value.returncode = 0
            register_service(self.dest, resources / SERVICE_NAME)
            self.assertEqual([call.args[0][1] for call in launch.call_args_list],
                             ['print', 'bootout', 'bootstrap'])
            launch.reset_mock()
            register_service(self.dest, resources / SERVICE_NAME)
            self.assertEqual([call.args[0][1] for call in launch.call_args_list], ['print'])
        self.assertEqual(plistlib.loads(self.plist.read_bytes()), service_spec(self.dest, resources / SERVICE_NAME))

    def test_renamed_service_does_not_replace_unrelated_registration(self):
        resources = self.fake_app(self.app, 'new') / 'Contents/Resources'
        self.plist.parent.mkdir(parents=True)
        config = service_spec(self.dest, resources / 'other')
        raw = plistlib.dumps(config)
        self.plist.write_bytes(raw)
        with patch('runner.deployment.subprocess.run') as launch, self.assertRaisesRegex(RunnerError, '登记信息不匹配'):
            register_service(self.dest, resources / SERVICE_NAME)
        self.assertEqual(self.plist.read_bytes(), raw)
        self.assertEqual(launch.call_count, 1)

    def test_status_and_source_launcher_recognize_old_and_new_bundles(self):
        script = Path(deploy.__file__).with_name('run.sh')
        for app, service in ((self.previous, 'Steep 后台服务'), (self.app, SERVICE_NAME)):
            resources = self.fake_app(app, 'test', service=service) / 'Contents/Resources'
            (resources / service).write_text('#!/bin/sh\nprintf "%s\\n" "$0" "$@"\n')
            for name in (service, 'runner'):
                with self.subTest(app=app.name, entry=name):
                    if name == 'runner':
                        (resources / service).rename(resources / name)
                        info = resources.parent / 'Info.plist'
                        previous = plistlib.loads(info.read_bytes())
                        previous.pop('SteepServiceExecutable')
                        info.write_bytes(plistlib.dumps(previous))
                    status = deploy.installation_status()
                    self.assertTrue(status['installed'])
                    self.assertEqual(status['app'], str(app))
                    self.assertEqual(status['launcher'], str(resources / name))
                    output = subprocess.check_output([str(script), 'runtime-info'], text=True)
                    self.assertEqual(output.splitlines(), [str(resources / name), 'runtime-info'])

    def test_old_ct_alias_is_replaced_and_foreign_command_is_preserved(self):
        self.fake_app(self.app, 'test')
        bin_dir = self.home / '.local/bin'
        bin_dir.mkdir(parents=True)
        alias = bin_dir / 'ct'
        alias.symlink_to(legacy_data_dir(self.home) / 'ct')
        launcher = self.app / 'Contents/Resources' / SERVICE_NAME
        install_launchers(self.dest, launcher)
        self.assertEqual(alias.resolve(), self.dest / 'ct')
        alias.unlink()
        alias.write_text('other command')
        with self.assertRaisesRegex(RunnerError, '其他命令'):
            install_launchers(self.dest, launcher)
        self.assertEqual(alias.read_text(), 'other command')

    def test_managed_directory_migrates_once_and_preserves_source(self):
        source = legacy_data_dir(self.home)
        source.mkdir(parents=True)
        marker = source / 'managed-install.json'
        marker.write_text(json.dumps({'workspace': str(self.workspace), 'shared_dir': str(self.shared),
                                      'data_dir': str(source)}))
        (source / 'device.json').write_text('identity')
        (source / 'artifacts').mkdir()
        (source / 'artifacts/report.md').write_text('report')
        connection = sqlite3.connect(source / 'runner.db')
        connection.execute('PRAGMA journal_mode=WAL')
        connection.execute('CREATE TABLE fixture (value TEXT)')
        connection.execute('INSERT INTO fixture VALUES (?)', ('committed in WAL',))
        connection.commit()
        try:
            self.assertEqual(migrate_legacy_install(self.dest), self.workspace)
            with closing(sqlite3.connect(self.dest / 'runner.db')) as migrated:
                self.assertEqual(migrated.execute('SELECT value FROM fixture').fetchall(), [('committed in WAL',)])
        finally:
            connection.close()
        self.assertEqual((self.dest / 'device.json').read_text(), 'identity')
        self.assertEqual((self.dest / 'artifacts/report.md').read_text(), 'report')
        self.assertEqual(sync_directory(self.dest), self.shared)
        self.assertTrue(marker.is_file())
        self.assertFalse((self.dest / marker.name).exists())
        (source / 'device.json').write_text('old copy altered')
        self.assertEqual(migrate_legacy_install(self.dest), self.workspace)
        self.assertEqual((self.dest / 'device.json').read_text(), 'identity')

    def test_migration_can_retry_after_invalid_binding_or_copy_failure(self):
        source = legacy_data_dir(self.home)
        source.mkdir(parents=True)
        marker = source / 'managed-install.json'
        marker.write_text(json.dumps({'workspace': str(self.workspace), 'data_dir': str(self.workspace)}))
        with self.assertRaisesRegex(RunnerError, '登记损坏'):
            migrate_legacy_install(self.dest)
        self.assertFalse(self.dest.exists())
        marker.write_text(json.dumps({'workspace': str(self.workspace)}))
        with patch('runner.legacy_install.shutil.copytree', side_effect=OSError('simulated')):
            with self.assertRaisesRegex(OSError, 'simulated'):
                migrate_legacy_install(self.dest)
        self.assertFalse(self.dest.exists())
        self.assertEqual(migrate_legacy_install(self.dest), self.workspace)
        self.assertEqual(sync_directory(self.dest), self.workspace / '.agent/automation/runner-sync')

    def test_existing_nonempty_target_is_kept(self):
        source = legacy_data_dir(self.home)
        source.mkdir(parents=True)
        self.dest.mkdir(parents=True)
        (self.dest / 'notes').write_text('current data')
        with self.assertRaisesRegex(RunnerError, '已有内容'):
            migrate_legacy_install(self.dest)
        self.assertEqual((self.dest / 'notes').read_text(), 'current data')

    def test_first_prepare_initializes_without_workspace_or_global_client_config(self):
        self.fake_app(self.app, 'test')
        with patch.object(standalone, 'RESOURCES', self.app / 'Contents/Resources'), \
                patch.object(standalone, 'register_service') as register:
            standalone.prepare(self.dest)
            initial = (self.dest / 'device.json').read_bytes()
            standalone.prepare(self.dest)
            self.assertEqual((self.dest / 'device.json').read_bytes(), initial)
            self.assertEqual(register.call_count, 2)
        self.assertEqual(sync_directory(self.dest), self.dest / 'local-sync')
        self.assertTrue((self.dest / 'local-sync/channel.key').is_file())
        self.assertEqual(list((self.dest / 'workspace').iterdir()), [])
        for path in ('.codex', '.claude', '.gemini'):
            self.assertFalse((self.home / path).exists())

    def test_legacy_environment_handles_new_precedence_and_warns_without_values(self):
        old_data_dir = LEGACY_ENV_PREFIX + 'RUNNER_DATA_DIR'
        old_task_id = LEGACY_ENV_PREFIX + 'TASK_ID'
        environment = {old_data_dir: 'sensitive-old',
                       'STEEP_RUNNER_DATA_DIR': 'sensitive-new', old_task_id: 'fixture-id'}
        warnings = io.StringIO()
        with redirect_stderr(warnings):
            normalize_environment(environment)
        self.assertEqual(environment, {'STEEP_RUNNER_DATA_DIR': 'sensitive-new', 'STEEP_TASK_ID': 'fixture-id'})
        self.assertIn(old_data_dir, warnings.getvalue())
        self.assertNotIn('sensitive-old', warnings.getvalue())

    def test_enable_service_requires_live_bundle_runtime(self):
        self.fake_app(self.app, 'test')
        initialize_local(self.dest, 'test')
        deploy._write_controls()
        resources = self.app / 'Contents/Resources'
        state = dict(service_ready=True, schema_version=2, tasks=[], runtime=dict(
            version='test', python=str(resources / 'python/bin/python3.12'), code=str(resources / 'runtime')))
        with patch.object(deploy, 'launchctl') as launch, patch.object(deploy, 'local_api', return_value=state), \
                patch.object(deploy.subprocess, 'run') as verify, redirect_stdout(io.StringIO()):
            launch.return_value.returncode = 0
            verify.return_value.returncode = 0
            deploy.enable_service(restart=False)
            state['runtime']['code'] = str(self.dest / 'app')
            with self.assertRaisesRegex(RunnerError, '在线后台'):
                deploy.enable_service(restart=False)

    def test_install_replaces_legacy_bundle_with_same_device_data(self):
        legacy = self.fake_app(self.app.with_name(LEGACY_APP_BUNDLE), 'old', LEGACY_BUNDLE_ID)
        source = legacy_data_dir(self.home)
        initialize_local(source, 'old device')
        old_identity = (source / 'device.json').read_bytes()

        def stage(directory, *_):
            return self.fake_app(directory / self.app.name, 'new')

        with patch.object(deploy.shutil, 'which', return_value='/fake/swiftc'), \
                patch.object(deploy, '_stage_python', return_value=self.root / 'python'), \
                patch.object(deploy, 'service_loaded', return_value=False), \
                patch.object(deploy, 'local_api', return_value={}), \
                patch.object(build_app, '_build', side_effect=stage), redirect_stdout(io.StringIO()) as output:
            deploy.install_runtime({'uv': '/fake/uv'})

        receipt = json.loads(output.getvalue())
        self.assertEqual(receipt['service_name'], 'OneSteep 后台服务')
        self.assertNotIn('runner', output.getvalue().lower())
        for name in ('steep', 'ct'):
            self.assertEqual(Path(receipt[name]).resolve(), self.dest / name)
        self.assertFalse(legacy.exists())
        self.assertEqual((self.app / 'Contents/Resources/runtime/VERSION').read_text(), 'new')
        plist = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(plist['ProgramArguments'][0], str(self.app / 'Contents/Resources' / SERVICE_NAME))
        self.assertEqual((self.dest / 'device.json').read_bytes(), old_identity)
        self.assertEqual((source / 'device.json').read_bytes(), old_identity)

    def test_steep_upgrade_preserves_device_and_cli_and_rolls_back_service_on_failure(self):
        self.fake_app(self.previous, '2.27.1', service='Steep 后台服务')
        old_entry = self.previous / 'Contents/Resources/Steep 后台服务'
        initialize_local(self.dest, 'old device')
        identity = (self.dest / 'device.json').read_bytes()
        self.plist.parent.mkdir(parents=True, exist_ok=True)
        self.plist.write_bytes(plistlib.dumps(service_spec(self.dest, old_entry)))
        install_launchers(self.dest, old_entry, self.home)
        (self.dest / 'VERSION').write_text('2.27.1')
        controls = deploy._control_values()
        old_files = build_app.bundle_hash(self.previous)
        calls = []

        def start(*, restart, verify_bundle=True):
            self.assertFalse(restart)
            entry = Path(plistlib.loads(self.plist.read_bytes())['ProgramArguments'][0])
            self.assertTrue(entry.is_file())
            calls.append(entry)
            if verify_bundle:
                self.assertFalse(self.previous.exists())
                self.assertEqual(entry, self.app / 'Contents/Resources' / SERVICE_NAME)
                raise RunnerError('模拟启动失败')
            self.assertFalse(self.app.exists())
            self.assertEqual(deploy._control_values(), controls)
            self.assertEqual(entry, old_entry)

        def stage(directory, *_):
            return self.fake_app(directory / build_app.APP_BUNDLE, '2.28.0')

        with patch.object(deploy.shutil, 'which', return_value='/fake/swiftc'), \
                patch.object(deploy, '_stage_python', return_value=self.root / 'python'), \
                patch.object(deploy, 'service_loaded', side_effect=[True, False, False]), \
                patch.object(deploy, 'stop_runner') as stop, patch.object(deploy, 'enable_service', side_effect=start), \
                patch.object(deploy, 'local_api', return_value={}), patch.object(build_app, '_build', side_effect=stage):
            with self.assertRaisesRegex(RunnerError, '模拟启动失败'):
                deploy.install_runtime({'uv': '/fake/uv'})
            stop.assert_called_once()
            self.assertEqual(len(calls), 2)
            self.assertEqual(build_app.bundle_hash(self.previous), old_files)
            self.assertEqual(deploy._control_values(), controls)
            self.assertFalse(self.app.exists())
            self.assertEqual((self.dest / 'device.json').read_bytes(), identity)
            with redirect_stdout(io.StringIO()) as output:
                deploy.install_runtime({'uv': '/fake/uv'})
        receipt = json.loads(output.getvalue())
        self.assertEqual(receipt['app'], str(self.app))
        self.assertEqual(receipt['version'], '2.28.0')
        self.assertEqual(receipt['service_launcher'], str(self.app / 'Contents/Resources' / SERVICE_NAME))
        self.assertFalse(self.previous.exists())
        self.assertEqual((self.dest / 'device.json').read_bytes(), identity)
        for name in ('steep', 'ct'):
            command = self.home / '.local/bin' / name
            self.assertIn(str(self.app / 'Contents/Resources' / SERVICE_NAME), command.read_text())
            self.assertEqual(subprocess.check_output([str(command), 'agents'], text=True), 'steep\nagents\n')

    def test_cache_hit_only_after_steep_bundle_was_migrated(self):
        self.fake_app(self.previous, '2.27.1', service='Steep 后台服务')

        def stage(directory, *_):
            return self.fake_app(directory / build_app.APP_BUNDLE, '2.28.0')

        with patch.object(build_app, '_build', side_effect=stage) as build, \
                patch.object(build_app.subprocess, 'run') as codesign:
            codesign.return_value.returncode = 0
            with build_app.publish_bundle(self.app.parent) as result:
                self.assertEqual(result, self.app)
                self.assertTrue(self.previous.is_dir())
            self.assertEqual(build.call_count, 1)
            with build_app.publish_bundle(self.app.parent, migrate_legacy=True):
                self.assertFalse(self.previous.exists())
            self.assertEqual(build.call_count, 2)
            with build_app.publish_bundle(self.app.parent, migrate_legacy=True):
                self.assertFalse(self.previous.exists())
            self.assertEqual(build.call_count, 2)
            self.assertEqual(codesign.call_count, 1)

    def test_renamed_install_rejects_unrelated_or_linked_bundles_before_stop(self):
        for name in ('Steep.app', 'OneSteep.app', LEGACY_APP_BUNDLE):
            with self.subTest(name=name):
                dest = self.root / name.removesuffix('.app')
                foreign = self.fake_app(dest / name, 'other', 'example.unrelated.app')
                before = build_app.bundle_hash(foreign)
                with patch.object(deploy, 'stop_runner') as stop, \
                        self.assertRaisesRegex(RuntimeError, '应用身份不匹配'):
                    with build_app.publish_bundle(dest, migrate_legacy=True, before_publish=stop):
                        self.fail('不应发布')
                stop.assert_not_called()
                self.assertEqual(build_app.bundle_hash(foreign), before)
                linked = self.root / ('link-' + name)
                linked.mkdir()
                (linked / name).symlink_to(foreign)
                with self.assertRaisesRegex(RuntimeError, '软链接'):
                    with build_app.publish_bundle(linked, migrate_legacy=True):
                        self.fail('不应发布')
                self.assertEqual(build_app.bundle_hash(foreign), before)

    def test_rename_rechecks_install_identity_after_build(self):
        def stage(directory, *_):
            self.fake_app(self.previous, 'unrelated', 'example.late-arrival')
            return self.fake_app(directory / build_app.APP_BUNDLE, '2.28.0')

        with patch.object(build_app, '_build', side_effect=stage), patch.object(deploy, 'stop_runner') as stop, \
                self.assertRaisesRegex(RuntimeError, '应用身份不匹配'):
            with build_app.publish_bundle(self.app.parent, migrate_legacy=True, before_publish=stop):
                self.fail('不应发布')
        stop.assert_not_called()
        self.assertTrue(self.previous.exists())
        self.assertFalse(self.app.exists())

    def test_release_requires_onesteep_executable_name_and_steep_scheme(self):
        app = self.fake_app(self.app, '2.28.0')
        metadata = app / 'Contents/Info.plist'
        original = plistlib.loads(metadata.read_bytes())
        with patch.object(package_app.subprocess, 'run') as verify:
            package_app.verify_app(app, '2.28.0')
            verify.assert_called_once()
            for field in ('CFBundleExecutable', 'CFBundleDisplayName', 'CFBundleName', 'CFBundleIdentifier',
                          'CFBundleURLTypes', 'SteepServiceExecutable'):
                with self.subTest(field=field):
                    bad = [] if field == 'CFBundleURLTypes' else 'Steep'
                    metadata.write_bytes(plistlib.dumps({**original, field: bad}))
                    with self.assertRaises(ValueError):
                        package_app.verify_app(app, '2.28.0')
            metadata.write_bytes(plistlib.dumps(original))
            (app / 'Contents/MacOS/OneSteep').chmod(0o644)
            with self.assertRaises(ValueError):
                package_app.verify_app(app, '2.28.0')
            verify.assert_called_once()

    def test_stale_steep_archive_falls_back_to_source_but_bad_current_archive_stops(self):
        release = self.root / 'release'
        release.mkdir()
        self.assertEqual(build_app.APP_NAME, 'OneSteep')
        self.assertEqual(build_app.APP_BUNDLE, 'OneSteep.app')
        (self.root / 'VERSION').write_text('2.28.0')
        (release / 'Steep-2.27.1.zip').write_bytes(b'old package')
        (release / 'LATEST').write_text('2.27.1 ' + '0' * 64)
        with patch.object(package_app, 'SOURCE', self.root):
            with package_app.staged_release(release) as fetched:
                self.assertIsNone(fetched)
            (release / 'LATEST').write_text('2.28.0 ' + '0' * 64)
            with package_app.staged_release(release) as fetched:
                self.assertIsNone(fetched)
            (release / 'OneSteep-2.28.0.zip').write_bytes(b'wrong package')
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                with package_app.staged_release(release):
                    self.fail('不应安装')
