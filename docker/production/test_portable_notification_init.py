"""Real owner/mode and seal refusal checks on disposable directories."""
import os
from pathlib import Path
import tempfile
import unittest

from portable_notification_init import derive, CONFIG, APPROVAL
from provision import Refused, dotenv_text
from test_portable_notify import fixture, raw


@unittest.skipUnless(os.geteuid() == 0, "real root ownership required")
class SealTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        base = self.root / "base"
        base.mkdir()
        os.chown(base, 0, 33)
        base.chmod(0o750)
        self.env = base / ".env"
        self.original = dotenv_text("https://127.0.0.1:18443", "UTC", "A"*43+"=", "a"*64, "b"*64).encode("ascii")
        self.env.write_bytes(self.original)
        os.chown(self.env, 0, 33)
        self.env.chmod(0o640)
        self.dest = self.root / "config"
        self.dest.mkdir(mode=0o755)
        self.profile = raw(fixture())

    def test_exact_repeat_and_changed_input_refusal(self):
        self.assertEqual(derive(self.root, self.profile), "CREATED")
        before = {p.name: (p.stat().st_ino, p.read_bytes()) for p in self.dest.iterdir()}
        self.assertEqual(derive(self.root, self.profile), "EXISTING")
        changed = fixture()
        changed["settings"]["rconfig-backup-email"]["host"] = "127.0.0.2"
        with self.assertRaises(Refused):
            derive(self.root, raw(changed))
        self.assertEqual(before, {p.name: (p.stat().st_ino, p.read_bytes()) for p in self.dest.iterdir()})
        self.assertEqual(self.env.read_bytes(), self.original)
        self.env.write_bytes(self.original.replace(b"TIMEZONE=UTC", b"TIMEZONE=Europe/Rome"))
        with self.assertRaises(Refused):
            derive(self.root, self.profile)

    def test_past_and_partial_refused(self):
        with self.assertRaises(ValueError):
            derive(self.root, raw(fixture("2000-01-01 00:00:00")))
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertEqual(derive(self.root, self.profile), "CREATED")
        (self.dest / APPROVAL).unlink()
        with self.assertRaises(Refused):
            derive(self.root, self.profile)
        self.assertTrue((self.dest / CONFIG).is_file())
