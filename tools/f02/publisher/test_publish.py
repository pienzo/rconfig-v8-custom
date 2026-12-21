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
from unittest.mock import patch

import commission
import controller
import install
import provision
from publish import Refused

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

    def test_operator_controller_private_grant_and_admission(self):
        # Numeric IDs in other tests do not require passwd entries. This
        # operational contract deliberately requires dedicated local accounts.
        for uid, name in [(UPLOADER, "f02-controller-upload"), (PUBLISHER, "f02-controller-publisher")]:
            subprocess.run(["/usr/sbin/groupadd", "-g", str(uid), name],
                           check=True, capture_output=True, timeout=5)
            subprocess.run(["/usr/sbin/useradd", "-M", "-u", str(uid), "-g", str(uid),
                            "-s", "/usr/sbin/nologin", name],
                           check=True, capture_output=True, timeout=5)
        mapping = json.loads(self.mapping.read_bytes())
        mapping["devices"][0]["reader_gid"] = 33
        self.write(self.mapping, json.dumps(mapping).encode(), 0, 0, 0o600)
        delivery = self.make_dir("quarantine/123/grants", 0, UPLOADER, 0o750)
        os.chown(self.published, PUBLISHER, 33)
        os.chown(self.final, PUBLISHER, 33)
        scope = {"version": 1, "run": 20, "rule": 456, "device": DEVICE,
                 "start": self.now - 10, "deadline": self.now + 120,
                 "filename": "controller.cfg", "max_bytes": 4096}
        proofs = []

        def reader(operation, data):
            if operation == "authorize-grant":
                self.assertEqual(json.loads(data), [1, 20, DEVICE, "controller.cfg"])
                return json.dumps(scope).encode() + b"\n"
            self.assertEqual(operation, "admit-publication")
            fields = json.loads(base64.b64decode(data.split(b".")[0], validate=True))
            self.assertEqual(fields[1:4], [20, 456, DEVICE])
            self.assertEqual(fields[8], hashlib.sha256(DATA).hexdigest())
            self.assertEqual(fields[11], (self.final / scope["filename"]).stat().st_ino)
            proofs.append(data)
            return b"F02 publication admission recorded (not backup SUCCESS).\n"

        # No grant file if the reader authorizes a different scope.
        def foreign(operation, data):
            return json.dumps(dict(scope, device=DEVICE + 1)).encode() + b"\n"

        with self.assertRaises(Refused):
            controller.authorized_grant(str(self.root), foreign, 20, DEVICE, scope["filename"])
        self.assertFalse(list(self.grants.iterdir()))
        self.assertFalse(list(delivery.iterdir()))
        controller.authorized_grant(str(self.root), reader, 20, DEVICE, scope["filename"])
        delivered = delivery / "20.json"
        grant = json.loads((self.grants / "20.json").read_bytes())
        response = json.loads(delivered.read_bytes())
        self.assertEqual(response["nonce"], grant["nonce"])
        self.assertEqual(set(response), {"version", "run", "device", "start", "deadline",
                                         "filename", "nonce", "max_bytes"})
        inode = delivered.stat().st_ino
        controller.authorized_grant(str(self.root), reader, 20, DEVICE, scope["filename"])
        self.assertEqual(delivered.stat().st_ino, inode)
        self.assertEqual(delivered.stat().st_uid, 0)
        self.assertEqual(delivered.stat().st_gid, UPLOADER)
        self.assertEqual(stat.S_IMODE(delivered.stat().st_mode), 0o440)
        for uid, gid, flag, expected in [(UPLOADER, UPLOADER, "-r", 0),
                                         (UPLOADER, UPLOADER, "-w", 1),
                                         (READER, 33, "-r", 1)]:
            self.assertEqual(subprocess.run(["/usr/bin/test", flag, str(delivered)],
                                            user=uid, group=gid, extra_groups=[],
                                            timeout=5).returncode, expected)
        with self.assertRaises(Refused):
            controller.publish_and_admit(str(self.root), reader, 20)
        self.assertEqual(proofs, [])
        self.upload(grant)
        controller.publish_and_admit(str(self.root), reader, 20)
        controller.publish_and_admit(str(self.root), reader, 20)
        self.assertEqual(len(proofs), 2)
        self.assertEqual(proofs[0], proofs[1])
        self.assertEqual((self.final / scope["filename"]).stat().st_gid, 33)

    def test_controller_reader_pins_container_and_private_pipe(self):
        container_id = "a" * 64
        image_id = "sha256:" + "b" * 64
        target = "/external-backups"
        reader = controller.DockerReader(str(self.root), {
            "version": 1, "container_id": container_id, "image_id": image_id,
            "intake_destination": target,
        })
        metadata = f"{container_id} {image_id} true false true\n".encode()
        mount = {"Type": "bind", "Source": str(self.published),
                 "Destination": target, "RW": False}
        private = b"private-test-input\n"
        with patch.object(controller, "command", side_effect=[
            metadata, json.dumps([dict(mount, RW=True)]).encode(),
        ]) as call:
            with self.assertRaises(Refused):
                reader("admit-publication", private)
            self.assertEqual(call.call_count, 2)
        with patch.object(controller, "command", side_effect=[
            metadata.replace(image_id.encode(), b"sha256:" + b"c" * 64),
        ]) as call:
            with self.assertRaises(Refused):
                reader("admit-publication", private)
            self.assertEqual(call.call_count, 1)
        with patch.object(controller, "command", side_effect=[
            metadata, json.dumps([mount]).encode(), b"synthetic-response\n",
        ]) as call:
            self.assertEqual(reader("admit-publication", private), b"synthetic-response\n")
            args = call.call_args.args
            self.assertEqual(args[0], controller.DOCKER + [
                "exec", "-i", "--user", "1000:33", "--workdir", "/var/www/html/rconfig",
                container_id, "php", "artisan", "rconfig:f02-admit-publication"])
            self.assertEqual(args[1], private)
            self.assertNotIn(private.decode(), args[0])
        with self.assertRaises(Refused):
            reader("unapproved-command", private)

    def test_provision_distribution_allowlist(self):
        for version in ('12', '13'):
            provision.require_supported_os(f'ID=debian\nVERSION_ID="{version}"\n')
        for content in ('ID=ubuntu\nVERSION_ID="13"', 'ID=debian\nVERSION_ID="11"',
                        'ID=debian\nVERSION_ID="14"', 'ID=debian',
                        'ID=debian\nID=ubuntu\nVERSION_ID="13"',
                        'ID=debian\nVERSION_ID="12"\nVERSION_ID="13"'):
            with self.subTest(content=content), self.assertRaises(Refused):
                provision.require_supported_os(content)

    def test_offline_host_tool_install(self):
        source = self.make_dir("reviewed-source", 0, 0, 0o755)
        (source / "systemd").mkdir()
        for name in install.MODULES:
            shutil.copyfile(SCRIPT.parent / name, source / name)
        for name in install.UNITS:
            shutil.copyfile(SCRIPT.parent / "systemd" / name, source / "systemd" / name)
        units = self.make_dir("systemd-units", 0, 0, 0o755)
        destination = self.root / "installed"
        install.install(source, destination, units, check_only=True)
        self.assertFalse(destination.exists())
        self.assertEqual(list(units.iterdir()), [])
        occupied = units / install.UNITS[0]
        occupied.write_bytes(b"existing")
        with self.assertRaises(Refused):
            install.install(source, destination, units, check_only=False)
        self.assertFalse(destination.exists())
        self.assertEqual(occupied.read_bytes(), b"existing")
        occupied.unlink()
        (source / "controller.py").chmod(0o666)
        with self.assertRaises(Refused):
            install.install(source, destination, units, check_only=False)
        self.assertFalse(destination.exists())
        (source / "controller.py").chmod(0o644)
        install.install(source, destination, units, check_only=False)
        for name in install.MODULES:
            self.assertEqual((destination / name).read_bytes(), (source / name).read_bytes())
            self.assertEqual((destination / name).stat().st_uid, 0)
            self.assertEqual(stat.S_IMODE((destination / name).stat().st_mode), 0o644)
        for name in install.UNITS:
            self.assertEqual((units / name).read_bytes(), (source / "systemd" / name).read_bytes())
            self.assertEqual(stat.S_IMODE((units / name).stat().st_mode), 0o644)
        probe = destination / "f02-quota-probe"
        self.assertEqual(stat.S_IMODE(probe.stat().st_mode), 0o755)
        self.assertEqual(probe.stat().st_uid, 0)
        self.assertEqual((destination / "installed-v1").read_bytes(), install.MARKER)
        self.assertEqual(stat.S_IMODE((destination / "installed-v1").stat().st_mode), 0o400)
        before = probe.stat().st_ino
        with self.assertRaises(Refused):
            install.install(source, destination, units, check_only=False)
        self.assertEqual(probe.stat().st_ino, before)

    def test_provisioned_jails_with_real_sftp_grants_and_session_lock(self):
        # Fresh layout, separate actual Unix accounts; never a host listener.
        root = self.make_dir("provisioned-fixture", 0, 0, 0o755)
        publisher = 2102
        principals = [(2101, 123, "f02-provision-a"), (2103, 124, "f02-provision-b")]
        for uid, name, shell in [(publisher, "f02-provision-pub", "/usr/sbin/nologin")] + [
            (uid, name, "/bin/sh") for uid, _, name in principals
        ]:
            subprocess.run(["/usr/sbin/groupadd", "-g", str(uid), name],
                           check=True, capture_output=True, timeout=5)
            subprocess.run(["/usr/sbin/useradd", "-M", "-u", str(uid), "-g", str(uid),
                            "-d", "/incoming", "-s", shell, "-p", "*", name],
                           check=True, capture_output=True, timeout=5)
        mapping = {"version": 1, "publisher_uid": publisher, "publisher_gid": publisher,
                   "devices": [{"device": device, "uploader_uid": uid, "reader_gid": 33}
                               for uid, device, _ in principals]}
        self.write(root / "device-bindings.json", json.dumps(mapping).encode(), 0, 0, 0o600)
        self.write(root / "publisher.pem", self.key.read_bytes(), publisher, publisher, 0o600)
        keys = root / "sender-keys"
        keys.mkdir(mode=0o700)
        host = root / "host_ed25519"
        subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(host)],
                       check=True, capture_output=True, timeout=5)
        host.chmod(0o600)
        for _, device, _ in principals:
            private = self.root / ("client-" + str(device))
            subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(private)],
                           check=True, capture_output=True, timeout=5)
            public = private.with_suffix(".pub").read_bytes()
            self.write(keys / (str(device) + ".pub"), b" ".join(public.split()[:2]) + b"\n", 0, 0, 0o600)
        runtime = Path("/run/sshd")
        runtime.mkdir(mode=0o755, exist_ok=True)
        runtime.chmod(0o755)

        # Unsafe wildcard listener and duplicated sender key refuse before writing.
        with self.assertRaises(Refused):
            provision.provision(str(root), "0.0.0.0", 2233)
        second = keys / "124.pub"
        original = second.read_bytes()
        second.write_bytes((keys / "123.pub").read_bytes())
        with self.assertRaises(Refused):
            provision.provision(str(root), "127.0.0.1", 2233)
        second.write_bytes(original)
        self.assertFalse(any((root / name).exists() for name in provision.NEW_PATHS))
        provision.provision(str(root), "127.0.0.1", 2233, check_only=True)
        self.assertFalse(any((root / name).exists() for name in provision.NEW_PATHS))
        # Commissioning uses the same real layout creation. Only a separate
        # mount and successful kernel quota query are simulated in this fixture.
        commissioning_storage = {"version": 1, "minimum_free_bytes": 64 * 1024 * 1024,
                                 "minimum_free_inodes": 128}
        commissioning_quota = {"version": 1,
                               "publisher": {"hard_bytes": 64 * 1024 * 1024, "hard_inodes": 1024},
                               "devices": [{"device": device, "hard_bytes": 32 * 1024 * 1024,
                                            "hard_inodes": 512} for _, device, _ in principals]}
        self.write(root / "storage.json", json.dumps(commissioning_storage).encode(), 0, 0, 0o600)
        self.write(root / "quota.json", json.dumps(commissioning_quota).encode(), 0, 0, 0o600)
        with self.assertRaises(Refused):
            commission.commission(root, "127.0.0.1", 2233, check_only=False)
        self.assertFalse(any((root / name).exists() for name in provision.NEW_PATHS))
        quota_by_uid = {uid: {"hard_bytes": 32 * 1024 * 1024, "hard_inodes": 512,
                              "used_bytes": 0, "used_inodes": 0} for uid, _, _ in principals}
        quota_by_uid[publisher] = dict(commissioning_quota["publisher"], used_bytes=0, used_inodes=0)
        with patch.object(controller, "dedicated_storage", return_value=True), \
                patch.object(controller, "quota_snapshot", side_effect=lambda fd, uid, gid: quota_by_uid[uid]):
            quota_by_uid[2103]["hard_inodes"] = 0
            with self.assertRaises(Refused):
                commission.commission(root, "127.0.0.1", 2233, check_only=False)
            self.assertFalse(any((root / name).exists() for name in provision.NEW_PATHS))
            quota_by_uid[2103]["hard_inodes"] = 512
            oversized = dict(commissioning_quota, publisher={"hard_bytes": 2**62, "hard_inodes": 1024})
            (root / "quota.json").write_text(json.dumps(oversized))
            with self.assertRaises(Refused):
                commission.commission(root, "127.0.0.1", 2233, check_only=False)
            (root / "quota.json").write_text(json.dumps(commissioning_quota))
            (root / "automation.json").write_bytes(b"{}")
            with self.assertRaises(Refused):
                commission.commission(root, "127.0.0.1", 2233, check_only=False)
            (root / "automation.json").unlink()
            commission.commission(root, "127.0.0.1", 2233, check_only=True)
            self.assertFalse(any((root / name).exists() for name in provision.NEW_PATHS))
            commission.commission(root, "127.0.0.1", 2233, check_only=False)
            with self.assertRaises(Refused):
                commission.commission(root, "127.0.0.1", 2233, check_only=False)
        self.assertEqual((root / "commissioned-v1").read_bytes(), commission.MARKER)
        self.assertEqual(stat.S_IMODE((root / "commissioned-v1").stat().st_mode), 0o400)
        self.assertTrue(all(not (root / name).exists() for name in commission.FORBIDDEN
                            if name != "commissioned-v1"))
        # Remove policies only in this throwaway fixture to retain the existing
        # missing-policy refusal tests below.
        (root / "storage.json").unlink()
        (root / "quota.json").unlink()
        self.assertTrue((root / "provisioned-v1").is_file())
        a_jail = root / "quarantine/123"
        b_jail = root / "quarantine/124"
        a_lock = a_jail / "session.lock"
        b_lock = b_jail / "session.lock"
        self.assertNotEqual(a_lock.stat().st_ino, b_lock.stat().st_ino)
        self.assertEqual(a_lock.stat().st_uid, 0)
        self.assertEqual(stat.S_IMODE(a_lock.stat().st_mode), 0o444)
        self.assertEqual((a_jail / "session-lock.sh").read_bytes(), provision.WRAPPER)
        with self.assertRaises(Refused):
            provision.provision(str(root), "127.0.0.1", 2233)

        now = int(time.time())
        scope = {"version": 1, "run": 30, "rule": 456, "device": 123,
                 "start": now - 1, "deadline": now + 180,
                 "filename": "provisioned-30.cfg", "max_bytes": 4096}

        admissions = []
        active_selection = {"run": 30, "rule": 456, "device": 123, "admitted": False}
        policy = {"version": 1, "devices": [{"device": 123, "rule": 456, "filename": "provisioned-{run}.cfg"}]}
        self.write(root / "automation.json", json.dumps(policy).encode(), 0, 0, 0o600)

        def reader(operation, data):
            if operation == "next-managed-delivery":
                self.assertEqual(json.loads(data), [1, 123, 456])
                return json.dumps(active_selection).encode() + b"\n"
            if operation == "authorize-grant":
                self.assertEqual(json.loads(data), [1, 30, 123, "provisioned-30.cfg"])
                return json.dumps(scope).encode() + b"\n"
            self.assertEqual(operation, "admit-publication")
            fields = json.loads(base64.b64decode(data.split(b".")[0], validate=True))
            self.assertEqual(fields[1:4], [30, 456, 123])
            self.assertEqual(fields[8], hashlib.sha256(DATA).hexdigest())
            self.assertEqual(fields[11], (root / "published/123/provisioned-30.cfg").stat().st_ino)
            admissions.append(data)
            return b"F02 publication admission recorded (not backup SUCCESS).\n"

        # No unattended action without a distinct root-owned approval marker.
        with self.assertRaises((Refused, FileNotFoundError)):
            controller.timer_tick(str(root), reader, 123)
        enabled = self.make_dir("provisioned-fixture/timer-enabled", 0, 0, 0o700)
        marker = enabled / "123"
        self.write(marker, b"enabled-v1\n", 0, 0, 0o644)
        with self.assertRaises(Refused):
            controller.timer_tick(str(root), reader, 123)
        self.assertFalse(list((root / "grants").iterdir()))
        marker.chmod(0o400)
        # Even with an approved timer, absent storage policy or a normal
        # same-filesystem directory must refuse before issuing any grant.
        with self.assertRaises(FileNotFoundError):
            controller.timer_tick(str(root), reader, 123)
        storage_policy = {"version": 1, "minimum_free_bytes": 64 * 1024 * 1024,
                          "minimum_free_inodes": 128}
        storage_config = root / "storage.json"
        self.write(storage_config, json.dumps(storage_policy).encode(), 0, 0, 0o600)
        with self.assertRaises(Refused):
            controller.timer_tick(str(root), reader, 123)
        self.assertFalse(list((root / "grants").iterdir()))

        # The disposable container cannot mount a separate filesystem.
        # Substitute ONLY the distinct-volume predicate, not statvfs or
        # policy, path and capacity checks.
        mount_check = patch.object(controller, "dedicated_storage", return_value=True)
        mount_check.start()
        self.addCleanup(mount_check.stop)
        # Real positive quota enforcement requires an approved XFS volume.
        # The hosted fixture has no privileged block-device/mount access.
        quota_config = root / "quota.json"
        with self.assertRaises(FileNotFoundError):
            controller.timer_tick(str(root), reader, 123)
        quota_policy = {"version": 1, "publisher": {"hard_bytes": 64 * 1024 * 1024, "hard_inodes": 1024},
                        "devices": [{"device": device, "hard_bytes": 32 * 1024 * 1024, "hard_inodes": 512}
                                    for _, device, _ in principals]}
        self.write(quota_config, json.dumps(quota_policy).encode(), 0, 0, 0o600)
        quota_state = {
            2101: {"hard_bytes": 32 * 1024 * 1024, "used_bytes": 0, "hard_inodes": 512, "used_inodes": 1},
            publisher: {"hard_bytes": 64 * 1024 * 1024, "used_bytes": 0, "hard_inodes": 1024, "used_inodes": 1},
        }
        def query_quota(fd, uid, gid):
            self.assertEqual(os.fstat(fd).st_dev, root.stat().st_dev)
            self.assertEqual(uid, gid)
            return dict(quota_state[uid])

        kernel_check = patch.object(controller, "quota_snapshot", side_effect=query_quota)
        kernel_check.start()
        self.addCleanup(kernel_check.stop)
        quota_state[2101]["hard_inodes"] = 0
        with self.assertRaises(Refused):
            controller.timer_tick(str(root), reader, 123)
        quota_state[2101]["hard_inodes"] = 512
        quota_state[2101]["hard_bytes"] *= 2
        with self.assertRaises(Refused):
            controller.timer_tick(str(root), reader, 123)
        quota_state[2101]["hard_bytes"] //= 2
        quota_state[2101]["used_bytes"] = quota_state[2101]["hard_bytes"]
        with self.assertRaises(Refused):
            controller.timer_tick(str(root), reader, 123)
        quota_state[2101]["used_bytes"] = 0
        self.assertFalse(list((root / "grants").iterdir()))
        storage_config.write_text(json.dumps(dict(storage_policy, minimum_free_bytes=9223372036854775807)))
        with self.assertRaises(Refused):
            controller.timer_tick(str(root), reader, 123)
        storage_config.write_text(json.dumps(dict(storage_policy, minimum_free_inodes=9223372036854775807)))
        with self.assertRaises(Refused):
            controller.timer_tick(str(root), reader, 123)
        storage_config.write_text(json.dumps(storage_policy))
        # Reserve by itself is insufficient if the proposed grant would
        # need more space for its upload and private publication copy.
        stats = os.statvfs(root)
        limited = type("Capacity", (), {
            "f_frsize": 1, "f_bavail": storage_policy["minimum_free_bytes"] + 4096,
            "f_favail": 1000, "f_files": 1000, "f_flag": stats.f_flag,
        })()
        with patch.object(controller.os, "fstatvfs", return_value=limited):
            with self.assertRaises(Refused):
                controller.timer_tick(str(root), reader, 123)
        self.assertFalse(list((root / "grants").iterdir()))

        # A normal initial tick creates the grant, then refuses publication
        # until the sender actually uploads a matching completion manifest.
        with self.assertRaises(Refused):
            controller.tick(str(root), reader, 124)  # not enrolled
        with self.assertRaises(Refused):
            controller.timer_tick(str(root), reader, 123)
        grant_inode = (root / "grants/30.json").stat().st_ino
        with self.assertRaises(Refused):
            controller.tick(str(root), reader, 123)
        self.assertEqual((root / "grants/30.json").stat().st_ino, grant_inode)
        self.assertEqual(admissions, [])
        self.assertFalse((root / "published/123/provisioned-30.cfg").exists())
        fd = os.open(a_jail, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                controller.tick(str(root), reader, 123)
        finally:
            os.close(fd)
        delivered = a_jail / "grants/30.json"
        original_grant = delivered.read_bytes()
        known = self.root / "provision-known-hosts"
        known.write_bytes(b"[127.0.0.1]:2233 " + b" ".join(host.with_suffix(".pub").read_bytes().split()[:2]) + b"\n")

        def client(device, name):
            return ["/usr/bin/sftp", "-q", "-b", "-", "-P", "2233",
                    "-i", str(self.root / ("client-" + str(device))),
                    "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                    "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=" + str(known),
                    "-o", "GlobalKnownHostsFile=/dev/null", "-o", "ConnectTimeout=3",
                    name + "@127.0.0.1"]

        def sftp(device, name, data):
            return subprocess.run(client(device, name), input=data, capture_output=True, timeout=10)

        listener = subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", str(root / "sshd.conf")],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        active = None
        try:
            for _ in range(10):
                if sftp(123, principals[0][2], b"pwd\n").returncode == 0:
                    break
                self.assertIsNone(listener.poll())
                time.sleep(0.2)
            else:
                self.fail("Provisioned listener did not become ready")
            received = self.root / "received-grant"
            self.assertEqual(sftp(123, principals[0][2],
                                  f"get /grants/30.json {received}\n".encode()).returncode, 0)
            self.assertEqual(received.read_bytes(), original_grant)
            self.assertNotEqual(sftp(124, principals[1][2], b"get /grants/30.json /dev/null\n").returncode, 0)
            self.assertNotEqual(sftp(123, principals[0][2],
                                     f"put {received} /grants/30.json\n".encode()).returncode, 0)
            self.assertEqual(delivered.read_bytes(), original_grant)

            active = subprocess.Popen(client(123, principals[0][2]), stdin=subprocess.PIPE,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            active.stdin.write(b"pwd\n")
            active.stdin.flush()
            with a_lock.open("rb") as lock:
                for _ in range(50):
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(lock, fcntl.LOCK_UN)
                    except BlockingIOError:
                        break
                    self.assertIsNone(active.poll())
                    time.sleep(0.1)
                else:
                    self.fail("Actual SFTP session did not acquire its protected lock")
                # The second sender remains independently accessible.
                self.assertEqual(sftp(124, principals[1][2], b"pwd\n").returncode, 0)
                active.communicate(input=b"bye\n", timeout=10)
                self.assertEqual(active.returncode, 0)
                for _ in range(30):
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        time.sleep(0.1)
                else:
                    self.fail("SFTP session lock did not release")

            response = json.loads(received.read_bytes())
            source = self.root / "provision-source"
            manifest = self.root / "provision-manifest"
            source.write_bytes(DATA)
            manifest.write_bytes(json.dumps({"version": 1, "device": 123,
                "nonce": response["nonce"], "filename": response["filename"],
                "size": len(DATA), "sha256": hashlib.sha256(DATA).hexdigest()}).encode())
            batch = (f"put {source} /incoming/backup.part\n"
                     "chmod 640 /incoming/backup.part\n"
                     "rename /incoming/backup.part /incoming/provisioned-30.cfg\n"
                     f"put {manifest} /incoming/backup.ready.json\n"
                     "chmod 640 /incoming/backup.ready.json\n").encode()
            self.assertEqual(sftp(123, principals[0][2], batch).returncode, 0)
            # Space may have fallen since grant issuance. The original
            # grant, upload and identity survive refusal; no auto-deletion.
            storage_config.write_text(json.dumps(dict(storage_policy, minimum_free_inodes=9223372036854775807)))
            with self.assertRaises(Refused):
                controller.timer_tick(str(root), reader, 123)
            self.assertEqual((root / "grants/30.json").stat().st_ino, grant_inode)
            self.assertEqual((a_jail / "incoming/provisioned-30.cfg").read_bytes(), DATA)
            self.assertEqual(admissions, [])
            self.assertFalse((root / "published/123/provisioned-30.cfg").exists())
            storage_config.write_text(json.dumps(storage_policy))
            # Existing grant passes base reserve but not the private-copy
            # budget; refuse before invoking the publisher or admitting.
            limited.f_bavail = storage_policy["minimum_free_bytes"] + 4095
            with patch.object(controller.os, "fstatvfs", return_value=limited):
                with self.assertRaises(Refused):
                    controller.timer_tick(str(root), reader, 123)
            self.assertEqual((root / "grants/30.json").stat().st_ino, grant_inode)
            self.assertEqual(admissions, [])
            self.assertFalse((root / "published/123/provisioned-30.cfg").exists())
            quota_state[publisher]["used_inodes"] = quota_state[publisher]["hard_inodes"]
            with self.assertRaises(Refused):
                controller.timer_tick(str(root), reader, 123)
            self.assertEqual((root / "grants/30.json").stat().st_ino, grant_inode)
            self.assertEqual(admissions, [])
            self.assertFalse((root / "published/123/provisioned-30.cfg").exists())
            quota_state[publisher]["used_inodes"] = 1
            # A complete upload may use the sender's entire quota. Its
            # publication consumes publisher quota, not more sender quota.
            quota_state[2101]["used_bytes"] = quota_state[2101]["hard_bytes"]
            self.assertEqual(controller.timer_tick(str(root), reader, 123), "admitted (not backup SUCCESS)")
            self.assertEqual(len(admissions), 1)
            active_selection['admitted'] = True
            self.assertEqual(controller.tick(str(root), reader, 123), "awaiting receipt")
            self.assertEqual(len(admissions), 1)
            active_selection.clear()
            active_selection['run'] = None
            self.assertEqual(controller.timer_tick(str(root), reader, 123), "idle")
            marker.unlink()
            with self.assertRaises(FileNotFoundError):
                controller.timer_tick(str(root), reader, 123)
            final = root / "published/123/provisioned-30.cfg"
            self.assertEqual(final.read_bytes(), DATA)
            self.assertEqual(final.stat().st_uid, publisher)
            self.assertEqual(stat.S_IMODE(final.stat().st_mode), 0o440)
        finally:
            if active is not None and active.poll() is None:
                active.kill()
                active.communicate(timeout=5)
            listener.terminate()
            listener.wait(timeout=5)

    def test_native_quota_probe_refuses_unapproved_filesystem_and_root(self):
        binary = self.root / "f02-quota-probe"
        subprocess.run(["/usr/bin/cc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                        str(SCRIPT.with_name("quota_probe.c")), "-o", str(binary)],
                       check=True, capture_output=True, timeout=15)
        # Earlier issuer tests intentionally tighten the process umask.
        binary.chmod(0o755)
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for uid in (0, UPLOADER):
                result = subprocess.run([str(binary), str(fd)], user=uid, group=uid,
                                        extra_groups=[], pass_fds=(fd,), capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, b"")
            self.assertEqual(subprocess.run([str(binary), "-1"], capture_output=True,
                                            timeout=5).returncode, 1)
        finally:
            os.close(fd)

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
    if (os.geteuid() != 0 or os.environ.get("F02_PUBLISHER_DISPOSABLE") != "1"
            or not Path("/.dockerenv").is_file()):
        sys.exit("Disposable root fixture required")
    unittest.main(verbosity=2)
