# SPDX-License-Identifier: GPL-3.0-or-later
"""Disposable CI fixture. Real SSH + publisher, synthetic Artisan boundary.

Run only after test_authenticated.sh's two authenticated sender fixtures.
No Laravel database, actual admission or backup SUCCESS is asserted here.
"""
import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from portable.budget import Budget, publisher_lock
from portable.coordinator import tick
from portable.sender_binding import BINDINGS, root_directory
from publisher.publish import Refused, root_fd

ROOT = Path("/var/lib/rconfig-f02")
WORK = Path.cwd()


def insist(value):
    if not value:
        raise AssertionError("portable coordinator assertion failed")


def write(path, value, mode=0o600, uid=0, gid=0):
    path.write_text(json.dumps(value, separators=(",", ":")) if isinstance(value, dict) else value)
    os.chown(path, uid, gid)
    path.chmod(mode)


def directory(path, mode, uid=0, gid=0):
    path.mkdir()
    os.chown(path, uid, gid)
    path.chmod(mode)


def client(device, statements):
    subprocess.run(["sftp", "-q", "-P", "2222", "-o", "StrictHostKeyChecking=yes",
                    "-o", "UserKnownHostsFile=" + str(WORK / "known_hosts"),
                    "-o", "GlobalKnownHostsFile=/dev/null", "-o", "IdentitiesOnly=yes",
                    "-o", "BatchMode=yes", "-o", "ConnectTimeout=3",
                    "-i", str(WORK / ("key-" + str(device))), "-b", "-",
                    f"f02-{device}@127.0.0.1"],
                   input=statements.encode(), timeout=20, check=True)


def refuses(fn):
    try:
        fn()
    except (Refused, BlockingIOError):
        return
    raise AssertionError("expected refusal")


def init():
    insist(Path("/.dockerenv").is_file() and os.geteuid() == 0
           and (WORK / "known_hosts").is_file() and not (ROOT / "grants").exists())
    subprocess.run(["groupadd", "-g", "12010", "f02-publisher"], check=True)
    subprocess.run(["useradd", "-M", "-d", "/nonexistent", "-s", "/usr/sbin/nologin",
                    "-u", "12010", "-g", "12010", "f02-publisher"], check=True)
    directory(ROOT / "grants", 0o750, 0, 12010)
    directory(ROOT / "claims", 0o700, 12010, 12010)
    directory(ROOT / "published", 0o750, 0, 33)
    directory(ROOT / "portable-enabled", 0o700)
    write(ROOT / "portable-enabled/1", "enabled-v1\n", 0o400)
    write(ROOT / "portable-ready-v1", "portable-layout-validated\n", 0o400)
    write(ROOT / "portable-publisher.lock", "", 0o444)
    subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519",
                    "-out", str(ROOT / "publisher.pem")], check=True)
    os.chown(ROOT / "publisher.pem", 12010, 12010)
    (ROOT / "publisher.pem").chmod(0o600)
    subprocess.run(["openssl", "pkey", "-in", str(ROOT / "publisher.pem"),
                    "-pubout", "-out", "publisher-test.pub"], check=True)
    for device in (1, 2):
        client(device, "rm /incoming/backup.cfg\nrm /incoming/backup.ready.json\nbye\n")
        # Previous synthetic transport fixture grants, not customer data.
        (ROOT / f"quarantine/{device}/grants/{device}.json").unlink()
        directory(ROOT / f"published/{device}", 0o750, 12010, 33)
        directory(ROOT / f"published/.private-{device}", 0o700, 12010, 12010)
        uid = 12000 + device
        write(Path(BINDINGS) / f"{uid}.json",
              {"version": 1, "device": device, "uid": uid, "gid": uid,
               "limits": {"max_bytes": 2048, "max_files": 8, "max_file_bytes": 512,
                          "reserve_bytes": 67108864, "reserve_inodes": 128}},
              0o440, 0, uid)
    write(ROOT / "device-bindings.json",
          {"version": 1, "publisher_uid": 12010, "publisher_gid": 12010,
           "devices": [{"device": d, "uploader_uid": 12000 + d, "reader_gid": 33}
                       for d in (1, 2)]})
    write(ROOT / "automation.json", {"version": 1, "devices": [
        {"device": d, "rule": d, "filename": "backup-{run}.cfg"} for d in (1, 2)]})
    write(ROOT / "portable-budget.json",
          {"version": 1, "total": {"bytes": 131072, "files": 1000},
           "publication": {"bytes": 512, "files": 1},
           "metadata": {"bytes": 65536, "files": 100},
           "reserve_bytes": 67108864, "reserve_inodes": 128})


