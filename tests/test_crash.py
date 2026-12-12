import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from runner.store import Store
from runner.sync import Sync, device_identity
from runner.util import RunnerError


class HandoffCrashTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.shared = self.root / "shared"
        self.local_a = self.root / "local-a"
        self.local_b = self.root / "local-b"
        self.workspace_id = "handoff-crash-test"
        self.open_stores = []

        self.a_store, self.a_sync = self.open_member("A")
        self.a_sync.initialize()
        self.initial_head = self.a_store.meta("head")
        self.b_store, self.b_sync = self.open_member("B")
        self.b_sync.register()
        self.b_id = self.b_store.device["id"]
        self.close_open_stores()

    def tearDown(self):
        self.close_open_stores()
        self.temp.cleanup()

    def open_member(self, name):
        local = self.local_a if name == "A" else self.local_b
        store = Store(local, device_identity(local, name))
        self.open_stores.append(store)
        return store, Sync(store, self.shared, workspace_id=self.workspace_id)

    def close_open_stores(self):
        for store in self.open_stores:
            store.db.close()
        self.open_stores = []

    def reopen_members(self):
        self.a_store, self.a_sync = self.open_member("A")
        self.b_store, self.b_sync = self.open_member("B")

    def child_process(self, hook):
        code = textwrap.dedent("""
            import os
            import signal
            import sys
            from pathlib import Path
            from runner.store import Store
            from runner.sync import Sync, device_identity

            local_a, shared, target_id, workspace_id = sys.argv[1:]
            store = Store(local_a, device_identity(local_a, "A"))
            sync = Sync(store, shared, workspace_id=workspace_id)
        """) + textwrap.dedent(hook)
        env = dict(os.environ)
        runner_root = str(Path(__file__).resolve().parents[1])
        current_pythonpath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = runner_root + (os.pathsep + current_pythonpath if current_pythonpath else "")
        return subprocess.run(
            [sys.executable, "-c", code, str(self.local_a), str(self.shared), self.b_id, self.workspace_id],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
            check=False,
        )

    def assert_killed_by_sigkill(self, result):
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stdout + result.stderr)

    def handoff_bundles(self, sync):
        result = []
        for path in (self.shared / "bundles").glob("*.bundle"):
            data, _ = sync.decode(path.read_bytes())
            if data["kind"] == "handoff":
                result.append(data)
        return result

    def test_kill_before_ownership_transaction_commit_rolls_back(self):
        result = self.child_process("""
            original = store.setmeta
            def crash_before_commit(key, value):
                original(key, value)
                if key == "ownership" and value.get("owner") == target_id:
                    os.kill(os.getpid(), signal.SIGKILL)
            store.setmeta = crash_before_commit
            sync.publish(target=target_id)
        """)
        self.assert_killed_by_sigkill(result)

        self.reopen_members()
        self.assertEqual(self.a_store.meta("head"), self.initial_head)
        self.assertEqual(self.a_store.owner()["owner"], self.a_store.device["id"])
        self.a_store.guard()
        self.assertIsNone(self.a_store.meta("pending_package"))
        self.assertEqual(self.handoff_bundles(self.a_sync), [])

        self.assertEqual(self.b_sync.sync()["errors"], [])
        self.assertFalse(self.b_store.owner()["can_execute"])
        with self.assertRaises(RunnerError):
            self.b_store.guard()

    def test_kill_after_handoff_state_commit_leaves_pending_package_for_recovery(self):
        result = self.child_process("""
            original = sync.publish_pending
            def crash_before_handoff_publish():
                pending = store.meta("pending_package")
                if pending and pending.get("kind") == "handoff":
                    os.kill(os.getpid(), signal.SIGKILL)
                return original()
            sync.publish_pending = crash_before_handoff_publish
            sync.publish(target=target_id)
        """)
        self.assert_killed_by_sigkill(result)

        self.reopen_members()
        pending = self.a_store.meta("pending_package")
        self.assertIsNotNone(pending)
        self.assertEqual(pending["kind"], "handoff")
        self.assertEqual(self.a_store.meta("head"), self.initial_head)
        self.assertFalse(self.a_store.owner()["can_execute"])
        with self.assertRaises(RunnerError):
            self.a_store.guard()
        self.assertEqual(self.handoff_bundles(self.a_sync), [])

        self.assertEqual(self.b_sync.sync()["errors"], [])
        self.assertFalse(self.b_store.owner()["can_execute"])
        with self.assertRaises(RunnerError):
            self.b_store.guard()

        self.a_sync.publish_pending()
        self.assertIsNone(self.a_store.meta("pending_package"))
        self.assertEqual(self.a_store.meta("head"), pending["id"])
        self.assertEqual(len(self.handoff_bundles(self.a_sync)), 1)
        self.assertEqual(self.b_sync.sync()["errors"], [])
        self.b_store.guard()
        self.assertFalse(self.a_store.owner()["can_execute"])

    def test_kill_after_bundle_fsync_is_reconciled_without_duplicate_handoff(self):
        result = self.child_process("""
            import runner.sync as sync_module
            original = sync_module.atomic
            def write_then_crash(path, data, exclusive=False):
                written = original(path, data, exclusive=exclusive)
                target_path = Path(path)
                if target_path.parent == sync.shared / "bundles" and target_path.suffix == ".bundle":
                    os.kill(os.getpid(), signal.SIGKILL)
                return written
            sync_module.atomic = write_then_crash
            sync.publish(target=target_id)
        """)
        self.assert_killed_by_sigkill(result)

        self.reopen_members()
        pending = self.a_store.meta("pending_package")
        self.assertIsNotNone(pending)
        self.assertEqual(pending["kind"], "handoff")
        self.assertEqual(self.a_store.meta("head"), self.initial_head)
        self.assertFalse(self.a_store.owner()["can_execute"])
        self.assertEqual(len(self.handoff_bundles(self.a_sync)), 1)

        self.assertEqual(self.b_sync.sync()["errors"], [])
        self.b_store.guard()
        with self.assertRaises(RunnerError):
            self.a_store.guard()

        self.a_sync.publish_pending()
        self.assertIsNone(self.a_store.meta("pending_package"))
        self.assertEqual(self.a_store.meta("head"), pending["id"])
        self.assertEqual(len(self.handoff_bundles(self.a_sync)), 1)
        self.assertTrue(self.b_store.owner()["can_execute"])
        with self.assertRaises(RunnerError):
            self.a_store.guard()


if __name__ == "__main__":
    unittest.main()
