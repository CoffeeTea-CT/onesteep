import sys
import tempfile
import unittest
from pathlib import Path

from runner.engine import Engine
from runner.failures import classify_cli_failure
from runner.store import Store
from runner.sync import Sync,device_identity


class FailureTests(unittest.TestCase):
    def test_cli_categories_use_static_safe_messages(self):
        for raw,category in [('401 Unauthorized','authentication'),('unsupported model','model_unavailable'),
            ('insufficient_quota','quota'),('error sending request','connection'),('unknown failure','executor')]:
            with self.subTest(category=category):
                failure=classify_cli_failure(raw+' SECRET_LOG_VALUE')
                self.assertEqual(failure.category,category)
                self.assertNotIn('SECRET_LOG_VALUE',str(failure)+failure.hint)
