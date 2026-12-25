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
            ("workload", "storage", "unknown"),
            ("workload", "backup_modes", ["managed_sftp", "managed_sftp"]),
            ("workload", "backup_modes", ["native", "unknown"]),
            ("workload", "backup_modes", []),
            ("workload", "backup_modes", [{"untrusted": True}]),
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

    def test_native_and_combined_plans(self):
        for modes in (["native"], ["native", "managed_sftp"], ["managed_sftp", "native"]):
            doc = plan()
            doc["workload"]["backup_modes"] = modes
            self.assertEqual(self.validate(doc)["backup_modes"], modes)

    def test_presence_plans(self):
        for modes in (["local_presence"], ["native", "local_presence"],
                      ["managed_sftp", "local_presence"], ["native", "managed_sftp", "local_presence"]):
            doc = plan()
            doc["workload"]["backup_modes"] = modes
            self.assertEqual(self.validate(doc)["backup_modes"], modes)
            doc["workload"]["storage"] = "existing_directory"
            self.assertEqual(self.validate(doc)["storage"], "existing_directory")
            if len(modes) == 1:
                self.assertEqual(pc.selection(doc["workload"], None, None, None), {})
            else:
                with self.assertRaises(pc.Refused):
                    pc.selection(doc["workload"], None, None, None)

    def test_presence_existing_source_guard(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path).resolve()
            source = root / "existing backups"
            source.mkdir()
            self.assertEqual(pc.presence_source(source), source)
            (root / "link").symlink_to(source)
            (root / "file").touch()
            for bad in (root / "link", root / "file", root / "missing", Path("/"), Path("/etc"), Path("relative")):
                with self.subTest(bad=bad), self.assertRaises((pc.Refused, OSError)):
                    pc.presence_source(bad)

    def test_presence_source_required_and_not_ambient(self):
        env = dict.fromkeys(pc.IMAGE_VARS[:-1], "reviewed:image")
        env.update(RCONFIG_PORTABLE_LAB_APPROVAL="loopback-only-v1",
                   RCONFIG_PRESENCE_SOURCE="/untrusted", RCONFIG_PORTABLE_PRESENCE_APPROVAL="untrusted")
        with patch.dict(os.environ, env, clear=True):
            self.assertNotIn("RCONFIG_PRESENCE_SOURCE", pc.environment(False))
            self.assertEqual(pc.environment(False, Path("/approved"))["RCONFIG_PRESENCE_SOURCE"], "/approved")
        doc = plan()
        doc["workload"]["backup_modes"] = ["local_presence"]
        with patch("sys.argv", ["commission", "--project", "test", "--plan", "plan", "--check"]), \
                patch.object(pc, "read_file", return_value=json.dumps(doc).encode()), patch.object(pc, "Stack") as stack:
            self.assertEqual(pc.main(), 1)
            stack.assert_not_called()

    def test_native_env_does_not_require_sftp_image(self):
        env = dict.fromkeys(pc.IMAGE_VARS[:-1], "reviewed:image")
        env["RCONFIG_PORTABLE_LAB_APPROVAL"] = "loopback-only-v1"
        with patch.dict(os.environ, env, clear=True):
            self.assertNotIn("RCONFIG_SFTP_IMAGE", pc.environment(False))
            with self.assertRaises(pc.Refused):
                pc.environment(True)

    def test_mismatched_profile_approval_and_enrollment(self):
        for modes, enrollment, approval in (
            (["native"], [], pc.APPROVAL),
            (["native"], ["--enrollment", "foreign"], "native-loopback-v1"),
            (["native", "managed_sftp"], [], "managed-native-loopback-v1"),
            (["managed_sftp"], ["--enrollment", "foreign"], "native-loopback-v1"),
        ):
            doc = plan()
            doc["workload"]["backup_modes"] = modes
            argv = ["commission", "--project", "test", "--plan", "plan",
                    "--apply", "--approval", approval, *enrollment]
            with self.subTest(modes=modes, approval=approval), patch("sys.argv", argv), \
                    patch.object(pc, "read_file", return_value=json.dumps(doc).encode()), \
                    patch.object(pc, "Stack") as stack:
                self.assertEqual(pc.main(), 1)
                stack.assert_not_called()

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


