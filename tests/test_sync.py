import queue
import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import runner.sync as sync_module
from runner.store import Store
from runner.sync import (Sync, device_identity, get_sync_directory,
                         prepare_sync_directory, set_sync_directory, sync_directory)
from runner.util import RunnerError, canonical, digest, now, uid


class SyncTests(unittest.TestCase):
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
        device = device_identity(local, name)
        store = Store(local, device)
        self.stores.append(store)
        return store, Sync(store, self.shared, workspace_id="test-workspace")

    def register_b(self):
        if self.b_store is None:
            self.b_store, self.b_sync = self.make_member("B")
            self.b_sync.register()
        return self.b_store, self.b_sync

    def new_b(self):
        if self.b_store is None:
            self.b_store, self.b_sync = self.make_member("B")
        return self.b_store, self.b_sync

    def seed_archived_task(self, store, task_id, title, *, status="queued", artifact=None, goal=""):
        with store.tx():
            task = {"id": task_id, "title": title, "goal": goal, "status": status,
                    "updated_at": now(), "source_artifacts": [], "intermediate_artifacts": [],
                    "artifacts": [store.artifact_meta(artifact)] if artifact else []}
            store.db.execute("INSERT INTO tasks VALUES (?, ?)", (task_id, canonical(task)))
            store.setmeta("dirty", True)
        return task

    def complete_with_artifact(self, store, task_id, content):
        artifact = {
            "id": uid(),
            "name": task_id + ".md",
            "sha256": digest(content.encode()),
            "content": content,
            "verification": "test fixture",
        }
        return self.seed_archived_task(store, task_id, task_id, status="succeeded", artifact=artifact)

    def test_progress_and_handoff_round_trip_replicates_tasks_once(self):
        b_store, b_sync = self.register_b()
        first = self.seed_archived_task(self.a_store, "a-task", "A 创建的任务")
        self.a_sync.publish()

        result = b_sync.sync()
        self.assertEqual(result["errors"], [])
        self.assertEqual([task["id"] for task in b_store.tasks()], [first["id"]])
        with self.assertRaises(RunnerError):
            b_store.guard()

        repeated = b_sync.sync()
        self.assertEqual(repeated["errors"], [])
        self.assertEqual([task["id"] for task in b_store.tasks()], [first["id"]])

        self.a_sync.publish(target=b_store.device["id"])
        with self.assertRaises(RunnerError):
            self.a_store.guard()
        b_sync.sync()
        b_store.guard()

        second = self.seed_archived_task(b_store, "b-task", "B 创建的任务")
        b_sync.publish()
        a_result = self.a_sync.sync()
        self.assertEqual(a_result["errors"], [])
        self.assertIn(second["id"], {task["id"] for task in self.a_store.tasks()})

        b_sync.publish(target=self.a_store.device["id"])
        with self.assertRaises(RunnerError):
            b_store.guard()
        self.a_sync.sync()
        self.a_store.guard()
        self.a_store.guard()

    def test_concurrent_handoffs_to_two_devices_choose_only_one_owner(self):
        b_store, b_sync = self.register_b()
        c_store, c_sync = self.make_member("C")
        c_sync.register()
        gate = threading.Barrier(3)
        results = queue.Queue()
        targets = [b_store.device["id"], c_store.device["id"]]

        def request_handoff(target):
            try:
                gate.wait(timeout=5)
                self.a_sync.publish(target=target)
                results.put(("success", target, None))
            except RunnerError as error:
                results.put(("rejected", target, error))
            except BaseException as error:
                results.put(("unexpected", target, error))

        workers = [threading.Thread(target=request_handoff, args=(target,)) for target in targets]
        for worker in workers:
            worker.start()
        gate.wait(timeout=5)
        for worker in workers:
            worker.join(timeout=5)
        self.assertTrue(all(not worker.is_alive() for worker in workers), "并发交接线程未结束")
        outcomes = [results.get(timeout=1) for _ in workers]

        self.assertEqual(sorted(item[0] for item in outcomes), ["rejected", "success"])
        self.assertFalse(any(item[0] == "unexpected" for item in outcomes))
        winner = next(item[1] for item in outcomes if item[0] == "success")
        handoffs = [
            data
            for path in (self.shared / "bundles").glob("*.bundle")
            for data, _ in [self.a_sync.decode(path.read_bytes())]
            if data["kind"] == "handoff"
        ]
        self.assertEqual(len(handoffs), 1)
        self.assertEqual(handoffs[0]["ownership"]["owner"], winner)
        self.assertFalse(self.a_store.owner()["can_execute"])

        self.assertEqual(b_sync.sync()["errors"], [])
        self.assertEqual(c_sync.sync()["errors"], [])
        winner_store = b_store if b_store.device["id"] == winner else c_store
        loser_store = c_store if winner_store is b_store else b_store
        self.assertTrue(winner_store.owner()["can_execute"])
        self.assertFalse(loser_store.owner()["can_execute"])
        winner_store.guard()
        with self.assertRaises(RunnerError):
            loser_store.guard()

    def test_handoff_replicates_archived_running_task_without_resuming_it(self):
        b_store, b_sync = self.register_b()
        task = self.seed_archived_task(self.a_store, "old-running", "迁移前运行中的任务", status="running")
        with self.a_store.tx():
            self.a_store.setmeta("active_process", {"pid": 123})
            self.a_store.db.execute("INSERT INTO actions VALUES (?, ?)",
                                    ("old-action", canonical({"id": "old-action", "state": "pending"})))

        self.a_sync.publish(target=b_store.device["id"])
        self.assertEqual(b_sync.sync()["errors"], [])
        self.assertTrue(b_store.owner()["can_execute"])
        self.assertEqual(b_store.task(task["id"]), task)
        self.assertEqual(self.a_store.task(task["id"]), task)

    def test_tampered_bundle_is_not_imported_and_pauses_sync(self):
        b_store, b_sync = self.register_b()
        original_head = b_store.meta("head")
        task = self.seed_archived_task(self.a_store, "tampered-task", "篡改包任务")
        self.a_sync.publish()
        bundle = self.shared / "bundles" / (self.a_store.meta("head") + ".bundle")
        damaged = bytearray(bundle.read_bytes())
        damaged[-1] ^= 1
        bundle.write_bytes(damaged)

        result = b_sync.sync()

        self.assertTrue(result["errors"])
        self.assertTrue(b_store.meta("paused"))
        self.assertEqual(b_store.meta("head"), original_head)
        self.assertNotIn(task["id"], {item["id"] for item in b_store.tasks()})

    def test_package_with_missing_parent_is_not_imported_and_pauses_sync(self):
        parent = self.a_store.meta("head")
        task = self.seed_archived_task(self.a_store, "missing-parent-task", "缺失父包任务")
        self.a_sync.publish()
        child_id = self.a_store.meta("head")
        (self.shared / "bundles" / (parent + ".bundle")).unlink()

        b_store, b_sync = self.new_b()
        b_sync.register()
        result = b_store.meta("sync")

        self.assertTrue(result["errors"])
        self.assertTrue(b_store.meta("paused"))
        self.assertIsNone(b_store.meta("head"))
        self.assertNotEqual(child_id, b_store.meta("head"))
        self.assertNotIn(task["id"], {item["id"] for item in b_store.tasks()})

    def test_two_bundles_with_same_parent_are_not_imported_and_pause_sync(self):
        b_store, b_sync = self.register_b()
        parent = self.a_store.meta("head")
        task = self.seed_archived_task(self.a_store, "fork-task", "分叉包任务")
        self.a_sync.publish()

        source_path = self.shared / "bundles" / (self.a_store.meta("head") + ".bundle")
        branch, _ = self.a_sync.decode(source_path.read_bytes())
        branch = {**branch, "id": uid(), "parent": parent}
        branch_path = self.shared / "bundles" / (branch["id"] + ".bundle")
        branch_path.write_bytes(self.a_sync.encode(branch))

        result = b_sync.sync()

        self.assertTrue(result["errors"])
        self.assertTrue(b_store.meta("paused"))
        self.assertEqual(b_store.meta("head"), parent)
        self.assertNotIn(task["id"], {item["id"] for item in b_store.tasks()})

    def test_quota_failure_keeps_handoff_pending_and_republishing_recovers(self):
        b_store, b_sync = self.register_b()
        task = self.seed_archived_task(self.a_store, "quota-task", "容量限制任务")
        self.a_sync.publish()
        b_sync.sync()
        old_head = self.a_store.meta("head")
        self.a_sync.quota = 1

        with self.assertRaises(RunnerError):
            self.a_sync.publish(target=b_store.device["id"])

        pending = self.a_store.meta("pending_package")
        self.assertIsNotNone(pending)
        self.assertEqual(self.a_store.meta("head"), old_head)
        with self.assertRaises(RunnerError):
            self.a_store.guard()

        self.a_sync.quota = 1024 * 1024 * 1024
        self.a_sync.publish_pending()
        self.assertIsNone(self.a_store.meta("pending_package"))
        self.assertEqual(self.a_store.meta("head"), pending["id"])
        result = b_sync.sync()

        self.assertEqual(result["errors"], [])
        self.assertIn(task["id"], {item["id"] for item in b_store.tasks()})
        b_store.guard()

    def test_existing_channel_must_be_joined_instead_of_reinitialized(self):
        channel_before = self.a_sync.channel.read_bytes()
        key_before = self.a_sync.keypath.read_bytes()
        b_store, b_sync = self.new_b()

        with self.assertRaises(RunnerError):
            b_sync.initialize()

        self.assertEqual(self.a_sync.channel.read_bytes(), channel_before)
        self.assertEqual(self.a_sync.keypath.read_bytes(), key_before)
        self.assertEqual(self.a_sync.config()["root_device"]["id"], self.a_store.device["id"])
        b_sync.register()
        self.assertEqual(b_store.meta("ownership")["owner"], self.a_store.device["id"])
        self.assertFalse(b_store.owner()["can_execute"])

    def test_non_owner_cannot_publish_or_handoff(self):
        b_store, b_sync = self.register_b()
        with self.assertRaises(RunnerError):
            b_sync.publish()
        with self.assertRaises(RunnerError):
            b_sync.publish(target=self.a_store.device["id"])
        self.assertFalse(b_store.owner()["can_execute"])
        self.assertEqual(b_store.tasks(), [])
        self.assertEqual(b_store.meta("pending_requests", {}), {})

    def test_same_artifact_content_is_stored_once_and_hydrated_with_matching_hash(self):
        b_store, b_sync = self.register_b()
        content = "两项任务共享的分析交付内容。"
        expected_hash = digest(content.encode())
        first = self.complete_with_artifact(self.a_store, "artifact-task-1", content)
        second = self.complete_with_artifact(self.a_store, "artifact-task-2", content)
        self.assertEqual(self.a_store.db.execute("SELECT COUNT(*) FROM artifact_objects").fetchone()[0], 1)

        self.a_sync.publish()

        objects = list((self.shared / "objects").glob("*.object"))
        self.assertEqual(len(objects), 1)
        self.assertEqual(objects[0].stem, expected_hash)

        result = b_sync.sync()

        self.assertEqual(result["errors"], [])
        imported = {task["id"]: task for task in b_store.tasks()}
        self.assertEqual(set(imported), {first["id"], second["id"]})
        for task in imported.values():
            artifact = task["artifacts"][0]
            self.assertEqual(b_store.artifact_content(artifact), content)
            self.assertNotIn("content", artifact)
            self.assertEqual(artifact["sha256"], expected_hash)

    def test_handoff_waits_for_missing_artifact_object_then_imports(self):
        b_store, b_sync = self.register_b()
        content = "交接时必须完整带到另一台设备的内容。"
        expected_hash = digest(content.encode())
        task = self.complete_with_artifact(self.a_store, "handoff-artifact", content)
        old_head = self.a_store.meta("head")

        self.a_sync.publish(target=b_store.device["id"])
        self.assertFalse(self.a_store.owner()["can_execute"])
        object_path = self.shared / "objects" / (expected_hash + ".object")
        object_bytes = object_path.read_bytes()
        object_path.unlink()

        incomplete = b_sync.sync()

        self.assertTrue(incomplete["errors"])
        self.assertEqual(b_store.meta("head"), old_head)
        self.assertFalse(b_store.owner()["can_execute"])
        with self.assertRaises(RunnerError):
            b_store.guard()
        self.assertEqual(b_store.tasks(), [])

        object_path.write_bytes(object_bytes)
        recovered = b_sync.sync()

        self.assertEqual(recovered["errors"], [])
        self.assertTrue(b_store.owner()["can_execute"])
        b_store.guard()
        imported = b_store.task(task["id"])
        self.assertEqual(b_store.artifact_content(imported["artifacts"][0]), content)
        self.assertNotIn("content", imported["artifacts"][0])
        self.assertEqual(imported["artifacts"][0]["sha256"], expected_hash)

    def test_repeated_sync_skips_unchanged_bundles_but_detects_received_bundle_tampering(self):
        b_store, b_sync = self.register_b()
        task = self.seed_archived_task(self.a_store, "cache-task", "缓存验收任务")
        self.a_sync.publish()
        bundle = self.shared / "bundles" / (self.a_store.meta("head") + ".bundle")

        first = b_sync.sync()
        self.assertEqual(first["errors"], [])
        self.assertIn(task["id"], {item["id"] for item in b_store.tasks()})

        original_decode = b_sync.decode
        decoded_kinds = []

        def record_package_decode(raw):
            data, public = original_decode(raw)
            if data.get("kind") in {"progress", "handoff"}:
                decoded_kinds.append(data["kind"])
            return data, public

        b_sync.decode = record_package_decode
        try:
            second = b_sync.sync()
        finally:
            b_sync.decode = original_decode

        self.assertEqual(second["errors"], [])
        self.assertEqual(decoded_kinds, [])

        damaged = bytearray(bundle.read_bytes())
        damaged[-1] ^= 1
        bundle.write_bytes(damaged)
        tampered = b_sync.sync()

        self.assertTrue(tampered["errors"])
        self.assertTrue(any(bundle.name in error for error in tampered["errors"]))
        self.assertTrue(b_store.meta("paused"))
        self.assertIn(task["id"], {item["id"] for item in b_store.tasks()})

    def test_changed_channel_key_blocks_config_publish_and_handoff(self):
        b_store, _ = self.register_b()
        self.seed_archived_task(self.a_store, "key-change-task", "密钥轮换验收")
        old_head = self.a_store.meta("head")
        bundle_names = {path.name for path in (self.shared / "bundles").glob("*.bundle")}
        new_key = b"\x00" * 32
        if new_key == self.a_sync.keypath.read_bytes():
            new_key = b"\x01" * 32
        self.a_sync.keypath.write_bytes(new_key)

        with self.assertRaises(RunnerError):
            self.a_sync.config()
        with self.assertRaises(RunnerError):
            self.a_sync.publish()
        with self.assertRaises(RunnerError):
            self.a_sync.publish(target=b_store.device["id"])

        self.assertEqual(self.a_store.meta("head"), old_head)
        self.assertEqual(self.a_store.owner()["owner"], self.a_store.device["id"])
        self.assertFalse(self.a_store.owner()["can_execute"])
        self.assertEqual({path.name for path in (self.shared / "bundles").glob("*.bundle")}, bundle_names)

    def test_rename_device_changes_only_display_name_and_updates_root_listing(self):
        b_store, b_sync = self.register_b()
        original = dict(self.a_store.device)

        renamed = self.a_sync.rename_device("A 的新显示名")

        self.assertEqual(renamed["id"], original["id"])
        self.assertEqual(renamed["public"], original["public"])
        self.assertEqual(self.a_store.device["private"], original["private"])
        persisted = device_identity(self.a_store.directory, "ignored-name")
        self.assertEqual(persisted["id"], original["id"])
        self.assertEqual(persisted["public"], original["public"])
        self.assertEqual(persisted["private"], original["private"])
        self.assertEqual(persisted["name"], "A 的新显示名")
        self.assertEqual(len(list((self.shared / "devices").glob("*.device"))), 2)

        devices = b_sync.devices()
        self.assertEqual(devices[original["id"]]["name"], "A 的新显示名")
        self.assertEqual(devices[original["id"]]["public"], original["public"])
        self.assertFalse(b_store.owner()["can_execute"])

    def test_archive_only_directory_cannot_be_initialized_over(self):
        archive_only = self.root / "archive-only"
        archive_dir = archive_only / "archives"
        archive_dir.mkdir(parents=True)
        archive = archive_dir / ("a" * 64 + ".pack")
        archive.write_bytes(b"existing archive bytes")
        sync = Sync(self.a_store, archive_only, workspace_id="must-not-replace-archive")

        with self.assertRaises(RunnerError):
            sync.initialize()

        self.assertFalse((archive_only / "channel.json").exists())
        self.assertFalse((archive_only / "channel.key").exists())
        self.assertEqual(archive.read_bytes(), b"existing archive bytes")

    def test_oversized_handoff_state_is_rejected_before_relinquishing_execution(self):
        b_store, _ = self.register_b()
        self.seed_archived_task(self.a_store, "oversized-state", "超大状态", goal="x" * 8192)
        old_head = self.a_store.meta("head")
        bundle_names = {path.name for path in (self.shared / "bundles").glob("*.bundle")}

        with patch.object(sync_module, "MAX_PACKAGE", 2048):
            with self.assertRaisesRegex(RunnerError, "状态包过大"):
                self.a_sync.publish(target=b_store.device["id"])

        self.assertTrue(self.a_store.owner()["can_execute"])
        self.assertEqual(self.a_store.meta("head"), old_head)
        self.assertIsNone(self.a_store.meta("pending_package"))
        self.assertEqual({path.name for path in (self.shared / "bundles").glob("*.bundle")}, bundle_names)
        self.assertTrue(all(
            self.a_sync.decode(path.read_bytes())[0]["kind"] != "handoff"
            for path in (self.shared / "bundles").glob("*.bundle")
        ))
        self.assertFalse(b_store.owner()["can_execute"])


class SyncDirectoryTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory(prefix="steep-sync-test-")
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.data = self.root / "data"
        sync_module.initialize_local(self.data, "test device")

    def test_move_to_shared_and_back_preserves_channel_keys_and_history(self):
        original = sync_directory(self.data)
        external = self.root / "external"
        self.assertIsNone(get_sync_directory(self.data))
        identity = (original / "channel.key").read_bytes()
        changed = set_sync_directory(self.data, str(external))
        self.assertEqual(changed, str(external.resolve()))
        self.assertFalse(external.exists())
        self.assertEqual(prepare_sync_directory(self.data), external.resolve())
        self.assertEqual((external / "channel.key").read_bytes(), identity)
        device = device_identity(self.data, "test device")
        store = Store(self.data, device)
        try:
            with store.tx():
                store.setmeta("dirty", True)
            Sync(store, external).publish()
        finally:
            store.db.close()
        self.assertGreater(len(list((external / "bundles").glob("*.bundle"))),
                           len(list((original / "bundles").glob("*.bundle"))))
        set_sync_directory(self.data, None)
        self.assertEqual(prepare_sync_directory(self.data), original.resolve())
        self.assertEqual(sorted(p.name for p in (external / "bundles").glob("*.bundle")),
                         sorted(p.name for p in (original / "bundles").glob("*.bundle")))
        self.assertEqual((original / "channel.key").read_bytes(), identity)

    def test_two_settings_before_restart_use_original_active_channel(self):
        interim = self.root / "interim"
        target = self.root / "target"
        set_sync_directory(self.data, str(interim))
        set_sync_directory(self.data, str(target))
        self.assertEqual(prepare_sync_directory(self.data), target.resolve())
        self.assertTrue((target / "channel.key").is_file())
        self.assertFalse(interim.exists())

    def test_foreign_channel_and_nested_paths_are_rejected(self):
        other = self.root / "other-data"
        sync_module.initialize_local(other, "other")
        for path in (str(sync_directory(other)), str(self.data), "relative"):
            with self.subTest(path=path), self.assertRaises(RunnerError):
                set_sync_directory(self.data, path)
        self.assertIsNone(get_sync_directory(self.data))


if __name__ == "__main__":
    unittest.main()
