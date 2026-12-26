# SPDX-License-Identifier: GPL-3.0-or-later
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import portable_tls as tls
from portable_init import DIRS, FILES, initialize
from provision import Refused


class TrustedTLS(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name)
        cls.origin = "https://rconfig-ci.example.invalid:28443"
        cls.run_openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                        "-subj", "/CN=Disposable CI CA", "-addext", "basicConstraints=critical,CA:TRUE",
                        "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", "ca.key", "-out", "ca.pem")
        cls.run_openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=rconfig-ci.example.invalid",
                        "-keyout", "privkey.pem", "-out", "server.csr")
        (cls.root / "extensions").write_text("basicConstraints=critical,CA:FALSE\n"
                                             "extendedKeyUsage=serverAuth\n"
                                             "subjectAltName=DNS:rconfig-ci.example.invalid,IP:127.0.0.1\n")
        cls.run_openssl("x509", "-req", "-in", "server.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
                        "-CAcreateserial", "-days", "2", "-extfile", "extensions", "-out", "fullchain.pem")
        cls.chain, cls.key, cls.ca = [(cls.root / name).read_bytes()
                                      for name in ("fullchain.pem", "privkey.pem", "ca.pem")]

    @classmethod
    def run_openssl(cls, *args):
        subprocess.run(["openssl", *args], cwd=cls.root, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_exact_origin_and_explicit_address(self):
        for origin, address, port in ((self.origin, "127.0.0.1", "28443"),
                                      ("https://rconfig-ci.example.invalid", "10.0.0.5", "443")):
            self.assertEqual(tls.endpoint(origin, address, port), origin)
        for args in ((self.origin, "0.0.0.0", "28443"), (self.origin, "224.1.1.1", "28443"),
                     (self.origin, "::", "28443"), (self.origin, "127.0.0.1", "443"),
                     ("http://rconfig-ci.example.invalid", "127.0.0.1", "80")):
            with self.subTest(args=args), self.assertRaises((Refused, ValueError)):
                tls.endpoint(*args)

    def test_dns_and_ip_trusted(self):
        tls.verify(self.chain, self.key, self.ca, self.origin)
        tls.verify(self.chain, self.key, self.ca, "https://127.0.0.1")

    def test_wrong_name_key_anchor_or_extra_bytes_refused(self):
        for args in ((self.chain, self.key, self.ca, "https://other.example.invalid"),
                     (self.chain, self.key, self.ca, "https://127.0.0.2"),
                     (self.chain, (self.root / "ca.key").read_bytes(), self.ca, self.origin),
                     (self.chain, self.key, self.chain, self.origin),
                     (self.chain + b"unexpected", self.key, self.ca, self.origin),
                     (self.chain, self.key + b"unexpected", self.ca, self.origin),
                     (self.ca, (self.root / "ca.key").read_bytes(), self.ca, self.origin)):
            with self.subTest(case=args[-1]), self.assertRaises((Refused, subprocess.SubprocessError)):
                tls.verify(*args)

    @unittest.skipUnless(os.geteuid() == 0, "root filesystem metadata required")
    def test_input_modes_links_and_sealed_repeat(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            source = root / "input"
            source.mkdir(mode=0o700)
            for name, data, mode in (("fullchain.pem", self.chain, 0o444), ("privkey.pem", self.key, 0o400),
                                     ("ca.pem", self.ca, 0o444)):
                p = source / name
                p.write_bytes(data)
                p.chmod(mode)
            def read():
                return tls.bundle(source, self.origin, "127.0.0.1", "28443")
            trusted = read()
            key_path = source / "privkey.pem"
            key_path.chmod(0o644)
            with self.assertRaises(Refused):
                read()
            key_path.chmod(0o400)
            os.link(key_path, root / "alias")
            with self.assertRaises(Refused):
                read()
            (root / "alias").unlink()
            key_path.rename(root / "real")
            key_path.symlink_to(root / "real")
            with self.assertRaises(OSError):
                read()
            key_path.unlink()
            (root / "real").rename(key_path)
            for name in DIRS:
                (root / name).mkdir()
            self.assertEqual(initialize(root, self.origin, "UTC", lambda: None, trusted=trusted), "created")
            before = {name: ((root / name).read_bytes(), (root / name).stat().st_ino) for name in FILES}
            self.assertEqual(before["tls/rconfig_https_chain"][0], self.chain)
            self.assertEqual(before["tls/rconfig_https_key"][0], self.key)
            self.assertEqual(initialize(root, self.origin, "UTC", lambda: self.fail(), trusted=read()), "existing")
            altered = tls.bundle(source, self.origin, "127.0.0.2", "28443")
            with self.assertRaises(Refused):
                initialize(root, self.origin, "UTC", lambda: self.fail(), trusted=altered)
            with self.assertRaises(Refused):
                initialize(root, self.origin, "UTC", lambda: self.fail())
            self.assertEqual(before, {name: ((root / name).read_bytes(), (root / name).stat().st_ino) for name in FILES})

    @unittest.skipUnless(os.geteuid() == 0, "root filesystem metadata required")
    def test_explicit_renewal_refusal_and_crash_resume(self):
        import fcntl
        import hashlib
        from unittest.mock import patch
        from portable_init import rotate_tls, signature

        def material(chain, key, ca, bind="127.0.0.1"):
            return {"chain": chain.decode("ascii"), "key": key.decode("ascii"),
                    "seal": {"bind": bind, **{k: hashlib.sha256(v).hexdigest()
                                             for k, v in (("chain", chain), ("key", key), ("ca", ca))}}}
        self.run_openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj",
                         "/CN=rconfig-ci.example.invalid", "-keyout", "renew.key", "-out", "renew.csr")
        self.run_openssl("x509", "-req", "-in", "renew.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
                         "-CAcreateserial", "-days", "2", "-extfile", "extensions", "-out", "renew.pem")
        chain, key = [(self.root / name).read_bytes() for name in ("renew.pem", "renew.key")]
        tls.verify(chain, key, self.ca, self.origin)
        old, new = material(self.chain, self.key, self.ca), material(chain, key, self.ca)
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            for name in DIRS:
                (root / name).mkdir()
            initialize(root, self.origin, "UTC", lambda: None, trusted=old)
            def capture():
                return {name: ((root / name).read_bytes(), (root / name).stat().st_ino) for name in FILES}
            before = capture()
            def rotate(target=new, apply=False, origin=self.origin, timezone="UTC", data=lambda: None):
                return rotate_tls(root, origin, timezone, target, data, apply=apply)
            self.assertEqual(rotate(old), "existing")
            self.assertEqual(rotate(), "ready")
            with self.assertRaises(Refused):
                rotate(material(chain, key, self.ca, "127.0.0.2"), True)
            with self.assertRaises(Refused):
                rotate(apply=True, timezone="Europe/Rome")
            with self.assertRaises(Refused):
                rotate(apply=True, origin="https://other.example.invalid:28443")
            with self.assertRaises(Refused):
                rotate(apply=True, data=lambda: (_ for _ in ()).throw(Refused("missing data")))
            with self.assertRaises(Refused):
                initialize(root, self.origin, "UTC", lambda: self.fail(), trusted=new)
            with (root / "state/lock").open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    rotate(apply=True)
            self.assertEqual(capture(), before)
            # Interrupt second atomic replacement after chain has been installed.
            real_replace = os.replace
            def interrupted(src, dst):
                if dst == root / "tls/rconfig_https_key":
                    raise OSError("simulated interruption")
                real_replace(src, dst)
            with patch("portable_init.os.replace", side_effect=interrupted):
                with self.assertRaises(OSError):
                    rotate(apply=True)
            journal = root / "state/tls-rotation.json"
            self.assertTrue(journal.exists())
            self.assertEqual((root / "tls/rconfig_https_chain").read_bytes(), chain)
            self.assertEqual((root / "tls/rconfig_https_key").read_bytes(), self.key)
            with self.assertRaises(Refused):
                initialize(root, self.origin, "UTC", lambda: self.fail(), trusted=new)
            with self.assertRaises(Refused):
                rotate(old, True)
            partial = capture()
            self.assertEqual(rotate(), "resume")
            self.assertEqual(capture(), partial)
            # The journal must also refuse unrelated secret drift.
            env = root / "config/.env"
            original = env.read_bytes()
            env.write_bytes(original + b"\n")
            with self.assertRaises(Refused):
                rotate(apply=True)
            env.write_bytes(original)
            self.assertEqual(rotate(apply=True), "rotated")
            self.assertFalse(journal.exists())
            after = capture()
            self.assertEqual(after["tls/rconfig_https_chain"][0], chain)
            self.assertEqual(after["tls/rconfig_https_key"][0], key)
            self.assertEqual({k: v for k, v in before.items() if not k.startswith("tls/")},
                             {k: v for k, v in after.items() if not k.startswith("tls/")})
            self.assertEqual(rotate(apply=True), "existing")
            self.assertEqual(capture(), after)
            self.assertEqual(signature(root), {k: hashlib.sha256(v[0]).hexdigest()
                                               for k, v in after.items()})
            self.assertEqual(initialize(root, self.origin, "UTC", lambda: self.fail(),
                                        trusted=new), "existing")
