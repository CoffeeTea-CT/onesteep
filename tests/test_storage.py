import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from runner.storage import cleanup, cleanup_plan
from runner.store import Store
from runner.sync import device_identity
from runner.util import canonical, digest, now, uid


class StorageCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        local = self.root / "local"
        self.store = Store(local, device_identity(local, "A"))
        with self.store.tx():
            self.store.setmeta("ownership", {"owner": self.store.device["id"], "epoch": 0})

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def seed_archived_run(self, task_id, status, artifact=None):
        run_id = uid()
        with self.store.tx():
            task = {"id": task_id, "run_id": run_id, "status": status, "updated_at": now(),
                    "version": 1, "artifacts": [self.store.artifact_meta(artifact)] if artifact else []}
            self.store.db.execute("INSERT INTO tasks VALUES (?, ?)", (task_id, canonical(task)))
        return task

    def create_run_files(self, run_id, name):
        run_dir = self.store.directory / "runs" / run_id
        inputs_dir = run_dir / "inputs"
        inputs_dir.mkdir(parents=True)
        files = {
            run_dir / "events.jsonl": (name + " event log\n").encode(),
            run_dir / "stderr.log": (name + " stderr log\n").encode(),
            run_dir / "receipt.json": json.dumps({"summary": name, "report": "保留的报告"}).encode(),
            run_dir / "inputs.json": json.dumps({"inputs": ["evidence.md"]}).encode(),
            run_dir / "prompt.txt": (name + " prompt").encode(),
            inputs_dir / "000-evidence.md": (name + " input snapshot").encode(),
        }
        for path, content in files.items():
            path.write_bytes(content)
        return files

    def age_task(self, task_id):
        old = (datetime.now(timezone.utc) - timedelta(days=15)).isoformat()
        with self.store.tx():
            task = self.store.task(task_id)
            task["updated_at"] = old
            self.store.db.execute(
                "UPDATE tasks SET body=? WHERE id=?",
                (canonical(task), task_id),
            )

    def test_empty_and_shared_logs_are_not_cleanup_candidates(self):
        task = self.seed_archived_run('archived', 'succeeded')
        self.age_task(task['id'])
        self.create_run_files(task['run_id'], 'fixture')
        folder = self.store.directory / 'runs' / task['run_id']
        (folder / 'stderr.log').write_bytes(b'')
        original = self.root / 'retained.txt'
        original.hardlink_to(folder / 'events.jsonl')
        self.assertEqual(cleanup_plan(self.store)['candidates'], [])
        self.assertEqual(cleanup(self.store)['cleared'], [])
        self.assertEqual(original.read_bytes(), b'fixture event log\n')

    def test_changed_log_identity_and_redirected_runs_are_skipped(self):
        task = self.seed_archived_run('archived', 'succeeded')
        self.age_task(task['id'])
        self.create_run_files(task['run_id'], 'fixture')
        runs = self.store.directory / 'runs'
        log = runs / task['run_id'] / 'events.jsonl'
        snapshot = cleanup_plan(self.store)
        log.rename(log.with_suffix('.old'))
        shutil.copy2(log.with_suffix('.old'), log)
        with patch('runner.storage.cleanup_plan', return_value=snapshot):
            result = cleanup(self.store)
        self.assertNotIn(str(log), result['cleared'])
        self.assertEqual(log.read_bytes(), b'fixture event log\n')
        moved = self.root / 'saved-runs'
        runs.rename(moved)
        runs.symlink_to(moved, target_is_directory=True)
        self.assertEqual(cleanup_plan(self.store)['candidates'], [])
        self.assertEqual(cleanup(self.store)['cleared'], [])
        self.assertEqual(log.read_bytes(), b'fixture event log\n')

    def test_cleanup_clears_only_old_terminal_logs_and_matches_plan(self):
        artifact = {
            "id": "artifact-001",
            "name": "旧完成任务.md",
            "sha256": digest("需要保留的交付内容".encode()),
            "content": "需要保留的交付内容",
            "verification": "fixture",
        }
        completed = self.seed_archived_run("completed", "succeeded", artifact)
        cancelled = self.seed_archived_run("cancelled", "cancelled")
        active_task = self.seed_archived_run("active", "running")

        self.age_task(completed["id"])
        self.age_task(cancelled["id"])

        completed_files = self.create_run_files(completed["run_id"], "completed")
        cancelled_files = self.create_run_files(cancelled["run_id"], "cancelled")
        active_files = self.create_run_files(active_task["run_id"], "active")

        artifact_path = self.store.directory / "artifacts" / (artifact["id"] + ".md")
        artifact_path.parent.mkdir(parents=True)
        artifact_path.write_text(artifact["content"], encoding="utf-8")
        preserved = {
            path: content
            for files in (completed_files, cancelled_files)
            for path, content in files.items()
            if path.name not in {"events.jsonl", "stderr.log"}
        }
        preserved[artifact_path] = artifact_path.read_bytes()

        unknown_run = self.store.directory / "runs" / ("f" * 32)
        unknown_run.mkdir(parents=True)
        unknown_files = {
            unknown_run / "events.jsonl": b"unknown event log\n",
            unknown_run / "stderr.log": b"unknown stderr log\n",
        }
        for path, content in unknown_files.items():
            path.write_bytes(content)

        plan = cleanup_plan(self.store, days=14)
        expected_logs = {
            path
            for files in (completed_files, cancelled_files)
            for path in files
            if path.name in {"events.jsonl", "stderr.log"}
        }
        planned_paths = {Path(candidate["path"]) for candidate in plan["candidates"]}
        self.assertEqual(planned_paths, expected_logs)

        result = cleanup(self.store, days=14)

        self.assertEqual({Path(path) for path in result["cleared"]}, planned_paths)
        self.assertEqual(result["reclaimed_bytes"], plan["reclaimable_bytes"])
        for path in expected_logs:
            self.assertEqual(path.read_bytes(), b"")
        for path, content in preserved.items():
            self.assertEqual(path.read_bytes(), content)

        for path, content in active_files.items():
            self.assertEqual(path.read_bytes(), content)
        for path, content in unknown_files.items():
            self.assertEqual(path.read_bytes(), content)
        self.assertTrue(unknown_run.is_dir())
        self.assertEqual(cleanup_plan(self.store)['candidates'], [])
        self.assertEqual(cleanup(self.store)['cleared'], [])
        completed_artifact = self.store.task(completed["id"])["artifacts"][0]
        self.assertEqual(self.store.artifact_content(completed_artifact), artifact["content"])
        self.assertNotIn("content", completed_artifact)
        self.assertEqual(self.store.task(active_task["id"])["status"], "running")


if __name__ == "__main__":
    unittest.main()
