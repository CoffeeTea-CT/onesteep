import base64
import unittest

from runner.auth import LocalAuth, owner_token
from runner.util import RunnerError


class AuthTests(unittest.TestCase):
    def test_ticket_once_expiry_restart_and_device_separation(self):
        clock = [100.0]
        device = {'private': base64.b64encode(bytes(range(32))).decode()}
        auth = LocalAuth(device, clock=lambda: clock[0])
        first = auth.ticket()
        token = auth.exchange(first)
        self.assertTrue(auth.authorized('Bearer ' + token))
        self.assertFalse(auth.authorized('Bearer ' + token, owner_only=True))
        with self.assertRaises(RunnerError):
            auth.exchange(first)
        stale = auth.ticket()
        clock[0] += 60
        with self.assertRaises(RunnerError):
            auth.exchange(stale)
        clock[0] += 12 * 3600
        self.assertFalse(auth.authorized('Bearer ' + token))
        self.assertTrue(auth.authorized('Bearer ' + owner_token(device)))
        token = auth.exchange(auth.ticket())
        self.assertFalse(LocalAuth(device).authorized('Bearer ' + token))
        other = {'private': base64.b64encode(bytes(reversed(range(32)))).decode()}
        self.assertFalse(LocalAuth(other).authorized('Bearer ' + auth.owner))
        self.assertFalse(auth.authorized('Bearer é'))

    def test_ticket_storage_is_bounded_and_expiry_releases_capacity(self):
        clock = [0]
        auth = LocalAuth({'private': base64.b64encode(bytes(32)).decode()}, clock=lambda:clock[0])
        for _ in range(64):
            auth.ticket()
        with self.assertRaises(RunnerError):
            auth.ticket()
        clock[0] = 60
        self.assertIsInstance(auth.ticket(), str)
