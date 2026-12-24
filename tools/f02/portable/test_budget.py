# SPDX-License-Identifier: GPL-3.0-or-later
import contextlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from portable.budget import Cap, add, check_entries, free_guard, parse_budget, record_inventory
from portable.coordinator import LocalReader, require_approval
from publisher.publish import OPEN_DIR, Refused


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.policy = {"version": 1, "total": {"bytes": 200000, "files": 100},
                       "publication": {"bytes": 80000, "files": 20},
                       "metadata": {"bytes": 80000, "files": 20},
                       "reserve_bytes": 67108864, "reserve_inodes": 128}

    def parse(self):
        return parse_budget(json.dumps(self.policy).encode())

    def test_strict_budget(self):
        caps, reserve, inodes = self.parse()
        caps["total"].fits(add(caps["publication"], caps["metadata"]), Cap(40000, 60))
        self.assertEqual((reserve, inodes), (67108864, 128))
        for growth in (Cap(40001, 0), Cap(0, 61)):
            with self.assertRaises(Refused):
                caps["total"].fits(add(caps["publication"], caps["metadata"]), growth)
        for key, value in (("version", True), ("reserve_bytes", 1), ("reserve_inodes", 127),
                           ("publication", {"bytes": True, "files": 10}),
                           ("metadata", {"bytes": 1, "files": 100001})):
            with self.subTest(key=key):
                original = self.policy[key]
                self.policy[key] = value
                with self.assertRaises(Refused):
                    self.parse()
                self.policy[key] = original

    def test_inventory_counts_zero_partial_and_rejects_growth(self):
        with tempfile.TemporaryDirectory() as path, contextlib.ExitStack() as stack:
            fd = os.open(path, OPEN_DIR)
            stack.callback(os.close, fd)
            p = Path(path)
            (p / "a").write_bytes(b"abc")
            (p / "partial").touch()
            check_entries(fd, {"a", "partial"})
            self.assertEqual(record_inventory(fd, Cap(3, 2), lambda n, s: None), Cap(3, 2))
            for cap in (Cap(2, 2), Cap(3, 1)):
                with self.assertRaises(Refused):
                    record_inventory(fd, cap, lambda n, s: None)
            for name, make in (("linked", lambda: os.link(p / "a", p / "linked")),
                               ("linked", lambda: (p / "linked").symlink_to(p / "a")),
                               ("linked", lambda: os.mkfifo(p / "linked"))):
                make()
                with self.assertRaises(Refused):
                    record_inventory(fd, Cap(100, 100), lambda n, s: None)
                (p / name).unlink()
            with self.assertRaises(Refused):
                check_entries(fd, {"a"})

    def test_free_reserve(self):
        with tempfile.TemporaryDirectory() as path:
            fd = os.open(path, OPEN_DIR)
            try:
                fields = dict(f_frsize=4096, f_bavail=20000, f_files=1000,
                              f_favail=130, f_flag=0)
                with patch("portable.budget.os.fstatvfs") as vfs:
                    from types import SimpleNamespace
                    vfs.side_effect = lambda _: SimpleNamespace(**fields)
                    free_guard(fd, Cap(4096, 2), 67108864, 128)
                    with self.assertRaises(Refused):
                        free_guard(fd, Cap(4096, 3), 67108864, 128)
                    fields["f_bavail"] = 16384
                    with self.assertRaises(Refused):
                        free_guard(fd, Cap(1, 1), 67108864, 128)
                    fields["f_flag"] = os.ST_RDONLY
                    with self.assertRaises(Refused):
                        free_guard(fd, Cap(0, 0), 67108864, 128)
            finally:
                os.close(fd)

    def test_missing_approval_is_explicit_refusal(self):
        with tempfile.TemporaryDirectory() as path:
            fd = os.open(path, OPEN_DIR)
            try:
                with self.assertRaises(Refused):
                    require_approval(fd, 2)
                with patch("portable.coordinator.bounded_read", side_effect=FileNotFoundError):
                    with self.assertRaises(Refused):
                        require_approval(fd, 2)
                with patch("portable.coordinator.bounded_read", side_effect=PermissionError):
                    with self.assertRaises(PermissionError):
                        require_approval(fd, 2)
                with patch("portable.coordinator.bounded_read", return_value=b"enabled-v1\n"):
                    require_approval(fd, 2)
                with patch("portable.coordinator.bounded_read", return_value=b"wrong"):
                    with self.assertRaises(Refused):
                        require_approval(fd, 2)
            finally:
                os.close(fd)

    def test_reader_refuses_non_contract_input_before_execution(self):
        reader = LocalReader("/nonexistent")
        with patch("portable.coordinator.subprocess.run") as run:
            for operation, data in (("shell", b"x\n"), ("authorize-grant", b"x"),
                                    ("admit-publication", b"a\nb\n"),
                                    ("next-managed-delivery", b"x" * 4097 + b"\n")):
                with self.assertRaises(Refused):
                    reader(operation, data)
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
