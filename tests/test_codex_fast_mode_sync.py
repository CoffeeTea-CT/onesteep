import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from runner.util import RunnerError
from runner.v2.direct_chat import DirectChat
from runner.v2.local_models import local_models
from runner.v2.store_v2 import V2Store


class CodexFastModeSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / 'home'
        self.home.mkdir()
        (self.home / '.codex').mkdir()
        self.workspace = root / 'workspace'
        self.workspace.mkdir()
        self.data = root / 'data'
        self.data.mkdir()
        from runner.sync import device_identity
        self.store = V2Store(self.data, device_identity(self.data, 'fixture'), self.workspace)
        self.direct = DirectChat(self.store, home=self.home)

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_rejects_invalid_payload(self):
        for bad in (None, {}, {'fast_mode': 'true'}, {'fast_mode': 1}, {'fast_mode': True, 'extra': 1}):
            with self.assertRaises(RunnerError):
                self.direct.set_codex_fast_mode(bad)

    def test_preference_survives_reopen_without_writing_native_config(self):
        config = self.home / '.codex/config.toml'
        config.write_bytes(b'service_tier = "flex"\n')
        for enabled in (True, False):
            state = self.direct.set_codex_fast_mode({'fast_mode': enabled})
            self.assertEqual(state['fast_mode'], enabled)
            reopened = DirectChat(self.store, home=self.home)
            self.assertEqual(reopened.model_catalog()['codex']['fast_mode'], enabled)
            self.assertEqual(config.read_bytes(), b'service_tier = "flex"\n')
