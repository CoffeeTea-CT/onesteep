"""Remounts must preserve verified bindings without accepting a replacement volume."""
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from runner.util import RunnerError, process_lock
from runner.v2 import workspace_registry as registry
from runner.v2.workspace_role_workflows import CATALOG_DIR, read_for, write_for
from runner.v2.workspace_volume import volume_uuid


class WorkspaceVolumeTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.data = self.base / 'data'
        self.project = self.base / '原项目'
        self.project.mkdir()
        self.volume = str(uuid4())
        self.probe = self.enterContext(patch.object(registry, 'volume_uuid', return_value=self.volume))
        self.reg = self.reopen()
        self.file = self.reg.file

    def reopen(self):
        return registry.WorkspaceRegistry(self.data / 'workspace', self.data)

    def legacy(self, *, drift=0):
        info = self.project.stat()
        row = dict(id=f'ws-{uuid4()}', name=self.project.name, path=str(self.project), active=True,
                   device=info.st_dev + drift, inode=info.st_ino)
        self.file.write_text(json.dumps(dict(version=3, workspaces=[row], legacy_ids={'pm': row['id']})))
        return row

    def remount(self):
        directory = registry._directory

        def changed(path):
            device, inode, volume = directory(path)
            return device + 3, inode, volume

        return patch.object(registry, '_directory', changed)

    def test_verified_v3_keeps_old_drafts_and_workflow_catalog_across_remount(self):
        row = self.legacy()
        wid = row['id']
        binding = f"{row['device']}:{row['inode']}"
        info = self.project.stat()
        birth = getattr(info, 'st_birthtime_ns', getattr(info, 'st_birthtime', ''))
        identity = os.fsencode(self.project) + f'\0{binding}:{birth}'.encode()
        catalog = self.data / CATALOG_DIR / f'{wid}-{sha256(identity).hexdigest()[:32]}.json'
        catalog.parent.mkdir()
        catalog.write_text(json.dumps(dict(version=1, workflows=[dict(id='old', title='流程', path='old.md')])))
        (self.project / 'old.md').write_text('未改动的流程')
        upgraded = self.reopen()
        self.assertEqual(upgraded.binding(wid), binding)
        before = self.file.read_bytes()
        self.assertEqual(json.loads(before)['workspaces'][0]['volume_uuid'], self.volume)
        with self.remount():
            for reg in (upgraded, self.reopen()):
                self.assertEqual(reg.legacy_ids['pm'], wid)
                self.assertEqual(reg.list(include_binding=True)[0]['binding'], binding)
                self.assertEqual(reg.for_path(self.project / 'old.md')['id'], wid)
                self.assertEqual(reg.find_by_label(self.project.name)['id'], wid)
                self.assertEqual(read_for(reg, wid, 'old')['document']['content'], '未改动的流程')
        self.assertEqual(self.file.read_bytes(), before)

    def test_active_and_detached_new_bindings_on_same_volume(self):
        parent = self.reg.bind(str(self.base / 'nested'), create=True)
        child = str(self.base / 'nested/child')
        wid = self.reg.bind(child, create=True)['id']
        token = self.reg.binding(wid)
        initial = read_for(self.reg, wid)
        write_for(self.reg, dict(workspace=wid, action='create', id='check', title='检查',
                                 revision=initial['revision'], content='检查清单'))
        with self.remount():
            reg = self.reopen()
            self.assertEqual(reg.for_path(child)['id'], wid)
            self.assertEqual(read_for(reg, wid, 'check')['document']['content'], '检查清单')
            reg.unbind(wid)
            self.assertIsNone(self.reopen().for_path(child))
            self.assertEqual(reg.list(), [parent])
            self.assertEqual(reg.bind(child)['id'], wid)
            self.assertEqual(reg.binding(wid), token)

    def test_reused_device_and_inode_do_not_authorize_another_volume(self):
        wid = self.reg.bind(str(self.project))['id']
        binding = self.reg.binding(wid)
        self.probe.return_value = str(uuid4())
        self.assertIsNone(self.reg.get(wid))
        self.assertIsNone(self.reopen().for_path(self.project))
        self.assertEqual(self.reg.bind(str(self.project))['id'], wid)
        self.assertNotEqual(self.reg.binding(wid), binding)

    def test_uuid_failure_cannot_downgrade_a_known_binding(self):
        row = self.legacy()
        reg = self.reopen()
        self.probe.return_value = None
        for active in (True, False):
            if not active:
                reg.unbind(row['id'])
            before = self.file.read_bytes()
            self.assertEqual(self.reopen().list(), [])
            with self.assertRaises(RunnerError):
                reg.bind(str(self.project))
            self.assertEqual(self.file.read_bytes(), before)

    def test_unverified_legacy_row_is_never_adopted_by_inode_alone(self):
        self.legacy(drift=-1)
        before = self.file.read_bytes()
        self.assertEqual(self.reopen().list(), [])
        self.assertEqual(self.file.read_bytes(), before)

    def test_volume_unavailable_on_first_use_keeps_old_strict_check(self):
        self.probe.return_value = None
        wid = self.reg.bind(str(self.project))['id']
        self.assertIsNotNone(self.reopen().get(wid))
        with self.remount():
            self.assertIsNone(self.reopen().get(wid))

    def test_concurrent_or_failed_upgrade_retries_without_losing_registration(self):
        row = self.legacy()
        before = self.file.read_bytes()
        for blocked in (process_lock(self.reg.write_lock), patch.object(registry, 'atomic', side_effect=OSError())):
            with blocked:
                self.assertIsNotNone(self.reopen().get(row['id']))
            self.assertEqual(self.file.read_bytes(), before)
        self.reopen()
        with self.remount():
            self.assertIsNotNone(self.reopen().get(row['id']))

    def test_symlink_in_parent_chain_cannot_restore_a_moved_workspace(self):
        parent = self.base / 'parent'
        child = parent / 'child'
        child.mkdir(parents=True)
        self.reg.bind(str(child))
        moved = parent.rename(self.base / 'moved')
        parent.symlink_to(moved, target_is_directory=True)
        self.assertEqual(self.reopen().list(), [])

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS volume attributes')
    def test_native_macos_volume_reader(self):
        fd = os.open(self.project, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        value = volume_uuid(fd)
        self.assertTrue(value)
        self.assertEqual(volume_uuid(fd), value)
        self.assertIsNone(volume_uuid(-1))
