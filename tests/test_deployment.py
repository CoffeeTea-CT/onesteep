import tempfile
import unittest
from pathlib import Path
from runner.deployment import install_code
from runner.util import RunnerError, process_lock


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source, self.dest = self.root / 'src', self.root / 'dest'
        (self.source / 'runner').mkdir(parents=True)
        (self.source / 'ui').mkdir()
        (self.source / 'runner/main.py').write_text('version=1')
        (self.source / 'ui/index.html').write_text('UI')
        (self.source / 'README.md').write_text('docs')
        (self.source / 'VERSION').write_text('2.2.0\n')

    def tearDown(self): self.temp.cleanup()

    def test_unchanged_install_does_not_rotate(self):
        self.assertTrue(install_code(self.source, self.dest)['changed'])
        self.assertEqual((self.dest / 'app/VERSION').read_text(), '2.2.0\n')
        before = (self.dest / 'app').stat().st_ino
        self.assertFalse(install_code(self.source, self.dest)['changed'])
        self.assertEqual(before, (self.dest / 'app').stat().st_ino)
        self.assertFalse((self.dest / 'app-previous').exists())

    def test_multiple_updates_keep_one_previous_and_preserve_state(self):
        install_code(self.source, self.dest)
        (self.dest / 'runner.db').write_text('KEEP STATE')
        for i in range(2, 5):
            (self.source / 'runner/main.py').write_text('version=' + str(i))
            install_code(self.source, self.dest)
        self.assertEqual((self.dest / 'app-previous/runner/main.py').read_text(), 'version=3')
        self.assertEqual((self.dest / 'runner.db').read_text(), 'KEEP STATE')
        self.assertEqual(len(list(self.dest.glob('app-previous*'))), 1)

    def test_removed_source_file_is_not_left_in_new_install(self):
        extra = self.source / 'runner/old.py'; extra.write_text('old')
        install_code(self.source, self.dest)
        extra.unlink()
        install_code(self.source, self.dest)
        self.assertFalse((self.dest / 'app/runner/old.py').exists())

    def test_modified_previous_is_preserved_and_upgrade_refused(self):
        install_code(self.source, self.dest)
        (self.source / 'runner/main.py').write_text('version=2'); install_code(self.source, self.dest)
        (self.dest / 'app-previous/user-note.txt').write_text('KEEP')
        (self.source / 'runner/main.py').write_text('version=3')
        with self.assertRaises(RunnerError): install_code(self.source, self.dest)
        self.assertEqual((self.dest / 'app/runner/main.py').read_text(), 'version=2')
        self.assertEqual((self.dest / 'app-previous/user-note.txt').read_text(), 'KEEP')

    def test_running_service_prevents_install(self):
        with process_lock(self.dest / 'service.lock'):
            with self.assertRaises(RunnerError): install_code(self.source, self.dest)
        self.assertFalse((self.dest / 'app').exists())
