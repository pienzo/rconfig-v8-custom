# SPDX-License-Identifier: GPL-3.0-or-later
"""Real OpenSSH client against Conch wire parser; no network or root needed."""
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

from portable.inbox import Limits
from portable.session import _session
from portable.sender_binding import parse_policy
from portable.sftp_wire import MAX_FRAME, serve
from publisher.publish import Refused

LIMITS = Limits(256, 4, 128, 64 * 1024 * 1024, 128)


class WireTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.jail = self.root / "jail"
        self.jail.mkdir()
        for name in ("incoming", "grants"):
            p = self.jail / name
            p.mkdir()
            p.chmod(0o750)
        lock = self.jail / "session.lock"
        lock.touch()
        lock.chmod(0o444)
        grant = self.jail / "grants/1.json"
        grant.write_bytes(b'{"synthetic":true}')
        grant.chmod(0o440)
        self.fd = os.open(self.jail, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.fd)

    def sftp(self, batch, success=True):
        command = shlex.join([sys.executable, "-B", str(Path(__file__).resolve()),
                              "--direct-fixture", str(self.jail)])
        result = subprocess.run([shutil.which("sftp"), "-q", "-b", "-", "-D", command],
                                input=batch, text=True, capture_output=True,
                                cwd=self.root, timeout=15)
        self.assertEqual(result.returncode == 0, success,
                         result.stdout + result.stderr)
        return result

    @unittest.skipUnless(shutil.which("sftp"), "OpenSSH client required")
    def test_real_client_delivery_and_read(self):
        (self.root / "fixture.cfg").write_bytes(b"synthetic backup")
        (self.root / "ready.json").write_bytes(b"{}")
        r = self.sftp("pwd\nls /\nls /grants\nget /grants/1.json grant.json\n"
                      "put fixture.cfg /incoming/backup.cfg\n"
                      "chmod 640 /incoming/backup.cfg\n"
                      "put ready.json /incoming/backup.ready.json\n"
                      "get /incoming/backup.cfg downloaded.cfg\nbye\n")
        self.assertIn("/incoming", r.stdout)
        self.assertEqual((self.root / "grant.json").read_bytes(), b'{"synthetic":true}')
        self.assertEqual((self.root / "downloaded.cfg").read_bytes(), b"synthetic backup")
        self.assertEqual((self.jail / "incoming/backup.cfg").stat().st_mode & 0o777, 0o640)
        self.assertEqual((self.jail / "incoming/backup.ready.json").read_bytes(), b"{}")
        self.sftp("rename /incoming/backup.ready.json /incoming/old.json\n"
                  "rm /incoming/old.json\nbye\n")
        self.assertFalse((self.jail / "incoming/old.json").exists())

    @unittest.skipUnless(shutil.which("sftp"), "OpenSSH client required")
    def test_refused_real_client_operations(self):
        (self.root / "fixture.cfg").write_bytes(b"x" * 129)
        for command in ("get /grants/2.json foreign.json",
                        "put fixture.cfg /incoming/too-big.cfg",
                        "put fixture.cfg /grants/1.json",
                        "mkdir /incoming/new", "get /etc/passwd stolen",
                        "get /incoming/../grants/1.json stolen",
                        "ln -s /grants/1.json /incoming/link",
                        "chmod 777 /grants/1.json", "rm /grants/1.json"):
            with self.subTest(command=command):
                self.sftp(command + "\nbye\n", success=False)
        self.assertEqual((self.jail / "grants/1.json").read_bytes(), b'{"synthetic":true}')
        self.assertLessEqual((self.jail / "incoming/too-big.cfg").stat().st_size, 128)
        self.assertFalse((self.jail / "incoming/link").exists())

    def test_framing_fails_closed(self):
        init = struct.pack("!IBI", 5, 1, 3)
        for message in (struct.pack("!I", MAX_FRAME + 1), b"\0\0",
                        struct.pack("!I", 5) + b"\x01", init + init,
                        struct.pack("!IBI", 5, 3, 0)):
            with self.subTest(message=message):
                with _session(self.fd, LIMITS) as session:
                    with self.assertRaises(Refused):
                        serve(session, io.BytesIO(message), io.BytesIO())
        with _session(self.fd, LIMITS) as session:
            writer = io.BytesIO()
            serve(session, io.BytesIO(init), writer)
            self.assertEqual(writer.getvalue(), struct.pack("!IBI", 5, 2, 3))

    def test_sealed_policy_schema(self):
        values = {"version": 1, "device": 1, "uid": 12001, "gid": 12001,
                  "limits": dict(vars(LIMITS))}
        self.assertEqual(parse_policy(json.dumps(values).encode(), 12001, 12001),
                         (1, LIMITS))
        for key, bad in (("uid", 12002), ("gid", True), ("device", "../2"),
                         ("version", 2), ("limits", {})):
            with self.subTest(key=key), self.assertRaises(Refused):
                parse_policy(json.dumps(dict(values, **{key: bad})).encode(), 12001, 12001)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--direct-fixture":
        # Test-only entrypoint: never copied into the runtime image. Production
        # exclusively uses sender_binding.bound_session.
        from twisted.logger import globalLogBeginner
        globalLogBeginner.beginLoggingTo([lambda event: None], redirectStandardIO=False)
        fd = os.open(sys.argv[2], os.O_RDONLY | os.O_DIRECTORY)
        try:
            with _session(fd, LIMITS) as session:
                serve(session, sys.stdin.buffer, sys.stdout.buffer)
        finally:
            os.close(fd)
    else:
        unittest.main()
