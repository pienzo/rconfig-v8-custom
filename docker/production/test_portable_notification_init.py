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

    def test_maintenance_check_rotation_repeat_and_revoke(self):
        from portable_notification_init import maintain

        derive(self.root, self.profile)
        changed = fixture()
        changed["settings"]["rconfig-backup-email"]["password"] = "replacement-synthetic"
        changed["settings"]["rconfig-backup-email"]["recipient"] = "other@example.invalid"
        new = raw(changed)
        before = {p.name: (p.stat().st_ino, p.read_bytes()) for p in self.dest.iterdir()}
        self.assertEqual(maintain(self.root, self.profile, new), "READY")
        self.assertEqual(before, {p.name: (p.stat().st_ino, p.read_bytes()) for p in self.dest.iterdir()})
        self.assertEqual(maintain(self.root, self.profile, new, True), "UPDATED")
        after = {p.name: (p.stat().st_ino, p.read_bytes()) for p in self.dest.iterdir()}
        self.assertEqual(maintain(self.root, self.profile, new, True), "EXISTING")
        self.assertEqual(after, {p.name: (p.stat().st_ino, p.read_bytes()) for p in self.dest.iterdir()})
        disabled = b'{"version":1,"settings":{}}'
        with self.assertRaises(Refused):
            maintain(self.root, self.profile, disabled, True)
        self.assertEqual(maintain(self.root, new, disabled, True), "UPDATED")
        self.assertEqual(derive(self.root, disabled), "EXISTING")
        self.assertEqual(maintain(self.root, disabled, new, True), "UPDATED")
        self.assertEqual(derive(self.root, new), "EXISTING")
        self.assertEqual(self.env.read_bytes(), self.original)

    def test_maintenance_interrupted_pair_resumes_only_exact_inputs(self):
        from unittest.mock import patch
        from portable_notification_init import maintain, atomic_write, JOURNAL

        derive(self.root, self.profile)
        changed = fixture()
        changed["settings"]["rconfig-backup-email"]["host"] = "127.0.0.2"
        new = raw(changed)

        def fail_approval(dest, name, *args):
            if name == APPROVAL:
                raise OSError("synthetic interruption")
            return atomic_write(dest, name, *args)

        with patch("portable_notification_init.atomic_write", side_effect=fail_approval):
            with self.assertRaises(OSError):
                maintain(self.root, self.profile, new, True)
        self.assertTrue((self.dest / JOURNAL).is_file())
        with self.assertRaises(Refused):
            derive(self.root, new)
        with self.assertRaises(Refused):
            maintain(self.root, self.profile, b'{"version":1,"settings":{}}', True)
        self.assertEqual(maintain(self.root, self.profile, new), "RESUME")
        self.assertEqual(maintain(self.root, self.profile, new, True), "UPDATED")
        self.assertEqual(derive(self.root, new), "EXISTING")

    def test_maintenance_stale_floor_foreign_entry_and_locked_volume(self):
        from portable_notification_init import maintain, locked

        derive(self.root, self.profile)
        with self.assertRaises(ValueError):
            maintain(self.root, self.profile, raw(fixture("2000-01-01 00:00:00")))
        disabled = b'{"version":1,"settings":{}}'
        with locked(self.dest):
            with self.assertRaises(BlockingIOError):
                maintain(self.root, self.profile, disabled, True)
        (self.dest / "foreign").write_text("never delete")
        with self.assertRaises(Refused):
            maintain(self.root, self.profile, disabled, True)
        self.assertEqual((self.dest / "foreign").read_text(), "never delete")

    def test_selective_channel_revocation_removes_credentials(self):
        from portable_notification_init import maintain

        both = fixture()
        both["settings"]["custom-backup-notifications"]["local_presence_events_telegram"] = "presence.present"
        both["settings"]["rconfig-telegram"] = {"enabled": True, "bot_token": "synthetic", "chat_id": "123"}
        derive(self.root, raw(both))
        self.assertEqual(maintain(self.root, raw(both), self.profile, True), "UPDATED")
        self.assertNotIn(b"bot_token", (self.dest / CONFIG).read_bytes())
        self.assertEqual(derive(self.root, self.profile), "EXISTING")
