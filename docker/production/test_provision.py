import base64
import os
from pathlib import Path
import tempfile
import unittest

import provision


class ProvisionTests(unittest.TestCase):
    def test_https_origin(self):
        for origin in ("https://rconfig.example.invalid", "https://rconfig.local:8443", "https://192.0.2.1"):
            self.assertEqual(provision.validate_origin(origin), origin)
        for origin in ("http://rconfig.local", "https://rconfig.local/", "https://rconfig.local/path",
                       "https://user@rconfig.local", "https://rconfig.local?x=1",
                       "https://rconfig.local#x", "https://rconfig.local:0",
                       "https://rconfig.local:65536", "https://-bad.local", "https://bad..local",
                       "https://127.1", "https://999.1.1.1",
                       "https://good.local\nAPP_DEBUG=true"):
            with self.subTest(origin=origin):
                with self.assertRaises(provision.Refused):
                    provision.validate_origin(origin)

    def test_timezone(self):
        self.assertEqual(provision.validate_timezone("UTC"), "UTC")
        self.assertEqual(provision.validate_timezone("Europe/Rome"), "Europe/Rome")
        for value in ("../UTC", "UTC\nAPP_DEBUG=true", "Invalid/Zone"):
            with self.assertRaises(provision.Refused):
                provision.validate_timezone(value)

    def test_generated_secrets_and_closed_defaults(self):
        files = provision.generate_files("https://rconfig.example.invalid", "Europe/Rome")
        dotenv, mode, gid = files["config/.env"]
        pairs = [line.split("=", 1) for line in dotenv.splitlines()]
        settings = dict(pairs)
        self.assertEqual(len(settings), len(pairs))
        self.assertEqual((mode, gid), (0o640, 33))
        self.assertEqual(settings["APP_URL"], "https://rconfig.example.invalid")
        self.assertEqual(settings["APP_FORCE_HTTPS"], "true")
        self.assertEqual(settings["SESSION_SECURE_COOKIE"], "true")
        self.assertEqual(settings["APP_DEBUG"], "false")
        self.assertEqual(settings["MAIL_MAILER"], "log")
        self.assertEqual(settings["DB_DATABASE"], "rconfig")
        self.assertEqual(settings["DB_USERNAME"], "rconfig_app")
        self.assertEqual(len(base64.b64decode(settings["APP_KEY"][7:], validate=True)), 32)
        self.assertEqual(settings["DB_PASSWORD"] + "\n", files["secrets/mariadb_app_password"][0])
        redis_conf = files["secrets/redis.conf"][0]
        self.assertIn("requirepass " + settings["REDIS_PASSWORD"] + "\n", redis_conf)
        self.assertIn("appendfsync always\n", redis_conf)
        for key in provision.DISABLED_FLAGS:
            self.assertEqual(settings[key], "false")
        for key in ("RCONFIG_EXTERNAL_BACKUP_INTAKE_ROOT", "RCONFIG_F02_PUBLISHER_PUBLIC_KEY", "RCONFIG_F02_RECEIPT_HMAC_KEY"):
            self.assertEqual(settings[key], "")
        passwords = [
            files["secrets/mariadb_root_password"][0].strip(),
            settings["DB_PASSWORD"],
            settings["REDIS_PASSWORD"],
            files["secrets/admin_password"][0].strip(),
        ]
        for value in passwords:
            self.assertRegex(value, r"^[a-f0-9]{64}$")
        self.assertEqual(len(set(passwords)), 4)
        second = provision.generate_files("https://rconfig.example.invalid", "Europe/Rome")
        self.assertNotEqual(files["config/.env"][0], second["config/.env"][0])
        self.assertNotEqual(files["secrets/admin_password"][0], second["secrets/admin_password"][0])

    def test_no_overwrite_and_symlink_refusal(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "secret"
            provision.ensure_absent(path)
            provision.write_exclusive(path, "old\n", 0o640)
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)
            with self.assertRaises(provision.Refused):
                provision.ensure_absent(path)
            with self.assertRaises(FileExistsError):
                provision.write_exclusive(path, "new\n", 0o600)
            self.assertEqual(path.read_text(), "old\n")
            link = Path(directory) / "dangling"
            link.symlink_to(Path(directory) / "missing")
            with self.assertRaises(provision.Refused):
                provision.ensure_absent(link)
            with self.assertRaises(OSError):
                provision.write_exclusive(link, "new\n", 0o600)
            self.assertFalse((Path(directory) / "missing").exists())

    @unittest.skipUnless(os.geteuid() == 0, "root filesystem ownership integration")
    def test_production_ownership_and_no_recreation(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "candidate"
            with patch.object(provision, "BASE", base):
                provision.create("https://rconfig.example.invalid", "UTC")
                for path in (base, base / "config", base / "secrets"):
                    self.assertEqual((path.stat().st_uid, path.stat().st_gid, path.stat().st_mode & 0o777), (0, 0, 0o700))
                for filename in ("config/.env", "secrets/admin_password"):
                    s = (base / filename).stat()
                    self.assertEqual((s.st_uid, s.st_gid, s.st_mode & 0o777), (0, 33, 0o640))
                self.assertEqual((base / "provisioned-v1").read_text(), "production-config-v1\n")
                with self.assertRaises(provision.Refused):
                    provision.create("https://rconfig.example.invalid", "UTC")


if __name__ == "__main__":
    unittest.main()
