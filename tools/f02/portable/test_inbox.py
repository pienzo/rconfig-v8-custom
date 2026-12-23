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
from portable.inbox import Limits, locked_inbox, MAX_CHUNK


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.incoming = self.root / "incoming"
        self.incoming.mkdir(mode=0o750)
        self.incoming.chmod(0o750)
        (self.root / "session.lock").touch()
        (self.root / "session.lock").chmod(0o444)
        self.jail = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.jail)
        self.limits = Limits(12, 3, 10, 64 * 1024 * 1024, 128)

    def inbox(self, limits=None):
        return locked_inbox(self.jail, limits or self.limits)

    def test_exact_budget_and_refusal_before_growth(self):
        with self.inbox() as inbox:
            inbox.create("one.cfg")
            inbox.write("one.cfg", 0, b"0123456789")
            inbox.create("two.cfg")
            inbox.write("two.cfg", 0, b"ab")
            self.assertEqual(inbox.inventory(), (2, 12))
            for name, offset, data in [("one.cfg", 10, b"x"), ("two.cfg", 2, b"x")]:
                with self.assertRaises(Refused):
                    inbox.write(name, offset, data)
            self.assertEqual((self.incoming / "one.cfg").read_bytes(), b"0123456789")
            self.assertEqual((self.incoming / "two.cfg").read_bytes(), b"ab")
            inbox.write("two.cfg", 0, b"cd")
            self.assertEqual(inbox.inventory(), (2, 12))

    def test_count_empty_files_and_restart(self):
        with self.inbox() as inbox:
            for name in ("a", "b", "c"):
                inbox.create(name)
            with self.assertRaises(Refused):
                inbox.create("d")
            self.assertEqual(inbox.inventory(), (3, 0))
        with self.inbox() as inbox:
            with self.assertRaises(Refused):
                inbox.create("d")
            inbox.remove("b")
            inbox.create("d")
            self.assertEqual(inbox.inventory(), (3, 0))

    def test_manifest_and_no_overwrite_rename(self):
        limits = Limits(10000, 3, 9000, 64 * 1024 * 1024, 128)
        with self.inbox(limits) as inbox:
            inbox.create("backup.ready.json")
            inbox.write("backup.ready.json", 0, b"x" * 4096)
            with self.assertRaises(Refused):
                inbox.write("backup.ready.json", 4096, b"x")
            inbox.rename("backup.ready.json", "old.json")
            inbox.create("backup.ready.json")
            with self.assertRaises(Refused):
                inbox.rename("old.json", "backup.ready.json")
            self.assertEqual(inbox.inventory(), (2, 4096))

    def test_no_sparse_or_unbounded_requests(self):
        with self.inbox() as inbox:
            inbox.create("a")
            for offset, data in [(1, b"x"), (-1, b"x"), (0, b"x" * (MAX_CHUNK + 1)), (True, b"x")]:
                with self.assertRaises(Refused):
                    inbox.write("a", offset, data)
            with self.assertRaises(Refused):
                inbox.shrink("a", 1)
            self.assertEqual(inbox.inventory(), (1, 0))

    def test_paths_and_non_regular_entries(self):
        with self.inbox() as inbox:
            for name in ("", ".", "..", "/outside", "a/b", "a\\b", "a\x00b", "a\udcff"):
                with self.assertRaises(Refused):
                    inbox.create(name)
            self.assertEqual(inbox.inventory(), (0, 0))
        target = self.root / "outside"
        target.write_bytes(b"untouched")
        for create in (lambda p: p.symlink_to(target), lambda p: os.link(target, p), lambda p: os.mkfifo(p), lambda p: p.mkdir()):
            item = self.incoming / "bad"
            create(item)
            with self.assertRaises(Refused):
                with self.inbox():
                    self.fail("unsafe inbox accepted")
            if item.is_dir() and not item.is_symlink():
                item.rmdir()
            else:
                item.unlink()
        self.assertEqual(target.read_bytes(), b"untouched")

    def test_shared_publisher_lock_and_release(self):
        external = os.open(self.root / "session.lock", os.O_RDONLY)
        self.addCleanup(os.close, external)
        with self.inbox() as inbox:
            with self.assertRaises(BlockingIOError):
                with self.inbox():
                    self.fail("second session accepted")
            with self.assertRaises(BlockingIOError):
                fcntl.flock(external, fcntl.LOCK_EX | fcntl.LOCK_NB)
            inbox.create("a")
        with self.assertRaises(Refused):
            inbox.create("stale")
        fcntl.flock(external, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with self.assertRaises(BlockingIOError):
            with self.inbox():
                self.fail("publisher lock ignored")
        fcntl.flock(external, fcntl.LOCK_UN)
        with self.inbox() as reopened:
            self.assertEqual(reopened.inventory(), (1, 0))

    def test_concurrent_requests_cannot_oversubscribe(self):
        with self.inbox() as inbox:
            inbox.create("a")
            inbox.create("b")
            gate = threading.Barrier(2)
            result = []
            def put(name):
                gate.wait()
                try:
                    inbox.write(name, 0, b"x" * 7)
                    result.append("accepted")
                except Refused:
                    result.append("refused")
            workers = [threading.Thread(target=put, args=(name,)) for name in ("a", "b")]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(5)
                self.assertFalse(worker.is_alive())
            self.assertCountEqual(result, ["accepted", "refused"])
            self.assertEqual(inbox.inventory(), (2, 7))

    def test_partial_write_accounted_and_no_false_success(self):
        with self.inbox() as inbox:
            inbox.create("a")
            real_write = os.pwrite
            def partial(fd, data, offset):
                if offset == 0:
                    return real_write(fd, data[:3], offset)
                raise OSError(errno.ENOSPC, "synthetic filesystem full")
            with patch("portable.inbox.os.pwrite", side_effect=partial):
                with self.assertRaises(OSError):
                    inbox.write("a", 0, b"abcdef")
            self.assertEqual(inbox.inventory(), (1, 3))
        with self.inbox() as inbox:
            self.assertEqual(inbox.inventory(), (1, 3))
            inbox.write("a", 3, b"def")
            inbox.sync("a")
            self.assertEqual((self.incoming / "a").read_bytes(), b"abcdef")

    def test_reserve_and_shrink(self):
        with self.inbox() as inbox:
            inbox.create("a")
            inbox.write("a", 0, b"0123456789")
            inbox.shrink("a", 2)
            self.assertEqual(inbox.inventory(), (1, 2))
            low = os.statvfs_result((4096,4096,10000,1,1,10000,1,1,0,255))
            with patch("portable.inbox.os.fstatvfs", return_value=low):
                with self.assertRaises(Refused):
                    inbox.write("a", 2, b"q")
                with self.assertRaises(Refused):
                    inbox.create("b")
            self.assertEqual(inbox.inventory(), (1, 2))

    def test_independent_jails_and_lock_integrity(self):
        second = self.root / "other-device"
        second.mkdir(mode=0o755)
        incoming = second / "incoming"
        incoming.mkdir(mode=0o750)
        incoming.chmod(0o750)
        (second / "session.lock").touch()
        (second / "session.lock").chmod(0o444)
        other = os.open(second, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with self.inbox() as a, locked_inbox(other, self.limits) as b:
                a.create("same.cfg")
                b.create("same.cfg")
                a.write("same.cfg", 0, b"a" * 10)
                b.write("same.cfg", 0, b"b" * 10)
                self.assertEqual(a.inventory(), (1, 10))
                self.assertEqual(b.inventory(), (1, 10))
            self.assertEqual((self.incoming / "same.cfg").read_bytes(), b"a" * 10)
            self.assertEqual((incoming / "same.cfg").read_bytes(), b"b" * 10)
        finally:
            os.close(other)
        (self.root / "session.lock").chmod(0o644)
        with self.assertRaises(Refused):
            with self.inbox():
                self.fail("writable lock accepted")

    def test_rename_to_manifest_refuses_oversized_file(self):
        limits = Limits(10000, 3, 9000, 64 * 1024 * 1024, 128)
        with self.inbox(limits) as inbox:
            inbox.create("large")
            inbox.write("large", 0, b"x" * 4097)
            with self.assertRaises(Refused):
                inbox.rename("large", "backup.ready.json")
            self.assertEqual(inbox.inventory(), (1, 4097))
            self.assertFalse((self.incoming / "backup.ready.json").exists())

    def test_limits_fail_closed(self):
        for limits in (Limits(12, 0, 10, 64 << 20, 128),
                       Limits(12, 3, 13, 64 << 20, 128),
                       Limits(12, 3, 10, 1, 128),
                       Limits(12, True, 10, 64 << 20, 128)):
            with self.assertRaises(Refused):
                with self.inbox(limits):
                    self.fail("unsafe limits accepted")


if __name__ == "__main__":
    unittest.main()
