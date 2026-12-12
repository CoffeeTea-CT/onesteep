"""普通目录不依赖 Steep 配置的任务、续轮和路径边界。"""
from pathlib import Path
import json
from tempfile import TemporaryDirectory
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from runner import RunnerError
from runner.sync import device_identity
from runner.v2.api import _new_task, _settings
from runner.v2.store_v2 import V2Store
from runner.v2.workflow_engine import WorkflowEngine
from runner.v2.workspace_registry import WorkspaceRegistry
from test_v2_routing_and_workflow import FakeRunner


class LocalTaskTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name).resolve()
        self.data = directory / 'runtime'
        self.root = self.data / 'workspace'
        self.root.mkdir(parents=True)
        store = self.store = V2Store(self.data, device_identity(self.data, 'local-test'), self.root)
        self.addCleanup(store.db.close)
        store.migrate_legacy_tasks()
        registry = self.registry = WorkspaceRegistry(self.root, self.data)
        self.project = directory / 'ordinary documents'
        self.project.mkdir()
        registry.bind(str(self.project))
        self.id = registry.list()[0]['id']
        self.app = SimpleNamespace(v2=store, direct=SimpleNamespace(registry=registry), settings_lock=Lock())
        self.enterContext(patch('runner.v2.local_workflow.discover_agents', return_value=[
            dict(id='dsh', available=True, background=True)]))
        self.enterContext(patch('pathlib.Path.home', return_value=directory))

    def submit(self, workspace=None, **overrides):
        return _new_task(self.app, dict(goal='核对清单', request_id='local-request',
                         workspace=workspace or self.id, **overrides))

    def test_default_owner_and_original_directory_survive_new_instance(self):
        self.assertEqual(_settings(self.app, health=False)['default_owners'], {self.id: None})
        first = self.submit()
        self.assertEqual(self.submit()['id'], first['id'])
        route = json.loads(first['routing_json'])
        self.assertEqual((first['owner'], route['chat_mode'], route['directory']), ('dsh', 'direct', str(self.project)))
        calls = []
        engine = WorkflowEngine(self.store, {'dsh': FakeRunner(self.store, calls, Lock(), {})})
        engine.run_task(first['id'])
        self.assertEqual(len(calls), 1)
        turn = calls[0][1]
        self.assertEqual(turn.cwd, self.project)
        self.assertTrue(turn.native_owner)
        self.assertNotIn('lark-cli-local', turn.prompt)
        self.assertEqual(list(self.project.iterdir()), [])

    def test_workspace_and_modes_checked_before_dispatch(self):
        with self.assertRaises(RunnerError):
            self.submit('ws-missing')
        with self.assertRaises(RunnerError):
            self.submit('pm')
        with self.assertRaises(RunnerError):
            self.submit(mode='requirements')
        with self.assertRaises(RunnerError):
            self.submit(owner='antigravity')
        task = self.submit()
        self.project.rename(self.project.with_suffix('.moved'))
        self.project.mkdir()
        with self.assertRaises(RunnerError):
            WorkflowEngine(self.store)._context(self.store._task(task['id']))
