import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import runner.util as util
from runner.util import RunnerError, read_ready


class ReadReadyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_reads_regular_file_within_limit(self):
        path = self.root / "ready.bin"
        path.write_bytes(b"ready data")

        self.assertEqual(read_ready(path, limit=32), b"ready data")

    def test_rejects_file_over_limit(self):
        path = self.root / "too-large.bin"
        path.write_bytes(b"12345")

        with self.assertRaises(RunnerError):
            read_ready(path, limit=4)

    def test_rejects_symlink(self):
        source = self.root / "source.bin"
        link = self.root / "link.bin"
        source.write_bytes(b"ready")
        link.symlink_to(source)

        with self.assertRaises(RunnerError):
            read_ready(link)

    def test_dataless_flag_is_rejected_before_open(self):
        path = self.root / "cloud-placeholder.bin"
        path.write_bytes(b"do not read")
        dataless_flag = getattr(util.stat, "SF_DATALESS", 0x40000000) or 0x40000000
        original_stat = Path.stat
        original_open = Path.open
        opened = []

        def mocked_stat(self, *args, **kwargs):
            if self == path:
                return SimpleNamespace(
                    st_mode=stat.S_IFREG | 0o600,
                    st_size=11,
                    st_flags=dataless_flag,
                )
            return original_stat(self, *args, **kwargs)

        def tracked_open(self, *args, **kwargs):
            if self == path:
                opened.append(self)
            return original_open(self, *args, **kwargs)

        with patch.object(util.stat, "SF_DATALESS", dataless_flag, create=True):
            with patch.object(Path, "stat", new=mocked_stat):
                with patch.object(Path, "open", new=tracked_open):
                    with self.assertRaises(RunnerError):
                        read_ready(path)

        self.assertEqual(opened, [])


class RuntimeUtilityTests(unittest.TestCase):
    def test_long_transcript_redacts_all_supported_credentials(self):
        prefix = '普通执行记录 ' * 100
        for key in ('Api-Key', 'Api_Key', 'AuthToken', 'access_token', 'Authorization', 'Secret'):
            with self.subTest(key=key):
                self.assertEqual(util.safe_text(prefix + key + ': example'), prefix + key + ': [已隐藏]')
        self.assertEqual(util.safe_text(prefix + 'sk-syntheticexample'), prefix + '[已隐藏]')
        self.assertEqual(util.safe_text(prefix), prefix)

    def test_quota_counts_regular_files_without_following_links(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            folder = directory / 'files'
            folder.mkdir()
            (folder / 'data').write_bytes(b'12345')
            (directory / 'file-link').symlink_to(folder / 'data')
            (directory / 'dir-link').symlink_to(folder)
            (folder / 'loop').symlink_to(directory)
            self.assertEqual(util.tree_size(directory), 5)
            self.assertEqual(util.tree_size(directory / 'missing'), 0)


if __name__ == "__main__":
    unittest.main()
