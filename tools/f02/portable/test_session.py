# SPDX-License-Identifier: GPL-3.0-or-later
import errno
import fcntl
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from publisher.publish import Refused
from portable.inbox import Limits, MAX_CHUNK
from portable.session import MAX_HANDLES, _session, sender_session


class SessionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.jail = self.make_jail("1")
        self.other = self.make_jail("2")
        self.incoming = self.root / "1/incoming"
        self.grants = self.root / "1/grants"
        self.limits = Limits(256, 20, 128, 64 * 1024 * 1024, 128)

    def make_jail(self, name):
        jail = self.root / name
        jail.mkdir(mode=0o755)
        for directory in ("grants", "incoming"):
            (jail / directory).mkdir()
            (jail / directory).chmod(0o750)
        (jail / "session.lock").touch()
        (jail / "session.lock").chmod(0o444)
        grant = jail / "grants" / (name + ".json")
        grant.write_bytes(b'{"synthetic":true}')
        grant.chmod(0o440)
        fd = os.open(jail, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        return fd

    def session(self):
        return _session(self.jail, self.limits)

    def put(self, session, name, data):
        handle = session.open(name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
        session.write(handle, 0, data)
        session.close(handle)
        session.chmod(name, 0o640)

    def test_sender_workflow(self):
        with self.session() as s:
            self.assertEqual(s.realpath("."), "/incoming")
            self.assertEqual([x.name for x in s.list("/")], ["incoming", "grants"])
            self.assertEqual([x.name for x in s.list("/grants")], ["1.json"])
            h = s.open("/grants/1.json", os.O_RDONLY)
            self.assertEqual(s.read(h, 0, 100), b'{"synthetic":true}')
            self.assertEqual(s.read(h, 100, 100), b"")
            s.close(h)
            self.put(s, "backup-1.cfg", b"fixture")
            self.put(s, "/incoming/backup.ready.json", b"{}")
            self.assertEqual([x.name for x in s.list(".")],
                             ["backup-1.cfg", "backup.ready.json"])
            h = s.open("backup-1.cfg", os.O_RDONLY)
            self.assertEqual(s.fstat(h).size, 7)
            self.assertEqual(s.read(h, 1, 3), b"ixt")
            s.close(h)
            s.rename("backup.ready.json", "old.json")
            s.remove("old.json")
        self.assertEqual((self.incoming / "backup-1.cfg").read_bytes(), b"fixture")

    def test_namespace_and_cross_device(self):
        with self.session() as s:
            for path in ("", "..", "/incoming/../grants/1.json",
                         "/quarantine/2/incoming/other", "/published",
                         "/incoming/a/b", "/incoming//x", "/grants/02.json",
                         "/grants/9223372036854775808.json", "/incoming/a\\b",
                         "/incoming/\x00", "/incoming/\udcff"):
                with self.subTest(path=path), self.assertRaises(Refused):
                    s.open(path, os.O_RDONLY)
            with self.assertRaises(FileNotFoundError):
                s.open("/grants/2.json", os.O_RDONLY)
        with _session(self.other, self.limits) as s:
            self.assertEqual([x.name for x in s.list("/grants")], ["2.json"])
            with self.assertRaises(FileNotFoundError):
                s.open("/grants/1.json", os.O_RDONLY)

    def test_grants_immutable(self):
        with self.session() as s:
            for flags in (os.O_WRONLY, os.O_RDWR, os.O_RDONLY | os.O_TRUNC,
                          os.O_WRONLY | os.O_CREAT):
                with self.assertRaises(Refused):
                    s.open("/grants/1.json", flags)
            for op in (lambda: s.remove("/grants/1.json"),
                       lambda: s.chmod("/grants/1.json", 0o640),
                       lambda: s.rename("/grants/1.json", "copy"),
                       lambda: s.rename("copy", "/grants/1.json")):
                with self.assertRaises(Refused):
                    op()
        self.assertEqual((self.grants / "1.json").read_bytes(), b'{"synthetic":true}')

    def test_revoked_grant_handle_fails(self):
        with self.session() as s:
            h = s.open("/grants/1.json", os.O_RDONLY)
            (self.grants / "1.json").rename(self.grants / "3.json")
            with self.assertRaises(FileNotFoundError):
                s.read(h, 0, 10)
            with self.assertRaises(FileNotFoundError):
                s.close(h)
            with self.assertRaises(FileNotFoundError):
                s.open("/grants/1.json", os.O_RDONLY)

    def test_no_open_handle_mutation_or_stale_token(self):
        with self.session() as s:
            h = s.open("a", os.O_WRONLY | os.O_CREAT)
            s.write(h, 0, b"x")
            for operation in (lambda: s.remove("a"), lambda: s.rename("a", "b"),
                              lambda: s.open("a", os.O_RDWR | os.O_TRUNC),
                              lambda: s.open("a", os.O_RDONLY),
                              lambda: s.read(h, 0, 1)):
                with self.assertRaises(Refused):
                    operation()
            s.close(h)
            with self.assertRaises(Refused):
                s.write(h, 0, b"y")
            with self.assertRaises(Refused):
                s.close(h)

    def test_replacement_does_not_redirect_handle(self):
        with self.session() as s:
            h = s.open("a", os.O_WRONLY | os.O_CREAT)
            s.write(h, 0, b"original")
            (self.incoming / "a").unlink()
            (self.incoming / "a").write_bytes(b"replacement")
            (self.incoming / "a").chmod(0o640)
            with self.assertRaises(Refused):
                s.write(h, 0, b"changed")
            with self.assertRaises(Refused):
                s.close(h)
        self.assertEqual((self.incoming / "a").read_bytes(), b"replacement")

    def test_flags_modes_and_no_replace(self):
        with self.session() as s:
            self.put(s, "a", b"one")
            self.put(s, "b", b"two")
            for flags in (os.O_APPEND | os.O_WRONLY, os.O_RDONLY | os.O_CREAT,
                          os.O_WRONLY | os.O_EXCL, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                          -1, True):
                with self.assertRaises(Refused):
                    s.open("a", flags)
            for mode in (0o777, 0o600, 0o4640):
                with self.assertRaises(Refused):
                    s.chmod("a", mode)
            with self.assertRaises(Refused):
                s.rename("a", "b")
            self.put(s, "a", b"new")
            self.assertEqual(s.stat("a").size, 3)

    def test_handle_and_chunk_limits(self):
        with self.session() as s:
            handles = [s.open(f"f{i}", os.O_WRONLY | os.O_CREAT)
                       for i in range(MAX_HANDLES)]
            with self.assertRaises(Refused):
                s.open("overflow", os.O_WRONLY | os.O_CREAT)
            with self.assertRaises(Refused):
                s.write(handles[0], 0, b"x" * (MAX_CHUNK + 1))
            with self.assertRaises(Refused):
                s.close(handles[0])
            for h in handles[1:]:
                s.close(h)
            self.assertEqual(len(s.list(".")), MAX_HANDLES)
            h = s.open("f1", os.O_RDONLY)
            with self.assertRaises(Refused):
                s.read(h, 0, MAX_CHUNK + 1)
            s.close(h)

    def test_failed_write_and_sync_cannot_close_successfully(self):
        with self.session() as s:
            h = s.open("a", os.O_WRONLY | os.O_CREAT)
            with patch("os.pwrite", side_effect=OSError(errno.ENOSPC, "test")):
                with self.assertRaises(OSError):
                    s.write(h, 0, b"a")
            with self.assertRaises(Refused):
                s.close(h)
            h = s.open("a", os.O_WRONLY)
            s.write(h, 0, b"a")
            with patch("os.fsync", side_effect=OSError(errno.EIO, "test")):
                with self.assertRaises(OSError):
                    s.close(h)
            with self.assertRaises(Refused):
                s.fstat(h)

    def test_concurrent_budget_and_lock_lifetime(self):
        lock = os.open(self.root / "1/session.lock", os.O_RDONLY)
        self.addCleanup(os.close, lock)
        with self.session() as s:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            handles = [s.open(n, os.O_WRONLY | os.O_CREAT) for n in ("a", "b", "c")]
            gate = threading.Barrier(3)
            outcomes = []
            def put(h):
                gate.wait()
                try:
                    s.write(h, 0, b"x" * 128)
                    s.close(h)
                    outcomes.append("ok")
                except Refused:
                    outcomes.append("refused")
            workers = [threading.Thread(target=put, args=(h,)) for h in handles]
            for t in workers:
                t.start()
            for t in workers:
                t.join(5)
                self.assertFalse(t.is_alive())
            self.assertCountEqual(outcomes, ["ok", "ok", "refused"])
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with self.assertRaises(Refused):
            s.stat("a")

    def test_unsafe_grants_and_production_identity(self):
        path = self.grants / "1.json"
        path.chmod(0o644)
        with self.session() as s:
            with self.assertRaises(Refused):
                s.open("/grants/1.json", os.O_RDONLY)
            with self.assertRaises(Refused):
                s.list("/grants")
        path.unlink()
        path.symlink_to(self.root / "2/grants/2.json")
        with self.session() as s:
            with self.assertRaises(OSError):
                s.open("/grants/1.json", os.O_RDONLY)
        # A non-root-owned test jail or root sender is never production valid.
        with self.assertRaises(Refused):
            with sender_session(self.jail, self.limits):
                self.fail("unsafe production session")


if __name__ == "__main__":
    unittest.main()
