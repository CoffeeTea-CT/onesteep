from legacy_task_fixtures import historical_task
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from runner.archive import compact, read_archive
from runner.store import Store
from runner.sync import Sync, device_identity
from runner.util import RunnerError, canonical, digest


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.shared = self.root / "shared"
        self.stores = []
        self.a_store, self.a_sync = self.make_member("A")
        self.a_sync.initialize()
        self.b_store = None
        self.b_sync = None

    def tearDown(self):
        for store in self.stores:
            store.db.close()
        self.temp.cleanup()

    def make_member(self, name):
        local = self.root / ("local-" + name.lower())
        store = Store(local, device_identity(local, name))
        self.stores.append(store)
        return store, Sync(store, self.shared, workspace_id="archive-test")

    def register_b(self):
        if self.b_store is None:
            self.b_store, self.b_sync = self.make_member("B")
            self.b_sync.register()
        return self.b_store, self.b_sync

    def create_progress_packages(self, count):
        task_ids = []
        for index in range(count):
            task = historical_task(self.a_store, f"Archive {index}")
            task_ids.append(task["id"])
            self.a_sync.publish()
        return task_ids

    def test_compact_archives_old_progress_and_new_device_restores_then_handoffs(self):
        task_ids = self.create_progress_packages(6)
        original = list((self.shared / "bundles").glob("*.bundle"))
        self.assertGreaterEqual(len(original), 6)
        self.assertTrue(all(self.a_sync.decode(path.read_bytes())[0]["kind"] == "progress" for path in original))

        result = compact(self.a_sync, keep_recent=2, minimum=4)

        self.assertEqual(result["archived_files"], len(original) - 2)
        self.assertEqual(len(list((self.shared / "bundles").glob("*.bundle"))), 2)
        archives = list((self.shared / "archives").glob("*.pack"))
        self.assertEqual(len(archives), 1)

        b_store, b_sync = self.make_member("B")
        self.b_store, self.b_sync = b_store, b_sync
        self.assertEqual(b_store.tasks(), [])
        b_sync.register()
        self.assertEqual({task["id"] for task in b_store.tasks()}, set(task_ids))
        self.assertEqual(b_store.meta("ownership")["owner"], self.a_store.device["id"])
        self.assertEqual(b_store.meta("ownership")["epoch"], self.a_store.owner()["epoch"])
        self.assertEqual(b_store.meta("owner_history"), self.a_store.meta("owner_history"))
        self.assertFalse(b_store.owner()["can_execute"])

        self.a_sync.publish(target=b_store.device["id"])
        handoff = b_sync.sync()
        self.assertEqual(handoff["errors"], [])
        self.assertTrue(b_store.owner()["can_execute"])
        b_store.guard()
        self.assertEqual(set(task_ids), {row["id"] for row in b_store.tasks()})

    def test_repeated_compact_below_threshold_preserves_all_bundles(self):
        self.create_progress_packages(2)
        before = {path.name: path.read_bytes() for path in (self.shared / "bundles").glob("*.bundle")}
        self.assertLess(len(before), 4)

        first = compact(self.a_sync, keep_recent=2, minimum=4)
        second = compact(self.a_sync, keep_recent=2, minimum=4)

        self.assertEqual(first["archived_files"], 0)
        self.assertEqual(second["archived_files"], 0)
        after = {path.name: path.read_bytes() for path in (self.shared / "bundles").glob("*.bundle")}
        self.assertEqual(after, before)
        self.assertEqual(list((self.shared / "archives").glob("*.pack")) if (self.shared / "archives").exists() else [], [])

    def test_quota_failure_keeps_every_original_bundle(self):
        self.create_progress_packages(6)
        before = {path.name: path.read_bytes() for path in (self.shared / "bundles").glob("*.bundle")}
        self.a_sync.quota = 1

        with self.assertRaises(RunnerError):
            compact(self.a_sync, keep_recent=2, minimum=4)

        after = {path.name: path.read_bytes() for path in (self.shared / "bundles").glob("*.bundle")}
        self.assertEqual(after, before)
        self.assertFalse((self.shared / "archives").exists())

    def test_tampered_archive_pauses_sync_without_importing_any_tasks(self):
        b_store, b_sync = self.register_b()
        initial_head = b_store.meta("head")
        self.create_progress_packages(5)
        compact(self.a_sync, keep_recent=2, minimum=4)
        archive = next((self.shared / "archives").glob("*.pack"))
        damaged = bytearray(archive.read_bytes())
        damaged[-1] ^= 1
        archive.write_bytes(damaged)

        result = b_sync.sync()

        self.assertTrue(result["errors"])
        self.assertTrue(b_store.meta("paused"))
        self.assertEqual(b_store.meta("head"), initial_head)
        self.assertEqual(b_store.tasks(), [])
        self.assertFalse(b_store.owner()["can_execute"])

    def test_compact_rejects_unknown_bundle_path_without_removing_files(self):
        self.create_progress_packages(6)
        before = {path.name: path.read_bytes() for path in (self.shared / "bundles").glob("*.bundle")}
        unknown = self.shared / "bundles" / "unexpected.bundle"
        unknown.write_bytes(b"not a recognized package")

        with self.assertRaises(RunnerError):
            compact(self.a_sync, keep_recent=0, minimum=1)

        after = {path.name: path.read_bytes() for path in (self.shared / "bundles").glob("*.bundle")}
        self.assertEqual({name: raw for name, raw in after.items() if name != unknown.name}, before)
        self.assertEqual(after[unknown.name], b"not a recognized package")
        self.assertFalse((self.shared / "archives").exists())

    def test_archive_reader_rejects_unsafe_zip_entry_name(self):
        member_name = "../outside.bundle"
        member_content = b"fixture package"
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
            archive.writestr("manifest.json", canonical({member_name: digest(member_content)}))
            archive.writestr(member_name, member_content)
        raw = buffer.getvalue()
        path = self.shared / (digest(raw) + ".pack")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)

        with self.assertRaises(RunnerError):
            read_archive(path)


if __name__ == "__main__":
    unittest.main()