class IngressTests(unittest.TestCase):
    def test_ingress_overlay_only_applies_to_managed(self):
        env = {pc.INGRESS_APPROVAL_VAR: pc.INGRESS_APPROVAL,
               pc.INGRESS_BIND_VAR: "192.0.2.23", pc.INGRESS_PORT_VAR: "22222"}
        stack = pc.Stack("rconfig-test", env)
        self.assertEqual(stack.sftp_ingress, ("192.0.2.23", "22222"))
        self.assertNotIn(str(pc.ROOT / pc.MANAGED_INGRESS), stack.prefix)
        self.assertIn(str(pc.ROOT / pc.MANAGED_INGRESS), stack.managed)
        self.assertIsNone(pc.Stack("rconfig-test", {}).sftp_ingress)
        for override in ({pc.INGRESS_APPROVAL_VAR: ""}, {pc.INGRESS_BIND_VAR: "0.0.0.0"},
                         {pc.INGRESS_PORT_VAR: "65536"}):
            with self.assertRaises(pc.Refused):
                pc.Stack("rconfig-test", env | override)


class HashTests(unittest.TestCase):
    def test_explicit_all_services_hash_argument_and_parsing(self):
        stack = pc.Stack("synthetic", {})
        raw = ("app " + "a" * 64 + "\nscheduler " + "b" * 64 + "\n").encode()
        with patch.object(stack, "compose", return_value=raw) as cmd:
            self.assertEqual(stack.hashes(), {"app": "a" * 64, "scheduler": "b" * 64})
            self.assertEqual(stack.hashes(True), {"app": "a" * 64, "scheduler": "b" * 64})
            self.assertEqual(cmd.call_count, 2)
            self.assertEqual(cmd.call_args_list[0].args, (["config", "--hash=*"], "Compose config hash", False, False, False))
            self.assertEqual(cmd.call_args_list[1].args, (["config", "--hash=*"], "Compose config hash", True, False, False))

    def test_invalid_or_duplicate_hash_output_refused(self):
        stack = pc.Stack("synthetic", {})
        valid = ("app " + "a" * 64 + "\n").encode()
        for raw in (b"app\n", b"app invalid\n", valid + valid, valid + b"bad extra line\n"):
            with self.subTest(raw=raw), patch.object(stack, "compose", return_value=raw):
                with self.assertRaises(pc.Refused):
                    stack.hashes()


class ConfigTests(unittest.TestCase):
    def test_presence_config_does_not_change_base_service_inventory(self):
        stack = pc.Stack("synthetic", {"RCONFIG_PRESENCE_SOURCE": "/tmp/source"})
        base_services = {"init", "bootstrap", "db", "redis", "app", "horizon", "scheduler"}

        def normalized(managed, native, presence):
            names = set(base_services)
            if managed:
                names.update(pc.ROLES)
                names.update(pc.SETUP)
            if presence:
                names.update(pc.PRESENCE_SETUP)
            networks = {"backend": True, "ingress": False}
            if native:
                networks["device_egress"] = False
            services = {}
            volumes = {}
            for name in names:
                endpoints = ([] if name == "init" or name in pc.SETUP | pc.PRESENCE_SETUP
                             else ["backend", "ingress"] if name == "app"
                             else ["ingress"] if name == "sftp"
                             else ["backend", "device_egress"] if name == "horizon" and native
                             else ["backend"])
                mounts = []
                if presence and name in ("horizon", "presence-source-check"):
                    mounts.append({"type": "bind", "source": "/tmp/source", "target": pc.PRESENCE_TARGET,
                                   "read_only": True, "bind": {"create_host_path": False, "propagation": "rprivate"}})
                if presence and name in (*pc.PRESENCE_ROLES, "presence-config-init"):
                    mounts.append({"type": "volume", "source": "presence_approval", "target": "/run/rconfig-presence",
                                   "read_only": name != "presence-config-init"})
                    volumes["presence_approval"] = {"name": "synthetic_presence_approval"}
                services[name] = {"pull_policy": "never", "volumes": mounts,
                                  "networks": {n: ({"gw_priority": 1} if n == "device_egress" else {}) for n in endpoints},
                                  "ports": [{"host_ip": "127.0.0.1"}] if name in ("app", "sftp") else []}
            return {"name": "synthetic", "services": services, "volumes": volumes,
                    "networks": {n: {"name": "synthetic_" + n, "driver": "bridge", "internal": v}
                                 for n, v in networks.items()}}

        # Exercise the actual validator, not a mock of Stack.config. A Presence
        # validation must not contaminate the next dormant/native validation.
        with patch.object(stack, "compose", side_effect=lambda args, stage, m, n, p: json.dumps(normalized(m, n, p))), \
                patch.object(pc, "BASE_SERVICES", pc.BASE_SERVICES.copy()):
            for profile in [(False, False, True), (False, False, False),
                            (False, True, True), (False, True, False),
                            (True, False, True), (True, False, False),
                            (True, True, True), (True, True, False)]:
                with self.subTest(profile=profile):
                    self.assertEqual(stack.config(*profile), normalized(*profile))
                    self.assertEqual(pc.BASE_SERVICES, base_services)
                    self.assertTrue(pc.BASE_SERVICES.isdisjoint(pc.PRESENCE_SETUP))


