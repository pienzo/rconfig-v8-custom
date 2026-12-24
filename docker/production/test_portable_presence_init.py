# SPDX-License-Identifier: GPL-3.0-or-later
import os
from pathlib import Path
import tempfile
import unittest

import portable_presence_init as pp


@unittest.skipUnless(os.geteuid() == 0, "real root ownership required")
class PresenceSealTests(unittest.TestCase):
    def test_create_and_repeat(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path).resolve()
            self.assertEqual(pp.derive(root), "CREATED")
            marker = root / pp.MARKER
            original = marker.stat()
            self.assertEqual(marker.read_text(), pp.VALUE)
            self.assertEqual(pp.derive(root), "EXISTING")
            self.assertEqual((original.st_ino, original.st_mtime_ns, original.st_mode),
                             (marker.stat().st_ino, marker.stat().st_mtime_ns, marker.stat().st_mode))
            self.assertEqual(marker.stat().st_mode & 0o777, 0o444)

    def test_refuse_tamper_and_foreign_entries(self):
        for case in ("content", "mode", "foreign", "symlink", "directory"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as path:
                root = Path(path).resolve()
                pp.derive(root)
                marker = root / pp.MARKER
                if case == "content":
                    marker.write_text("invalid")
                elif case == "mode":
                    marker.chmod(0o644)
                elif case == "foreign":
                    (root / "unexpected").touch()
                elif case == "symlink":
                    marker.unlink()
                    marker.symlink_to("/dev/null")
                else:
                    root.chmod(0o777)
                with self.assertRaises((pp.Refused, OSError)):
                    pp.derive(root)
