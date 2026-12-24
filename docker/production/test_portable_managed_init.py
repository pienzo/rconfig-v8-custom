"""Portable Managed config contract tests; root cases use disposable paths."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from portable_managed_init import derive, public_value
from provision import Refused, dotenv_text


class ManagedConfigTest(unittest.TestCase):
    def public_key(self):
        private = subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519"],
                                 check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
        return subprocess.run(["openssl", "pkey", "-pubout"], input=private,
                              check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout

    def test_derivation_accepts_only_ed25519(self):
        key = public_value(self.public_key())
        self.assertRegex(key, r"^base64:[A-Za-z0-9+/]{43}=$")
        with self.assertRaises(subprocess.SubprocessError):
            public_value(b"invalid-key")
        other = subprocess.run(["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256"],
                               check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
        other_pub = subprocess.run(["openssl", "pkey", "-pubout"], input=other,
                                   check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
        with self.assertRaises(Refused):
            public_value(other_pub)

    @unittest.skipUnless(os.geteuid() == 0, "real root ownership required")
    def test_preserve_and_refuse_changed_base_and_partial_config(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            for name, mode, gid in (("base", 0o750, 33), ("transport", 0o755, 0), ("config", 0o755, 0)):
                folder = root / name
                folder.mkdir()
                os.chown(folder, 0, gid)
                folder.chmod(mode)

            def write(path, raw, mode, gid=0):
                path.write_bytes(raw)
                os.chown(path, 0, gid)
                path.chmod(mode)

            base = root / "base/.env"
            raw = dotenv_text("https://127.0.0.1:18443", "UTC", "A"*43+"=",
                              "a"*64, "b"*64).encode("ascii")
            write(base, raw, 0o640, 33)
            pem = self.public_key()
            write(root / "transport/publisher.pub", pem, 0o444)
            write(root / "transport/provisioning-v1", b"attempt-v1\n", 0o400)
            write(root / "transport/provisioned-v1",
                  json.dumps({"version": 1, "publisher_public": hashlib.sha256(pem).hexdigest()}).encode(),
                  0o400)
            self.assertEqual(derive(root), "CREATED")
            target = root / "config/.env"
            approval = root / "config/managed_runtime_approval"
            fingerprint = target.read_bytes()
            self.assertEqual(derive(root), "EXISTING")
            self.assertEqual(target.read_bytes(), fingerprint)
            self.assertEqual(base.read_bytes(), raw)
            write(base, raw.replace(b"TIMEZONE=UTC", b"TIMEZONE=Europe/Rome"), 0o640, 33)
            with self.assertRaises(Refused):
                derive(root)
            write(base, raw, 0o640, 33)
            approval.unlink()
            with self.assertRaises(Refused):
                derive(root)
            self.assertEqual(target.read_bytes(), fingerprint)


if __name__ == "__main__":
    unittest.main()