class NetworkTests(unittest.TestCase):
    def test_existing_foreign_and_shared_native_network_refused(self):
        stack = pc.Stack("synthetic", {})
        name = "synthetic_device_egress"
        cfg = {"networks": {"device_egress": {"name": name, "internal": False}}}
        stack.command = Mock(return_value=(name + "\n").encode())
        info = {"Driver": "bridge", "Internal": False, "Labels": {
            "com.docker.compose.project": "synthetic", "com.docker.compose.network": "device_egress"},
            "Containers": {"horizon": {}}}
        stack.decode = Mock(return_value=[info])
        stack.networks(cfg, {"device_egress"}, "horizon")
        for changed in (
            info | {"Labels": {}},
            info | {"Internal": True},
            info | {"Containers": {"horizon": {}, "foreign": {}}},
        ):
            stack.decode.return_value = [changed]
            with self.assertRaises(pc.Refused):
                stack.networks(cfg, {"device_egress"}, "horizon")

    def test_missing_native_network_only_allowed_before_commission(self):
        stack = pc.Stack("synthetic", {})
        cfg = {"networks": {"device_egress": {"name": "synthetic_device_egress"}}}
        stack.command = Mock(return_value=b"")
        stack.networks(cfg, set())
        with self.assertRaises(pc.Refused):
            stack.networks(cfg, {"device_egress"})


