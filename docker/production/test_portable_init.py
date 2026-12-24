import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from portable_init import DIRS, FILES, Refused, initialize, inventory, require_installed_data
from provision import generate_files


class PortableInitializerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name in DIRS:
            (self.root / name).mkdir()
        self.origin = "https://127.0.0.1:18443"

    def test_inventory_refuses_symlink(self):
        target = self.root / "storage"
        target.mkdir()
        (target / "escape").symlink_to("/etc/passwd")
        with self.assertRaises(Refused):
            inventory(target)

    def test_missing_data_never_authorizes_reseed(self):
        for name in ("db-data", "redis-data", "storage"):
            (self.root / name).mkdir()
        with self.assertRaises(Refused):
            require_installed_data(self.root)

    def test_generated_secrets_independent(self):
        first = generate_files(self.origin, "UTC")
        second = generate_files(self.origin, "UTC")
        self.assertNotEqual(first["config/.env"], second["config/.env"])
        self.assertNotEqual(first["secrets/admin_password"], second["secrets/admin_password"])
        for secret in ("mariadb_root_password", "mariadb_app_password", "admin_password"):
            self.assertEqual(len(first["secrets/" + secret][0].strip()), 64)

    @unittest.skipUnless(os.geteuid() == 0, "root filesystem metadata required")
    def test_recreation_refuses_tamper_and_origin_change(self):
        self.assertEqual(initialize(self.root, self.origin, "UTC", lambda: None), "created")
        initial = {name: ((self.root / name).stat().st_ino, (self.root / name).read_bytes()) for name in FILES}
        def not_fresh():
            self.fail("sealed install must not run fresh data check")
        self.assertEqual(initialize(self.root, self.origin, "UTC", not_fresh), "existing")
        self.assertEqual(initial, {name: ((self.root / name).stat().st_ino, (self.root / name).read_bytes()) for name in FILES})
        with self.assertRaises(Refused):
            initialize(self.root, self.origin, "Europe/Rome", not_fresh)
        with self.assertRaises(Refused):
            initialize(self.root, "https://127.0.0.1:18444", "UTC", not_fresh)
        (self.root / "admin/admin_password").write_text("a" * 64 + "\n")
        with self.assertRaises(Refused):
            initialize(self.root, self.origin, "UTC", not_fresh)

    @unittest.skipUnless(os.geteuid() == 0, "root filesystem metadata required")
    def test_partial_attempt_never_restarts(self):
        with patch("portable_init.generate_tls", side_effect=OSError):
            with self.assertRaises(OSError):
                initialize(self.root, self.origin, "UTC", lambda: None)
        self.assertTrue((self.root / "state/attempt").exists())
        self.assertFalse((self.root / "state/sealed.json").exists())
        before = (self.root / "admin/admin_password").read_bytes()
        with self.assertRaises(Refused):
            initialize(self.root, self.origin, "UTC", lambda: None)
        self.assertEqual(before, (self.root / "admin/admin_password").read_bytes())

    @unittest.skipUnless(os.geteuid() == 0, "root filesystem metadata required")
    def test_dirty_volume_refusal_does_not_create_credentials(self):
        (self.root / "config/.env").write_text("sentinel")
        with self.assertRaises(Refused):
            initialize(self.root, self.origin, "UTC", lambda: None)
        self.assertEqual((self.root / "config/.env").read_text(), "sentinel")
        self.assertFalse((self.root / "state/attempt").exists())
        self.assertFalse((self.root / "admin/admin_password").exists())


if __name__ == "__main__":
    unittest.main()
