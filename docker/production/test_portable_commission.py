# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import portable_commission as pc


def plan():
    return {
        "version": 1, "plan_only": True, "applied": False,
        "workload": {"devices": 1, "backups_per_device_per_day": 1,
                     "average_backup_kib": 256, "retention_days": 90,
                     "storage": "named_volume", "backup_modes": ["managed_sftp"],
                     "notification_channels": []},
        "resources": {"cpu_affinity_millicores": 4000, "cpu_quota_millicores": None,
                      "cpu_quota_observed": True, "cpu_visible_ceiling_millicores": 4000,
                      "memory_visible_total_mib": 8192, "memory_visible_available_mib": 8192,
                      "memory_limit_mib": None, "memory_limit_observed": True,
                      "memory_visible_ceiling_mib": 8192, "application_storage_free_mib": 10000},
        "recommendation": {"resource_tier": "balanced", "native_workers_per_supervisor_hint": 3,
                           "estimated_payload_mib": 23, "suggested_backup_space_mib": 5166,
                           "application_storage_comparison": "above_estimate",
                           "selected_storage_requires_separate_check": True},
    }


class PlanTests(unittest.TestCase):
    def validate(self, doc):
        return pc.validate_plan(json.dumps(doc).encode())

    def test_exact_export(self):
        self.assertEqual(self.validate(plan()), plan()["workload"])

    def test_unsupported_or_changed_inputs(self):
        for section, key, value in (
            ("workload", "storage", "existing_directory"),
            ("workload", "backup_modes", ["native", "managed_sftp"]),
            ("workload", "notification_channels", ["email"]),
            ("workload", "devices", True),
            ("workload", "devices", 10001),
            ("workload", "retention_days", 0),
            ("workload", "arbitrary_path", "/etc"),
            ("resources", "memory_limit_mib", "/etc"),
            ("recommendation", "suggested_backup_space_mib", 1),
            ("recommendation", "selected_storage_requires_separate_check", False),
        ):
            with self.subTest(section=section, key=key, value=value):
                doc = plan()
                doc[section][key] = value
                with self.assertRaises(pc.Refused):
                    self.validate(doc)

    def test_not_approval_or_applied_state(self):
        for key, value in (("version", True), ("applied", True), ("plan_only", False), ("approval", "yes")):
            doc = plan()
            doc[key] = value
            with self.assertRaises(pc.Refused):
                self.validate(doc)

    def test_duplicate_keys(self):
        with self.assertRaises(pc.Refused):
            pc.validate_plan(b'{"version":1,"version":1}')

    def test_read_only_file_guard(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            regular = root / "plan"
            regular.write_bytes(b"{}")
            self.assertEqual(pc.read_file(regular, 2), b"{}")
            with self.assertRaises(pc.Refused):
                pc.read_file(regular, 1)
            (root / "link").symlink_to(regular)
            with self.assertRaises(OSError):
                pc.read_file(root / "link", 10)
            os.mkfifo(root / "fifo")
            with self.assertRaises(pc.Refused):
                pc.read_file(root / "fifo", 10)

    def test_environment_ignores_compose_overrides(self):
        env = dict.fromkeys(pc.IMAGE_VARS, "reviewed:image")
        env.update(RCONFIG_PORTABLE_LAB_APPROVAL="loopback-only-v1",
                   COMPOSE_FILE="/tmp/untrusted", COMPOSE_PROFILES="wrong",
                   COMPOSE_PROJECT_NAME="wrong")
        with patch.dict(os.environ, env, clear=True):
            result = pc.environment()
        self.assertFalse(any(k.startswith("COMPOSE_") for k in result))
        self.assertEqual(result["RCONFIG_PORTABLE_MANAGED_APPROVAL"], pc.APPROVAL)

    def test_explicit_approval_before_docker(self):
        with patch("sys.argv", ["commission", "--project", "test", "--plan", "absent",
                                "--enrollment", "absent", "--apply"]), patch.object(pc, "Stack") as stack:
            self.assertEqual(pc.main(), 1)
        stack.assert_not_called()


class HashTests(unittest.TestCase):
    def test_explicit_all_services_hash_argument_and_parsing(self):
        stack = pc.Stack("synthetic", {})
        raw = ("app " + "a" * 64 + "\nscheduler " + "b" * 64 + "\n").encode()
        with patch.object(stack, "compose", return_value=raw) as cmd:
            self.assertEqual(stack.hashes(), {"app": "a" * 64, "scheduler": "b" * 64})
            self.assertEqual(stack.hashes(True), {"app": "a" * 64, "scheduler": "b" * 64})
            self.assertEqual(cmd.call_count, 2)
            self.assertEqual(cmd.call_args_list[0].args, (["config", "--hash=*"], "Compose config hash", False))
            self.assertEqual(cmd.call_args_list[1].args, (["config", "--hash=*"], "Compose config hash", True))

    def test_invalid_or_duplicate_hash_output_refused(self):
        stack = pc.Stack("synthetic", {})
        valid = ("app " + "a" * 64 + "\n").encode()
        for raw in (b"app\n", b"app invalid\n", valid + valid, valid + b"bad extra line\n"):
            with self.subTest(raw=raw), patch.object(stack, "compose", return_value=raw):
                with self.assertRaises(pc.Refused):
                    stack.hashes()


class SequenceTests(unittest.TestCase):
    def setUp(self):
        self.stack = pc.Stack("synthetic", {})
        self.base = dict.fromkeys(pc.BASE_SERVICES, "base")
        self.managed = self.base | dict.fromkeys(pc.ROLES, "managed")
        self.policy = {"devices": [{"device": 1, "rule": 1}]}
        s = self.stack
        base = {"volumes": {"storage": {}}}
        managed = {"volumes": {"storage": {}, "managed_data": {}}}
        s.config = Mock(side_effect=lambda managed_mode=False: managed if managed_mode else base)
        s.images = Mock(side_effect=lambda cfg: self.managed if cfg is managed else self.base)
        s.hashes = Mock(side_effect=lambda managed_mode=False: self.managed if managed_mode else self.base)
        s.volumes = Mock()
        s.check_rules = Mock()
        s.compose = Mock()

    def test_read_only_check(self):
        self.stack.snapshot = Mock(return_value=self.base)
        self.stack.commission(self.policy, b"{}", False)
        self.stack.compose.assert_not_called()

    def test_apply_stages_and_preserves_infrastructure(self):
        self.stack.snapshot = Mock(side_effect=[self.base, self.base, self.managed])
        self.stack.commission(self.policy, b"{}", True)
        args = [call.args[0] for call in self.stack.compose.call_args_list]
        self.assertEqual(args[0], ["run", "--rm", "--no-deps", "-T", "managed-storage-init", "init"])
        self.assertEqual(args[1], ["run", "--rm", "--no-deps", "-T", "managed-config-init"])
        self.assertEqual(args[2][-5:], list(pc.ROLES))
        self.assertNotIn("db", args[2])
        self.assertNotIn("redis", args[2])

    def test_repeat_does_not_restart(self):
        self.stack.snapshot = Mock(side_effect=[pc.Refused("not dormant"), self.managed, self.managed])
        self.stack.commission(self.policy, b"{}", True)
        self.assertEqual(self.stack.compose.call_count, 2)

    def test_abort_after_storage_refusal(self):
        self.stack.snapshot = Mock(return_value=self.base)
        self.stack.compose.side_effect = pc.Refused("storage")
        with self.assertRaises(pc.Refused):
            self.stack.commission(self.policy, b"{}", True)
        self.assertEqual(self.stack.compose.call_count, 1)

    def test_partial_or_mismatched_runtime_refused(self):
        self.stack.snapshot = Mock(side_effect=pc.Refused("unknown runtime"))
        with self.assertRaises(pc.Refused):
            self.stack.commission(self.policy, b"{}", True)
        self.stack.compose.assert_not_called()

    def test_active_rules_refused_before_writes(self):
        self.stack.snapshot = Mock(return_value=self.base)
        self.stack.check_rules.side_effect = pc.Refused("active")
        with self.assertRaises(pc.Refused):
            self.stack.commission(self.policy, b"{}", True)
        self.stack.compose.assert_not_called()


if __name__ == "__main__":
    unittest.main()
