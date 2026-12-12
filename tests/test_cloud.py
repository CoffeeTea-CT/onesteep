import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import runner.cloud as cloud
from runner.engine import Engine
from runner.store import Store
from runner.sync import Sync,device_identity
from runner.util import DataPending


class CloudTests(unittest.TestCase):
    def test_download_requests_are_throttled_per_file(self):
        cloud._recent.clear()
        with patch.object(cloud,'bridge',return_value={'requested':True}) as bridge, patch.object(cloud.time,'monotonic',side_effect=[0,1,31]):
            for _ in range(3):self.assertTrue(cloud.request_download('/tmp/cloud-test')['requested'])
        self.assertEqual(bridge.call_count,2)
