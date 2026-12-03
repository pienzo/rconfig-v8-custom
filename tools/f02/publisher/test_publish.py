#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Disposable isolated Linux integration. Run only inside hosted CI fixture."""
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPT = Path(__file__).with_name("publish.py").resolve()
ISSUER = Path(__file__).with_name("issue_grant.py").resolve()
UPLOADER = 2001
PUBLISHER = 2002
READER = 2004
DEVICE = 123
DATA = b"synthetic backup\n"


class PublisherTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="f02-publisher-", dir="/")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.root.chmod(0o755)
        self.grants = self.make_dir("grants", 0, PUBLISHER, 0o750)
        self.claims = self.make_dir("claims", PUBLISHER, PUBLISHER, 0o700)
        self.make_dir("quarantine", 0, 0, 0o755)
        self.jail = self.make_dir("quarantine/123", 0, 0, 0o755)
        self.source = self.make_dir("quarantine/123/incoming", UPLOADER, UPLOADER, 0o750)
        self.lock = self.jail / "session.lock"
        self.lock.touch(mode=0o644)
        self.lock.chmod(0o644)
        self.published = self.make_dir("published", PUBLISHER, READER, 0o750)
        self.final = self.make_dir("published/123", PUBLISHER, READER, 0o750)
        self.private = self.make_dir("published/.private-123", PUBLISHER, PUBLISHER, 0o700)
        self.key = self.root / "publisher.pem"
        self.public = self.root / "public.pem"
        subprocess.run(["/usr/bin/openssl", "genpkey", "-algorithm", "ED25519", "-out", str(self.key)],
                       check=True, capture_output=True, timeout=5)
        subprocess.run(["/usr/bin/openssl", "pkey", "-in", str(self.key), "-pubout", "-out", str(self.public)],
                       check=True, capture_output=True, timeout=5)
        os.chown(self.key, PUBLISHER, PUBLISHER)
        self.key.chmod(0o600)
        self.now = int(time.time())
        self.mapping = self.root / "device-bindings.json"
        self.write(self.mapping, json.dumps({"version": 1, "publisher_uid": PUBLISHER,
                   "publisher_gid": PUBLISHER, "devices": [
                       {"device": DEVICE, "uploader_uid": UPLOADER, "reader_gid": READER}
                   ]}).encode(), 0, 0, 0o600)

    def make_dir(self, name, uid, gid, mode):
        path = self.root / name
        path.mkdir()
        os.chown(path, uid, gid)
        path.chmod(mode)
        return path

    def write(self, path, data, uid, gid, mode):
        path.write_bytes(data)
        os.chown(path, uid, gid)
        path.chmod(mode)

    def grant(self, run, name, nonce=None, expired=False):
        grant = {"version": 1, "run": run, "rule": 456, "device": DEVICE,
                 "start": self.now - 10, "deadline": self.now - 1 if expired else self.now + 120,
                 "nonce": nonce or os.urandom(16).hex(), "filename": name,
                 "uploader_uid": UPLOADER, "reader_gid": READER, "max_bytes": 4096}
        self.write(self.grants / (str(run) + ".json"), json.dumps(grant).encode(), 0, PUBLISHER, 0o440)
        return grant

    def upload(self, grant, data=DATA, digest=None):
        self.write(self.source / grant["filename"], data, UPLOADER, UPLOADER, 0o640)
        manifest = {"version": 1, "device": DEVICE, "nonce": grant["nonce"],
                    "filename": grant["filename"], "size": len(data),
                    "sha256": digest or hashlib.sha256(data).hexdigest()}
        self.write(self.source / "backup.ready.json", json.dumps(manifest).encode(),
                   UPLOADER, UPLOADER, 0o640)

    def call(self, grant, crash=None):
        if crash is None:
            args = [sys.executable, str(SCRIPT), str(self.root), str(grant["run"])]
        else:
            # Inject interruption only in this test child, never in the
            # production publisher or through its CLI/environment.
            code = ("import os,sys;sys.path.insert(0,sys.argv[1]);import publish;"
                    "setattr(publish,sys.argv[2],lambda *a,**kw:os._exit(79));"
                    "publish.publish(sys.argv[3],int(sys.argv[4]))")
            args = [sys.executable, "-c", code, str(SCRIPT.parent), crash,
                    str(self.root), str(grant["run"])]
        return subprocess.run(args, user=PUBLISHER, group=PUBLISHER, extra_groups=[UPLOADER, READER],
                              capture_output=True, timeout=15)

    def refuse(self, grant):
        result = self.call(grant)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"F02 publication refused.\n")

    def verify(self, result, grant):
        self.assertEqual(result.returncode, 0, result.stderr.decode("ascii", "replace"))
        self.assertEqual(result.stderr, b"")
        self.assertEqual(result.stdout.count(b"\n"), 1)
        payload, signature = [base64.b64decode(x, validate=True) for x in result.stdout.strip().split(b".")]
        fields = json.loads(payload)
        final = self.final / grant["filename"]
        st = final.lstat()
        self.assertEqual(fields, [1, grant["run"], grant["rule"], DEVICE, grant["start"],
                                  grant["deadline"], grant["nonce"], grant["filename"],
                                  hashlib.sha256(DATA).hexdigest(), st.st_size, st.st_dev,
                                  st.st_ino, st.st_mtime_ns // 1000000000, st.st_ctime_ns // 1000000000,
                                  st.st_mtime_ns % 1000000000, st.st_ctime_ns % 1000000000])
        self.assertEqual(st.st_uid, PUBLISHER)
        self.assertEqual(st.st_gid, READER)
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o440)
        self.assertEqual(st.st_nlink, 1)
        (self.root / "proof").write_bytes(b"rconfig-f02-publication-v1\0" + payload)
        (self.root / "signature").write_bytes(signature)
        subprocess.run(["/usr/bin/openssl", "pkeyutl", "-verify", "-rawin", "-pubin",
                        "-inkey", str(self.public), "-in", str(self.root / "proof"),
                        "-sigfile", str(self.root / "signature")],
                       check=True, capture_output=True, timeout=5)
        native = subprocess.run(["/usr/local/bin/f02-safe-digest", str(self.published), str(DEVICE),
                                 grant["filename"], str(st.st_dev), str(st.st_ino), str(st.st_size),
                                 str(st.st_mtime_ns // 1000000000), str(st.st_ctime_ns // 1000000000),
                                 "1", "4096"], user=READER, group=READER, extra_groups=[],
                                check=True, capture_output=True, timeout=12)
        evidence = json.loads(native.stdout)
        self.assertEqual(evidence["sha256"], fields[8])
        self.assertEqual(evidence["mtime_ns"], fields[14])
        self.assertEqual(evidence["ctime_ns"], fields[15])
        self.assertEqual(evidence["inode"], fields[11])
        self.assertEqual(evidence["device"], fields[10])
        for uid, gid, args, expected in [
            (READER, READER, ["-r", str(final)], 0),
            (READER, READER, ["-w", str(final)], 1),
            (UPLOADER, UPLOADER, ["-r", str(final)], 1),
            (UPLOADER, UPLOADER, ["-r", str(self.key)], 1),
            (UPLOADER, UPLOADER, ["-w", str(self.lock)], 1),
            (UPLOADER, UPLOADER, ["-w", str(self.grants)], 1),
        ]:
            self.assertEqual(subprocess.run(["/usr/bin/test", *args], user=uid, group=gid,
                                            extra_groups=[], timeout=5).returncode, expected)
        return st.st_ino

    def test_authorized_grant_issuance_and_publisher(self):
        scope = {"version": 1, "run": 10, "rule": 456, "device": DEVICE,
                 "start": self.now - 10, "deadline": self.now + 120,
                 "filename": "issued.cfg", "max_bytes": 4096}

        def issue(value=scope, uid=UPLOADER, user=0):
            return subprocess.run([sys.executable, str(ISSUER), str(self.root), str(uid)],
                                  input=json.dumps(value).encode() + b"\n",
                                  user=user, group=user, extra_groups=[],
                                  capture_output=True, timeout=10)

        def refused(result):
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(result.stderr, b"F02 grant issuance refused.\n")

        refused(issue(uid=READER))
        refused(issue(dict(scope, device=DEVICE + 1)))
        refused(issue(dict(scope, filename="../bad.cfg")))
        refused(issue(dict(scope, deadline=self.now - 1)))
        refused(issue(user=UPLOADER))
        self.assertFalse(list(self.grants.iterdir()))
        self.mapping.chmod(0o644)
        refused(issue())
        self.mapping.chmod(0o600)

        result = issue()
        self.assertEqual(result.returncode, 0, result.stderr)
        grant_path = self.grants / "10.json"
        grant = json.loads(grant_path.read_bytes())
        response = json.loads(result.stdout)
        self.assertEqual(response["nonce"], grant["nonce"])
        self.assertRegex(grant["nonce"], r"\A[a-f0-9]{32}\Z")
        self.assertEqual(grant["uploader_uid"], UPLOADER)
        self.assertEqual(grant["reader_gid"], READER)
        self.assertEqual(grant_path.stat().st_uid, 0)
        self.assertEqual(grant_path.stat().st_gid, PUBLISHER)
        self.assertEqual(stat.S_IMODE(grant_path.stat().st_mode), 0o440)
        original = grant_path.read_bytes()
        original_inode = grant_path.stat().st_ino
        self.assertEqual(issue().stdout, result.stdout)
        refused(issue(dict(scope, rule=scope["rule"] + 1)))
        refused(issue(dict(scope, filename="other.cfg")))
        self.assertEqual(grant_path.read_bytes(), original)
        self.assertEqual(grant_path.stat().st_ino, original_inode)
        (self.grants / ".issue-11").touch()
        refused(issue(dict(scope, run=11)))
        self.assertFalse((self.grants / "11.json").exists())
        self.upload(grant)
        self.verify(self.call(grant), grant)

    def test_delivery_refusal_recovery_and_same_content(self):
        first = self.grant(1, "first.cfg")
        self.refuse(first)  # missing manifest
        self.upload(first, digest="0" * 64)
        self.refuse(first)
        self.assertFalse(list(self.private.iterdir()))
        self.assertFalse(list(self.claims.iterdir()))
        self.upload(first)
        with self.lock.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            self.refuse(first)  # an active writer session
        self.assertEqual(self.call(first, "rename_exclusive").returncode, 79)
        pending = self.private / (".pending-" + first["nonce"])
        self.assertTrue(pending.is_file())
        self.assertFalse((self.final / first["filename"]).exists())
        original_inode = pending.stat().st_ino
        self.assertTrue((self.claims / (first["nonce"] + ".json")).is_file())
        # Recovery must not depend on the uploader or re-copy its file.
        (self.source / first["filename"]).unlink()
        (self.source / "backup.ready.json").unlink()
        proof = self.call(first)
        self.assertEqual(self.verify(proof, first), original_inode)
        self.assertEqual(self.call(first).stdout, proof.stdout)
        self.assertFalse(pending.exists())

        # Independent grant + new inode, identical valid backup contents.
        second = self.grant(2, "second.cfg")
        self.upload(second)
        self.assertEqual(self.call(second, "sign").returncode, 79)
        self.assertTrue((self.final / second["filename"]).is_file())
        second_proof = self.call(second)
        self.assertNotEqual(self.verify(second_proof, second), original_inode)
        self.assertEqual(self.call(second).stdout, second_proof.stdout)

        reused = self.grant(3, "reused.cfg", nonce=first["nonce"])
        self.upload(reused)
        self.refuse(reused)
        self.assertFalse((self.final / reused["filename"]).exists())
        expired = self.grant(4, "expired.cfg", expired=True)
        self.upload(expired)
        self.refuse(expired)
        # Existing destination is never overwritten, even with correct hash.
        occupied = self.grant(5, "occupied.cfg")
        self.upload(occupied)
        shutil.copyfile(self.final / first["filename"], self.final / occupied["filename"])
        self.refuse(occupied)
        # A privileged test controller replaces a previously published inode.
        # Recovery must not sign even if contents are byte-identical.
        victim = self.final / first["filename"]
        victim.rename(self.final / "old-first.cfg")
        self.write(victim, DATA, PUBLISHER, READER, 0o440)
        self.refuse(first)
        self.assertEqual(len(list(self.claims.iterdir())), 2)


if __name__ == "__main__":
    if os.geteuid() != 0 or os.environ.get("F02_PUBLISHER_DISPOSABLE") != "1":
        sys.exit("Disposable root fixture required")
    unittest.main(verbosity=2)
