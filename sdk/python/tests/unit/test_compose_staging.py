"""Exercise native Compose uploads against a real Linux guest filesystem."""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from akernel_sdk._compose import _upload_native_context


@unittest.skipUnless(sys.platform == "linux", "requires Linux guest tools")
class NativeContextStagingTest(unittest.TestCase):
    def setUp(self):
        source = tempfile.TemporaryDirectory()
        self.addCleanup(source.cleanup)
        self.source = Path(source.name)
        guest = tempfile.TemporaryDirectory(
            dir=os.getenv("AKERNEL_TEST_STAGING_VOLUME")
        )
        self.addCleanup(guest.cleanup)
        self.target = Path(guest.name) / "project"
        self.target.mkdir()
        self.sandbox = MagicMock()
        files = self.sandbox.files
        files.make_dir.side_effect = lambda p: Path(p).mkdir(exist_ok=True)
        files.rename.side_effect = os.replace

        def remove(path):
            if Path(path).is_dir():
                shutil.rmtree(path)
            else:
                Path(path).unlink()

        files.remove.side_effect = remove
        self.peak = 0

        def observe():
            used = sum(p.lstat().st_blocks * 512 for p in self.target.rglob("*"))
            self.peak = max(self.peak, used)

        def upload(local, remote):
            self.assertTrue(Path(local).is_file())
            shutil.copyfile(local, remote)
            observe()

        def run(command, *, check, timeout=60):
            subprocess.run(command, shell=True, check=check, timeout=timeout)
            observe()

        files.copy_from_local.side_effect = upload
        self.sandbox.commands.run.side_effect = run

    def upload(self):
        _upload_native_context(self.sandbox, self.source, str(self.target))

    def test_many_small_files_share_bounded_uploads(self):
        for i in range(600):
            (self.source / str(i)).write_bytes(b"small entry")
        self.upload()
        self.assertEqual(len(list(self.target.iterdir())), 600)
        self.assertLessEqual(self.sandbox.files.copy_from_local.call_count, 2)
        self.assertLessEqual(self.sandbox.commands.run.call_count, 4)
        self.assertFalse(list(self.target.glob(".akernel-*")))

    def test_large_file_needs_space_for_one_copy_and_preserves_metadata(self):
        size = 16 * 1024 * 1024
        directory = self.source / "files with spaces"
        directory.mkdir(mode=0o750)
        executable = directory / "run"
        executable.write_bytes(b"X" * size)
        executable.chmod(0o751)
        (self.source / "entry").symlink_to("files with spaces/run")
        (self.source / "missing").symlink_to("absent")
        (self.target / "unrelated").write_text("keep")
        self.upload()
        result = self.target / "files with spaces" / "run"
        self.assertEqual(result.read_bytes(), executable.read_bytes())
        self.assertEqual(stat.S_IMODE(result.stat().st_mode), 0o751)
        self.assertEqual(stat.S_IMODE(result.parent.stat().st_mode), 0o750)
        self.assertEqual(os.readlink(self.target / "entry"), "files with spaces/run")
        self.assertEqual(os.readlink(self.target / "missing"), "absent")
        self.assertEqual((self.target / "unrelated").read_text(), "keep")
        self.assertLess(self.peak, size + 1024 * 1024)
        self.assertFalse(list(self.target.glob(".akernel-*")))

    def test_failed_large_file_install_discards_only_its_staged_data(self):
        source = self.source / "existing"
        source.write_bytes(b"X" * 2 * 1024 * 1024)
        existing = self.target / source.name
        existing.write_text("original")
        failure = OSError("rename failed")
        self.sandbox.files.rename.side_effect = failure
        with self.assertRaises(OSError) as raised:
            self.upload()
        self.assertIs(raised.exception, failure)
        self.assertEqual(existing.read_text(), "original")
        self.assertFalse(list(self.target.glob(".akernel-*")))
