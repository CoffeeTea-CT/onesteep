"""原生窗口生成的点名凭据只绑定一份正文，并且只可消费一次。"""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from uuid import uuid4

from runner.auth import consume_mention_grant


class NativeMentionGrantTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory()))
        self.directory = self.data / 'direct-mention-grants'
        self.directory.mkdir(mode=0o700)
        self.scope = str(uuid4())
        self.payload = '{"text":"@方案搭档 核对合成材料"}'.encode('utf-8')

    def grant(self):
        token = str(uuid4())
        path = self.directory / token
        grant = dict(scope=self.scope, sha256=sha256(self.payload).hexdigest())
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as file:
            json.dump(grant, file)
        return token, path

    def test_consumes_once_across_concurrent_requests(self):
        token, path = self.grant()
        ready = Barrier(2)

        def launch():
            ready.wait(timeout=3)
            return consume_mention_grant(self.data, token, self.scope, self.payload)

        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(launch) for _ in range(2)]
            self.assertEqual(sorted(work.result(timeout=5) for work in calls), [False, True])
        self.assertFalse(path.exists())
        self.assertFalse(consume_mention_grant(self.data, token, self.scope, self.payload))

    def test_wrong_body_window_expiry_permissions_and_links_never_grant(self):
        token, path = self.grant()
        self.assertFalse(consume_mention_grant(self.data, token, self.scope, self.payload + b' '))
        self.assertFalse(consume_mention_grant(self.data, token, str(uuid4()), self.payload))
        self.assertTrue(path.exists())
        path.chmod(0o644)
        self.assertFalse(consume_mention_grant(self.data, token, self.scope, self.payload))

        expired, expired_path = self.grant()
        os.utime(expired_path, (1, 1))
        self.assertFalse(consume_mention_grant(self.data, expired, self.scope, self.payload))

        target, target_path = self.grant()
        link = str(uuid4())
        (self.directory / link).symlink_to(target_path)
        self.assertFalse(consume_mention_grant(self.data, link, self.scope, self.payload))
        self.assertTrue(consume_mention_grant(self.data, target, self.scope, self.payload))