class SequenceTests(unittest.TestCase):
    def setUp(self):
        self.stack = pc.Stack("synthetic", {})
        self.base = dict.fromkeys(pc.BASE_SERVICES, "base")
        self.managed = self.base | dict.fromkeys(pc.ROLES, "managed")
        self.native = self.base | {"horizon": "native"}
        self.combined = self.managed | {"horizon": "combined"}
        self.policy = {"devices": [{"device": 1, "rule": 1}]}
        s = self.stack
        ids = {(False, False, False): self.base, (True, False, False): self.managed,
               (False, True, False): self.native, (True, True, False): self.combined}
        ids.update({(a, b, True): value | dict.fromkeys(pc.PRESENCE_ROLES, "presence")
                    for (a, b, _), value in list(ids.items())})
        self.presence = ids[(False, False, True)]
        self.all = ids[(True, True, True)]
        configs = {mode: {"volumes": {"storage": {}} | ({"managed_data": {}} if mode[0] else {}) | ({"presence_approval": {}} if mode[2] else {}),
                          "networks": {"backend": {}, "ingress": {}} | ({"device_egress": {}} if mode[1] else {}),
                          "profile": mode} for mode in ids}
        s.config = Mock(side_effect=lambda managed=False, native=False, presence=False: configs[(managed, native, presence)])
        s.images = Mock(side_effect=lambda cfg: ids[cfg["profile"]])
        s.hashes = Mock(side_effect=lambda managed=False, native=False, presence=False: ids[(managed, native, presence)])
        s.volumes = Mock()
        s.networks = Mock()
        s.check_rules = Mock()
        s.check_native_work = Mock()
        s.compose = Mock(return_value=b"123:456\n")
        s.command = Mock(return_value=b"123:456\n")
        s.source_identity = Mock(return_value=b"123:456\n")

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

    def test_native_initial_apply_only_horizon(self):
        self.stack.snapshot = Mock(side_effect=[self.base, self.base, self.native])
        self.stack.commission({"devices": []}, None, True, False, True)
        call = self.stack.compose.call_args
        self.assertEqual(self.stack.compose.call_count, 1)
        self.assertEqual(call.args[0][-1:], ["horizon"])
        self.assertEqual(call.args[2:], (False, True, False))
        self.assertEqual(self.stack.check_native_work.call_count, 2)

    def test_native_repeat_no_writes(self):
        self.stack.snapshot = Mock(side_effect=[pc.Refused("not base"), self.native, self.native])
        self.stack.commission({"devices": []}, None, True, False, True)
        self.stack.compose.assert_not_called()

    def test_managed_add_native_preserves_other_roles(self):
        self.stack.snapshot = Mock(side_effect=[pc.Refused("not dormant"), self.managed, self.managed, self.combined])
        self.stack.commission(self.policy, b"{}", True, True, True)
        self.assertEqual(self.stack.compose.call_count, 3)
        self.assertEqual(self.stack.compose.call_args.args[0][-1:], ["horizon"])
        self.assertEqual(self.stack.compose.call_args.args[2:], (True, True, False))

    def test_native_add_managed(self):
        self.stack.snapshot = Mock(side_effect=[pc.Refused("not dormant"), pc.Refused("not managed"),
                                                self.native, self.native, self.combined])
        self.stack.commission(self.policy, b"{}", True, True, True)
        self.assertEqual(self.stack.compose.call_args.args[0][-5:], list(pc.ROLES))

    def test_reject_recreation_of_unrelated_service(self):
        self.stack.snapshot = Mock(side_effect=[self.base, self.base, self.native | {"db": "unexpected"}])
        with self.assertRaises(pc.Refused):
            self.stack.commission({"devices": []}, None, True, False, True)

    def test_native_work_refused_before_writes(self):
        self.stack.snapshot = Mock(return_value=self.base)
        self.stack.check_native_work.side_effect = pc.Refused("busy")
        with self.assertRaises(pc.Refused):
            self.stack.commission({"devices": []}, None, True, False, True)
        self.stack.compose.assert_not_called()

    def test_native_downgrade_refused(self):
        self.stack.snapshot = Mock(side_effect=pc.Refused("combined runtime is not subset"))
        with self.assertRaises(pc.Refused):
            self.stack.commission({"devices": []}, None, True, False, True)
        self.stack.compose.assert_not_called()

    def test_presence_adds_only_three_roles(self):
        self.stack.snapshot = Mock(side_effect=[self.base, self.base, self.presence])
        self.stack.commission({"devices": []}, None, True, False, False, True)
        args = [call.args[0] for call in self.stack.compose.call_args_list]
        self.assertEqual(args[0][-1], "presence-source-check")
        self.assertEqual(args[1][-1], "presence-config-init")
        self.assertEqual(args[2][-3:], list(pc.PRESENCE_ROLES))

    def test_presence_add_to_combined(self):
        self.stack.snapshot = Mock(side_effect=[pc.Refused("base"), pc.Refused("managed"),
            pc.Refused("native"), self.combined, self.combined, self.all])
        self.stack.commission(self.policy, b"{}", True, True, True, True)
        self.assertEqual(self.stack.compose.call_count, 5)
        self.assertEqual(self.stack.compose.call_args.args[0][-3:], list(pc.PRESENCE_ROLES))

    def test_presence_repeat_does_not_recreate(self):
        self.stack.snapshot = Mock(side_effect=[pc.Refused("other")] * 7 + [self.all, self.all])
        self.stack.commission(self.policy, b"{}", True, True, True, True)
        self.assertEqual(self.stack.compose.call_count, 4)

    def test_wrong_source_refused_before_approval(self):
        self.stack.snapshot = Mock(return_value=self.base)
        self.stack.compose.return_value = b"wrong\n"
        with self.assertRaises(pc.Refused):
            self.stack.commission({"devices": []}, None, True, False, False, True)
        self.assertEqual(self.stack.compose.call_count, 1)
        self.assertEqual(self.stack.compose.call_args.args[0][-1], "presence-source-check")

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
