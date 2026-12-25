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