class Reader:
    def __init__(self):
        now = int(time.time())
        self.run = 10
        self.start, self.deadline = now - 10, now + 240
        self.admitted = False
        self.fail_once = True
        self.identity = None

    def __call__(self, operation, raw):
        if operation != "admit-publication":
            request = json.loads(raw)
            if operation == "next-managed-delivery":
                insist(request == [1, 1, 1])
                return json.dumps({"run": self.run, "rule": 1, "device": 1,
                                   "admitted": self.admitted}).encode() + b"\n"
            insist(operation == "authorize-grant" and
                   request == [1, self.run, 1, f"backup-{self.run}.cfg"])
            return json.dumps({"version": 1, "run": self.run, "rule": 1, "device": 1,
                               "filename": f"backup-{self.run}.cfg", "max_bytes": 512,
                               "start": self.start, "deadline": self.deadline}).encode() + b"\n"
        payload64, signature64 = raw.strip().split(b".")
        payload, signature = base64.b64decode(payload64, validate=True), base64.b64decode(signature64, validate=True)
        Path("proof.bin").write_bytes(b"rconfig-f02-publication-v1\0" + payload)
        Path("signature.bin").write_bytes(signature)
        subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", "publisher-test.pub",
                        "-rawin", "-in", "proof.bin", "-sigfile", "signature.bin"],
                       check=True, stdout=subprocess.DEVNULL)
        obj = json.loads(payload)
        final = ROOT / f"published/1/backup-{self.run}.cfg"
        st = final.stat()
        insist(obj[:6] == [1, self.run, 1, 1, self.start, self.deadline] and
               obj[7:12] == [final.name, hashlib.sha256(final.read_bytes()).hexdigest(),
                              st.st_size, st.st_dev, st.st_ino])
        if self.identity is not None:
            insist(self.identity == (st.st_dev, st.st_ino))
        self.identity = (st.st_dev, st.st_ino)
        if self.fail_once:
            self.fail_once = False
            raise Refused()
        self.admitted = True
        return b"F02 publication admission recorded (not backup SUCCESS).\n"


def main():
    init()
    reader = Reader()

    def attempt(device=1):
        return tick(str(ROOT), BINDINGS, reader, device)

    refuses(lambda: attempt(2))  # No explicit device approval.
    with contextlib.ExitStack() as stack:
        root = root_fd(stack, str(ROOT))
        with publisher_lock(root) as lock:
            refuses(attempt)
            # A second process holding the inherited open-file description
            # continues to serialize publication after the parent's close.
            child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.buffer.read(1)"],
                                     pass_fds=(lock,), stdin=subprocess.PIPE)
        try:
            refuses(attempt)
        finally:
            child.stdin.close()
            child.wait(timeout=5)
    insist(attempt() == "awaiting delivery")
    client(1, "get /grants/10.json real-grant.json\nbye\n")
    grant = json.loads(Path("real-grant.json").read_bytes())
    insist(grant["run"] == 10 and grant["device"] == 1 and "rule" not in grant)
    first_grant = (ROOT / "grants/10.json").read_bytes()
    (ROOT / "portable-enabled/1").unlink()
    refuses(attempt)
    insist((ROOT / "grants/10.json").read_bytes() == first_grant)
    write(ROOT / "portable-enabled/1", "enabled-v1\n", 0o400)
    Path("payload.cfg").write_bytes(b"x" * 128)
    manifest = {"version": 1, "device": 1, "nonce": grant["nonce"],
                "filename": grant["filename"], "size": 128, "sha256": "0" * 64}
    client(1, "put payload.cfg /incoming/backup-10.cfg\nbye\n")
    insist(attempt() == "awaiting delivery")
    write(Path("completion.json"), manifest)
    client(1, "put completion.json /incoming/backup.ready.json\nbye\n")
    refuses(attempt)
    insist(not list((ROOT / "claims").iterdir()) and
           not (ROOT / "published/1/backup-10.cfg").exists())
    manifest["sha256"] = hashlib.sha256(Path("payload.cfg").read_bytes()).hexdigest()
    write(Path("completion.json"), manifest)
    client(1, "put completion.json /incoming/backup.ready.json\nbye\n")
    refuses(attempt)  # Simulated lost acknowledgement after actual publication.
    insist(reader.identity is not None and not reader.admitted)
    insist(attempt() == "admitted (not backup SUCCESS)")
    insist(reader.admitted and attempt() == "awaiting receipt")
    final = ROOT / "published/1/backup-10.cfg"
    insist(final.read_bytes() == Path("payload.cfg").read_bytes()
           and (ROOT / "grants/10.json").read_bytes() == first_grant
           and len(list((ROOT / "claims").iterdir())) == 1)
    reader.run, reader.admitted = 11, False
    refuses(attempt)  # Publication file cap: no new grant or copy.
    insist(not (ROOT / "grants/11.json").exists() and final.is_file())
    # Invalid aggregate caps cannot be accepted, even when actual use is low.
    policy = json.loads((ROOT / "portable-budget.json").read_bytes())
    policy["total"]["bytes"] = 65536
    write(ROOT / "portable-budget.json", policy)
    refuses(attempt)
    print("F02_PORTABLE_SIGNED_PUBLICATION_AND_BUDGET=PASS")


if __name__ == "__main__":
    main()
