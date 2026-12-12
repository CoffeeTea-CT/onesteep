from legacy_task_fixtures import historical_task
import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from runner.store import Store
from runner.sync import Sync, device_identity
from runner.util import RunnerError, canonical, digest, uid


class TakeoverTests(unittest.TestCase):
    """临时目录内验证显式接管及authority分叉处理。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.shared = self.root / "shared"
        self.stores = []
        self.a_store, self.a_sync = self.make_member("A")
        self.a_sync.initialize()

    def test_backup_restore_preserves_progress_after_takeover(self):
        from runner.backup import create_backup, restore_backup
        b_store,b_sync=self.register_member("B")
        self.takeover(b_sync,"backup-owner")
        late=self.submit(b_store,"late-after-switch")
        b_sync.publish()
        path=self.root/"backup.ctbackup";password="takeover-backup-test-password"
        create_backup(b_store,path,password)
        destination=self.root/"restored-C"
        restore_backup(path,destination,password,"C")
        restored=Store(destination,device_identity(destination,"C"));self.stores.append(restored)
        Sync(restored,self.shared).register()
        self.assertEqual(restored.meta("head"),b_store.meta("head"))
        self.assertEqual(restored.task(late["id"])["title"],late["title"])
        self.assertEqual(restored.meta("authority_snapshot_id"),b_store.meta("authority_snapshot_id"))
        self.assertFalse(restored.owner()["can_execute"])

    def tearDown(self):
        for store in self.stores:
            store.db.close()
        self.temp.cleanup()

    def make_member(self, name):
        local = self.root / ("local-" + name.lower() + "-" + str(len(self.stores)))
        store = Store(local, device_identity(local, name))
        self.stores.append(store)
        return store, Sync(store, self.shared, workspace_id="takeover-test-workspace")

    def register_member(self, name):
        store, sync = self.make_member(name)
        sync.register()
        return store, sync

    def submit(self, store, request_id, title=None):
        return historical_task(store, title or request_id)

    def complete_with_artifact(self, store, request_id, content):
        return historical_task(store, request_id, status="succeeded", content=content)

    def set_task_fields(self, store, task_id, **fields):
        with store.tx():
            task = store.task(task_id)
            task.update(fields)
            store.db.execute("UPDATE tasks SET body=? WHERE id=?", (canonical(task), task_id))
            store.setmeta("dirty", True)

    def add_unverified_action(self, store, task_id):
        action = {
            "id": uid(),
            "kind": "new_markdown",
            "parameters": {"task_id": task_id, "relative_path": "draft.md"},
            "state": "prepared",
            "device_id": store.device["id"],
        }
        with store.tx():
            store.db.execute("INSERT INTO actions VALUES (?,?)", (action["id"], canonical(action)))
            store.setmeta("dirty", True)
        return action

    def takeover(self, sync, request_id):
        state = sync.takeover_state()
        self.assertTrue(state["can_switch"], state.get("reason"))
        self.assertRegex(state["token"], r"^[0-9a-f]{64}$")
        return sync.takeover(request_id, state["token"])

    def authority_records(self, sync):
        records = {}
        directory = sync.shared / "authority"
        if not directory.is_dir():
            return records
        for path in directory.glob("*.authority"):
            record, _ = sync.decode(path.read_bytes())
            self.assertEqual(path.stem, record["id"])
            records[record["id"]] = record
        return records

    def assert_bundle_authorities(self, sync):
        records = self.authority_records(sync)
        self.assertTrue(records, "authority目录应包含至少一个签名控制记录")
        for path in (sync.shared / "bundles").glob("*.bundle"):
            package, _ = sync.decode(path.read_bytes())
            if package.get("kind") in {"progress", "handoff"}:
                self.assertIn("authority_id", package)
                if package["authority_id"] is not None:
                    self.assertIn(package["authority_id"], records)

    def test_registered_replica_can_take_over_and_old_work_is_frozen(self):
        b_store, b_sync = self.register_member("B")

        completed = self.complete_with_artifact(self.a_store, "completed", "完成结果正文")
        running = self.submit(self.a_store, "running")
        self.set_task_fields(self.a_store, running["id"], status="running")
        waiting = self.submit(self.a_store, "waiting")
        question = {"id": uid(), "version": 1, "kind": "decision", "text": "待回答问题"}
        self.set_task_fields(self.a_store, waiting["id"], status="waiting_user", question=question)
        queued = self.submit(self.a_store, "queued")
        action = self.add_unverified_action(self.a_store, queued["id"])
        self.a_sync.publish()

        synced = b_sync.sync()
        self.assertEqual(synced["errors"], [])
        self.assertEqual(b_store.meta("head"), self.a_store.meta("head"))
        prior_versions = {
            task_id: b_store.task(task_id)["version"]
            for task_id in (running["id"], waiting["id"], queued["id"])
        }
        before = b_sync.takeover_state()
        self.assertTrue(before["can_switch"], before.get("reason"))

        # 接管由B主动发起；旧A无需也不应执行publish(target=B)。
        with patch.object(self.a_sync, "publish", side_effect=AssertionError("不应请求旧主机批准")):
            result = b_sync.takeover("direct-takeover", before["token"])

        self.assertTrue(result["owner"]["can_execute"])
        authority_id = result["state"]["authority_id"]
        authorities = self.authority_records(b_sync)
        control = authorities[authority_id]
        self.assertEqual(control["kind"], "user_takeover")
        if before["authority_id"] is None:
            self.assertEqual(control["parents"], [])
        else:
            self.assertIn(before["authority_id"], control["parents"])
        self.assertEqual(control["target"], b_store.device["id"])
        self.assert_bundle_authorities(b_sync)

        expected_previous = {
            running["id"]: "running",
            waiting["id"]: "waiting_user",
            queued["id"]: "queued",
        }
        for task_id, status in expected_previous.items():
            current = b_store.task(task_id)
            self.assertEqual(current["status"], "needs_reconcile")
            self.assertIsNone(current["question"])
            self.assertEqual(current["takeover_previous"]["status"], status)
            self.assertEqual(current["version"], prior_versions[task_id] + 1)
            self.assertEqual(current["updated_at"], control["at"])
            self.assertEqual(current["takeover_authority_id"], authority_id)
            self.assertEqual(current["events"][-1], {
                "at": control["at"],
                "type": "takeover",
                "text": "执行权已切换，旧任务现场待核查，未自动重放",
            })
        self.assertEqual(b_store.task(waiting["id"])["takeover_previous"]["question"], question)

        frozen = json.loads(b_store.db.execute("SELECT body FROM actions WHERE id=?", (action["id"],)).fetchone()[0])
        self.assertEqual(frozen["state"], "needs_reconcile")
        self.assertEqual(frozen["takeover_previous"]["state"], "prepared")

        completed_after = b_store.task(completed["id"])
        self.assertEqual(completed_after["status"], "succeeded")
        self.assertEqual(completed_after["artifacts"][0]["sha256"], completed["artifacts"][0]["sha256"])

        frozen_versions = {task_id: b_store.task(task_id)["version"] for task_id in prior_versions}
        repeated = b_sync.takeover("direct-takeover", before["token"])
        self.assertEqual(repeated["state"]["authority_id"], authority_id)
        self.assertEqual(
            {task_id: b_store.task(task_id)["version"] for task_id in prior_versions},
            frozen_versions,
            "同一request_id重试不得重复规范化任务版本",
        )

        new_task = self.submit(b_store, "new-on-b")
        self.assertTrue(b_store.owner()["can_execute"])
        b_sync.publish()
        self.assert_bundle_authorities(b_sync)

        old_host_sync = self.a_sync.sync()
        self.assertEqual(old_host_sync["errors"], [])
        self.assertFalse(self.a_store.owner()["can_execute"])
        with self.assertRaises(RunnerError):
            self.a_store.guard()
        self.assertIn(new_task["id"], {item["id"] for item in self.a_store.tasks()})

    def test_request_id_is_idempotent_and_old_token_is_rejected(self):
        b_store, b_sync = self.register_member("B")
        c_store, c_sync = self.register_member("C")

        first_state = b_sync.takeover_state()
        first = b_sync.takeover("same-request", first_state["token"])
        authority_count = len(self.authority_records(b_sync))
        repeated = b_sync.takeover("same-request", first_state["token"])
        self.assertEqual(repeated["state"]["authority_id"], first["state"]["authority_id"])
        self.assertEqual(len(self.authority_records(b_sync)), authority_count)

        self.assertEqual(c_sync.sync()["errors"], [])
        newer_state = c_sync.takeover_state()
        self.assertTrue(newer_state["can_switch"], newer_state.get("reason"))
        c_sync.takeover("newer-request", newer_state["token"])

        with self.assertRaises(RunnerError):
            b_sync.takeover("stale-token-request", first_state["token"])
        self.assertEqual(b_sync.sync()["errors"], [])
        self.assertFalse(b_store.owner()["can_execute"])
        self.assertTrue(c_store.owner()["can_execute"])

    def test_unregistered_and_incomplete_replica_cannot_take_over(self):
        unregistered, unregistered_sync = self.make_member("unregistered")
        state = unregistered_sync.takeover_state()
        self.assertFalse(state["can_switch"])
        with self.assertRaises(RunnerError):
            unregistered_sync.takeover("unregistered-request", state["token"])

        incomplete, incomplete_sync = self.register_member("incomplete")
        with incomplete.tx():
            incomplete.setmeta("head", None)
        incomplete_state = incomplete_sync.takeover_state()
        self.assertFalse(incomplete_state["can_switch"])
        with self.assertRaises(RunnerError):
            incomplete_sync.takeover("incomplete-request", incomplete_state["token"])
        self.assertFalse(incomplete.owner()["can_execute"])

    def test_fresh_member_joins_after_takeover_and_imports_new_owner_progress(self):
        b_store, b_sync = self.register_member("B")
        result = self.takeover(b_sync, "takeover-before-fresh-join")
        authority_id = result["state"]["authority_id"]

        new_task = self.submit(b_store, "b-progress-before-c-joins")
        b_sync.publish()

        c_store, c_sync = self.make_member("fresh-C")
        c_sync.register()

        self.assertEqual(c_store.meta("sync")["errors"], [])
        self.assertEqual(c_store.meta("authority_id"), authority_id)
        self.assertEqual(c_store.task(new_task["id"])["status"], "queued")
        self.assertFalse(c_store.owner()["can_execute"])
        self.assertTrue(b_store.owner()["can_execute"])

    def test_temporary_bad_authority_stops_owner_then_repairs_without_stuck_relinquished(self):
        b_store, b_sync = self.register_member("B")
        result = self.takeover(b_sync, "takeover-before-authority-repair")
        authority_id = result["state"]["authority_id"]
        queued = self.submit(b_store, "queued-before-authority-repair")
        b_sync.publish()
        authority_path = self.shared / "authority" / (authority_id + ".authority")
        original = authority_path.read_bytes()

        damaged = bytearray(original)
        damaged[-1] ^= 1
        authority_path.write_bytes(damaged)
        blocked = b_sync.sync()
        self.assertTrue(blocked["errors"])
        self.assertTrue(b_store.meta("authority_blocked"))
        self.assertTrue(b_store.meta("paused"))
        self.assertFalse(b_store.owner()["can_execute"])
        with self.assertRaises(RunnerError):
            b_store.guard()

        authority_path.write_bytes(original)
        repaired = b_sync.sync()
        self.assertEqual(repaired["errors"], [])
        self.assertFalse(b_store.meta("authority_blocked"))
        self.assertTrue(b_store.owner()["can_execute"])
        self.assertEqual(b_store.task(queued["id"])["status"], "queued")
        # authority修复不应悄悄清除用户级全局暂停；保留暂停时也不能变成永久失权。
        self.assertTrue(b_store.meta("paused"))

    def test_new_authority_blocks_old_owner_before_snapshot_hydration(self):
        b_store, b_sync = self.register_member("B")
        result = self.takeover(b_sync, "takeover-with-late-hydration")
        authority_id = result["state"]["authority_id"]
        b_progress = self.submit(b_store, "b-progress-after-authority")
        b_sync.publish()

        self.assertTrue(self.a_store.owner()["can_execute"])
        with patch.object(self.a_sync, "hydrate_snapshot", side_effect=RunnerError("模拟同步对象尚未收齐")):
            pending = self.a_sync.sync()

        self.assertTrue(pending["errors"])
        self.assertEqual(self.a_store.meta("ownership")["owner"], b_store.device["id"])
        self.assertTrue(self.a_store.meta("authority_blocked"))
        self.assertFalse(self.a_store.owner()["can_execute"])
        self.assertNotEqual(self.a_store.meta("authority_snapshot_id"), authority_id)
        with self.assertRaises(RunnerError):
            self.a_store.guard()
        self.assertNotIn(b_progress["id"], {task["id"] for task in self.a_store.tasks()})

        applied = self.a_sync.sync()
        self.assertEqual(applied["errors"], [])
        self.assertFalse(self.a_store.owner()["can_execute"])
        self.assertIn(b_progress["id"], {task["id"] for task in self.a_store.tasks()})

    def test_unregistered_signer_and_missing_authority_parent_block_both_sides(self):
        b_store, b_sync = self.register_member("B")
        self.takeover(b_sync, "takeover-before-invalid-control")
        self.assertEqual(self.a_sync.sync()["errors"], [])
        self.assertTrue(b_store.owner()["can_execute"])
        authority_id = b_store.meta("authority_id")
        valid = self.authority_records(b_sync)[authority_id]

        unknown_store, unknown_sync = self.make_member("unregistered-signer")
        unregistered = json.loads(json.dumps(valid))
        unregistered.update(
            id=uid(),
            author=unknown_store.device["id"],
            target=unknown_store.device["id"],
            request_id="signed-by-unregistered-device",
            parents=[authority_id],
            ownership={"owner": unknown_store.device["id"], "epoch": valid["ownership"]["epoch"] + 1},
        )
        invalid_cases = [
            ("unregistered-signer", unknown_sync.encode(unregistered)),
        ]

        missing_parent = json.loads(json.dumps(valid))
        missing_parent.update(
            id=uid(),
            request_id="valid-signature-missing-parent",
            parents=[uid()],
            ownership={"owner": b_store.device["id"], "epoch": valid["ownership"]["epoch"] + 1},
        )
        invalid_cases.append(("missing-parent", b_sync.encode(missing_parent)))

        for label, raw in invalid_cases:
            with self.subTest(case=label):
                invalid_id = uid()
                # 编码数据的ID必须与文件名一致，故先读出签名内容后重签对应ID。
                signer = unknown_sync if label == "unregistered-signer" else b_sync
                data, _ = signer.decode(raw)
                data["id"] = invalid_id
                raw = signer.encode(data)
                path = self.shared / "authority" / (invalid_id + ".authority")
                path.write_bytes(raw)

                for store, sync in ((b_store, b_sync), (self.a_store, self.a_sync)):
                    blocked = sync.sync()
                    self.assertTrue(blocked["errors"])
                    self.assertTrue(store.meta("authority_blocked"))
                    self.assertFalse(store.owner()["can_execute"])
                    with self.assertRaises(RunnerError):
                        store.guard()

                path.unlink()
                self.assertEqual(b_sync.sync()["errors"], [])
                self.assertEqual(self.a_sync.sync()["errors"], [])
                self.assertTrue(b_store.owner()["can_execute"])
                self.assertFalse(self.a_store.owner()["can_execute"])

    def test_deep_authority_chain_is_read_without_python_recursion(self):
        from runner.sync import PROTOCOL

        depth = 1200
        deep_shared = self.root / "deep-authority-shared"
        authority_dir = deep_shared / "authority"
        authority_dir.mkdir(parents=True)
        deep_sync = Sync(self.a_store, deep_shared, workspace_id="takeover-test-workspace")
        device_id = self.a_store.device["id"]
        public = self.a_store.device["public"]
        parent = None
        raw_records = {}

        for index in range(1, depth + 1):
            record_id = f"{index:032x}"
            record = {
                "protocol": PROTOCOL,
                "id": record_id,
                "author": device_id,
                "target": device_id,
                "parents": [parent] if parent else [],
                "kind": "user_takeover",
                "request_id": f"deep-chain-{index}",
                "expected_token": f"{index:064x}",
                "ownership": {"owner": device_id, "epoch": index},
                "base_head": "verified-head",
                "at": "2026-11-05T00:00:00+00:00",
                "snapshot": {"tasks": [], "actions": [], "requests": [], "paused": False},
            }
            raw = record_id.encode()
            raw_records[raw] = record
            (authority_dir / (record_id + ".authority")).write_bytes(raw)
            parent = record_id

        with patch.object(deep_sync, "devices", return_value={
            device_id: {"id": device_id, "public": public, "protocol": PROTOCOL},
        }), patch.object(deep_sync, "decode", side_effect=lambda raw: (raw_records[raw], public)):
            records, leaves = deep_sync.ownership_protocol.read()

        self.assertEqual(len(records), depth)
        self.assertEqual(leaves, [parent])

    def test_missing_authority_package_blocks_before_publishing_local_pending(self):
        from runner.sync import PROTOCOL

        b_store, b_sync = self.register_member("B")
        self.takeover(b_sync, "takeover-before-unknown-package")
        current_authority = b_store.meta("authority_id")
        pending_task = self.submit(b_store, "local-pending-before-unknown-authority")
        b_sync.quota = 1
        with self.assertRaises(RunnerError):
            b_sync.publish()
        pending = b_store.meta("pending_package")
        self.assertIsNotNone(pending)
        self.assertEqual(pending["authority_id"], current_authority)
        self.assertEqual(pending["snapshot"]["tasks"][0]["id"], pending_task["id"])
        b_sync.quota = 1024 * 1024 * 1024

        missing_authority_id = uid()
        incoming = {
            "protocol": PROTOCOL,
            "id": uid(),
            "parent": b_store.meta("head"),
            "author": b_store.device["id"],
            "authority_id": missing_authority_id,
            "kind": "progress",
            "at": "2026-11-05T00:00:00+00:00",
            "ownership": b_store.meta("ownership"),
            "snapshot": b_store.snapshot(),
        }
        incoming_path = self.shared / "bundles" / (incoming["id"] + ".bundle")
        incoming_path.write_bytes(b_sync.encode(incoming))
        self.assertIn(b_store.device["id"], b_sync.devices())

        result = b_sync.sync()

        self.assertTrue(result["errors"])
        self.assertIn(missing_authority_id, b_store.meta("authority_wait_error"))
        self.assertTrue(b_store.meta("authority_blocked"))
        self.assertFalse(b_store.owner()["can_execute"])
        self.assertEqual(b_store.meta("pending_package"), pending)
        self.assertFalse((self.shared / "bundles" / (pending["id"] + ".bundle")).exists())

    def test_late_progress_from_old_authority_does_not_replace_new_state(self):
        b_store, b_sync = self.register_member("B")

        stale_local = self.root / "stale-local-a"
        stale_local.mkdir()
        shutil.copy2(self.a_store.directory / "device.json", stale_local / "device.json")
        stale_db = sqlite3.connect(stale_local / "runner.db")
        try:
            self.a_store.db.backup(stale_db)
        finally:
            stale_db.close()
        stale_store = Store(stale_local, device_identity(stale_local, "A-stale"))
        self.stores.append(stale_store)
        stale_shared = self.root / "shared-stale-a"
        shutil.copytree(self.shared, stale_shared)
        stale_sync = Sync(stale_store, stale_shared, workspace_id="takeover-test-workspace")

        stale_task = self.submit(stale_store, "late-old-task")
        stale_sync.publish()
        late_path = stale_shared / "bundles" / (stale_store.meta("head") + ".bundle")
        late_package, _ = stale_sync.decode(late_path.read_bytes())
        self.assertEqual(late_package["author"], self.a_store.device["id"])

        self.takeover(b_sync, "takeover-before-late-progress")
        fresh = self.submit(b_store, "fresh-b-task")
        b_sync.publish()
        shutil.copy2(late_path, self.shared / "bundles" / late_path.name)

        result = b_sync.sync()
        self.assertEqual(result["errors"], [])
        self.assertTrue(b_store.owner()["can_execute"])
        task_ids = {task["id"] for task in b_store.tasks()}
        self.assertIn(fresh["id"], task_ids)
        self.assertNotIn(stale_task["id"], task_ids)

    def test_concurrent_control_leaves_pause_both_copies_then_user_resolves(self):
        b_store, b_sync = self.register_member("B")
        c_store, c_sync = self.register_member("C")
        b_shared = self.root / "shared-b-fork"
        c_shared = self.root / "shared-c-fork"
        shutil.copytree(self.shared, b_shared)
        shutil.copytree(self.shared, c_shared)
        b_fork = Sync(b_store, b_shared, workspace_id="takeover-test-workspace")
        c_fork = Sync(c_store, c_shared, workspace_id="takeover-test-workspace")

        self.takeover(b_fork, "fork-b")
        self.takeover(c_fork, "fork-c")
        b_branch = b_fork.takeover_state()["authority_id"]
        c_branch = c_fork.takeover_state()["authority_id"]
        self.assertNotEqual(b_branch, c_branch)

        # 模拟iCloud暂时只让各自设备看到本分支，然后交换authority文件。
        b_files = {path.name: path.read_bytes() for path in (b_shared / "authority").glob("*.authority")}
        c_files = {path.name: path.read_bytes() for path in (c_shared / "authority").glob("*.authority")}
        for name, raw in c_files.items():
            target = b_shared / "authority" / name
            if not target.exists():
                target.write_bytes(raw)
        for name, raw in b_files.items():
            target = c_shared / "authority" / name
            if not target.exists():
                target.write_bytes(raw)

        self.assertTrue(b_fork.sync().get("authority_conflict", b_store.meta("authority_conflict")))
        self.assertTrue(c_fork.sync().get("authority_conflict", c_store.meta("authority_conflict")))
        self.assertTrue(b_store.meta("authority_blocked"))
        self.assertTrue(c_store.meta("authority_blocked"))
        self.assertTrue(b_store.meta("paused"))
        self.assertTrue(c_store.meta("paused"))

        records_before_resolution = self.authority_records(b_fork)
        leaves = set(records_before_resolution) - {
            parent for record in records_before_resolution.values() for parent in record["parents"]
        }
        self.assertEqual(leaves, {b_branch, c_branch})
        conflict_state = b_fork.takeover_state()
        self.assertTrue(conflict_state["conflict"])
        self.assertTrue(conflict_state["can_switch"], conflict_state.get("reason"))
        resolved = b_fork.takeover("resolve-both-leaves", conflict_state["token"])
        resolution_id = resolved["state"]["authority_id"]
        records = self.authority_records(b_fork)
        self.assertEqual(set(records[resolution_id]["parents"]), leaves)

        resolution_file = b_shared / "authority" / (resolution_id + ".authority")
        shutil.copy2(resolution_file, c_shared / "authority" / resolution_file.name)
        b_fork.sync()
        c_fork.sync()
        self.assertFalse(b_store.meta("authority_conflict"))
        self.assertFalse(c_store.meta("authority_conflict"))
        self.assertFalse(b_store.meta("authority_blocked"))
        self.assertFalse(c_store.meta("authority_blocked"))
        self.assertFalse(b_store.meta("paused"))
        self.assertFalse(c_store.meta("paused"))
        self.assertTrue(b_store.owner()["can_execute"])
        self.assertFalse(c_store.owner()["can_execute"])

    def test_normal_handoff_progress_stays_under_current_authority(self):
        b_store, b_sync = self.register_member("B")
        self.takeover(b_sync, "establish-user-authority")
        authority_id = b_sync.takeover_state()["authority_id"]
        self.assertTrue(b_store.owner()["can_execute"])

        next_task = self.submit(b_store, "before-normal-handoff")
        b_sync.publish(target=self.a_store.device["id"])
        handoff = b_sync.decode(
            (self.shared / "bundles" / (b_store.meta("head") + ".bundle")).read_bytes()
        )[0]
        self.assertEqual(handoff["kind"], "handoff")
        self.assertEqual(handoff["authority_id"], authority_id)
        self.assertEqual(self.a_sync.sync()["errors"], [])
        self.assertTrue(self.a_store.owner()["can_execute"])
        self.assertEqual(self.a_store.meta("authority_id"), authority_id)
        self.assertEqual(self.a_store.task(next_task["id"])["status"], "queued")
        self.assert_bundle_authorities(b_sync)

        after_handoff = self.submit(self.a_store, "after-normal-handoff")
        self.a_sync.publish()
        progress = self.a_sync.decode(
            (self.shared / "bundles" / (self.a_store.meta("head") + ".bundle")).read_bytes()
        )[0]
        self.assertEqual(progress["kind"], "progress")
        self.assertEqual(progress["authority_id"], authority_id)

        for _ in range(2):
            self.assertEqual(self.a_sync.sync()["errors"], [])
            self.assertEqual(b_sync.sync()["errors"], [])
            self.assertTrue(self.a_store.owner()["can_execute"])
            self.assertFalse(b_store.owner()["can_execute"])
            self.assertEqual(self.a_store.task(after_handoff["id"])["status"], "queued")
            self.assertEqual(self.a_store.task(next_task["id"])["status"], "queued")
        self.assert_bundle_authorities(b_sync)
        self.assert_bundle_authorities(self.a_sync)

    def test_old_machine_dirty_and_pending_state_is_backed_up_before_sync(self):
        b_store, b_sync = self.register_member("B")

        pending_task = self.submit(self.a_store, "old-pending-task")
        self.a_sync.quota = 1
        with self.assertRaises(RunnerError):
            self.a_sync.publish()
        pending = self.a_store.meta("pending_package")
        self.assertIsNotNone(pending)
        self.a_sync.quota = 1024 * 1024 * 1024
        dirty_task = self.submit(self.a_store, "old-dirty-task")
        self.assertTrue(self.a_store.meta("dirty"))

        takeover = self.takeover(b_sync, "takeover-with-old-local-work")
        authority_id = takeover["state"]["authority_id"]
        self.assertEqual(self.a_sync.sync()["errors"], [])

        backup = self.a_store.directory / "takeover-backups" / (authority_id + ".json")
        self.assertTrue(backup.is_file())
        saved = json.loads(backup.read_text())
        saved_ids = {task["id"] for task in saved["snapshot"]["tasks"]}
        self.assertIn(pending_task["id"], saved_ids)
        self.assertIn(dirty_task["id"], saved_ids)
        self.assertEqual(saved["pending_package"]["id"], pending["id"])
        self.assertFalse((self.shared / "bundles" / (pending["id"] + ".bundle")).exists())
        self.assertFalse(self.a_store.owner()["can_execute"])


if __name__ == "__main__":
    unittest.main()
