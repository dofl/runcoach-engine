"""The settings file keeps its old content when writing fails, and stays private."""

from __future__ import annotations

import errno
import os
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import config


class SettingsFileTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {})
        env.start()
        self.addCleanup(env.stop)
        self.dir = Path(tmp.name)
        self.path = self.dir / "env"
        self.path.write_text("KEY=secret\n")
        self.path.chmod(0o600)

    def check(self, path: Path, text: str, names: set[str]) -> None:
        self.assertEqual(path.read_text(), text)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual({p.name for p in self.dir.iterdir()}, names)

    def test_full_disk_keeps_the_old_file(self) -> None:
        real = os.fdopen

        def full(*args, **kwargs):
            f = real(*args, **kwargs)

            def write(_text):
                raise OSError(errno.ENOSPC, "No space left on device")

            f.write = write
            return f

        with patch("os.fdopen", full), self.assertRaises(OSError):
            config.save_env_values({"B": "2"}, self.path)
        self.check(self.path, "KEY=secret\n", {"env"})

    def test_new_and_existing_file_are_private(self) -> None:
        new = self.dir / "new"
        config.save_env_values({"B": "2"}, new)
        self.path.chmod(0o644)
        config.save_env_values({"B": "2"}, self.path)
        self.check(new, "B=2\n", {"env", "new"})
        self.check(self.path, "B=2\nKEY=secret\n", {"env", "new"})

    def test_symlink_stays_a_link(self) -> None:
        link = self.dir / "link"
        link.symlink_to(self.path)
        config.save_env_values({"B": "2"}, link)
        self.assertTrue(link.is_symlink())
        self.check(self.path, "B=2\nKEY=secret\n", {"env", "link"})

    def test_file_that_cannot_be_replaced_is_written_in_place(self) -> None:
        inode = self.path.stat().st_ino
        with patch("os.replace", side_effect=OSError(errno.EBUSY, "Device or resource busy")):
            config.save_env_values({"KEY": "x"}, self.path)
        self.assertEqual(self.path.stat().st_ino, inode)
        self.check(self.path, "KEY=x\n", {"env"})


if __name__ == "__main__":
    unittest.main()
