# SPDX-License-Identifier: GPL-3.0-or-later
import argparse
import base64
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import portable_commission as pc
import portable_notify as pn
import portable_setup as ps
from portable_notification_profile import parse
from test_portable_commission import plan
from test_portable_notify import fixture, raw


class InputTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.args = argparse.Namespace(plan=self.root / "plan.json", enrollment=None,
                                       profile=None, presence_source=None, app_storage=None,
                                       managed_storage=None, plan_b64=None)

    def write_plan(self, modes, channels, storage="named_volume"):
        doc = plan()
        doc["workload"].update(backup_modes=modes, notification_channels=channels, storage=storage)
        self.args.plan.write_text(json.dumps(doc))

    def test_native_minimal_and_strict_extra_input(self):
        self.write_plan(["native"], [])
        self.assertEqual(ps.selected_inputs(self.args), (["native"], [], {"devices": []}, None, None, {}, None))
        for name in ("enrollment", "profile", "presence_source", "managed_storage"):
            with self.subTest(name=name):
                setattr(self.args, name, self.root)
                with self.assertRaises((pc.Refused, OSError)):
                    ps.selected_inputs(self.args)
                setattr(self.args, name, None)

    def test_presence_with_provider_validated_before_stack(self):
        self.write_plan(["local_presence"], ["email"], "existing_directory")
        self.args.presence_source = self.root / "source"
        self.args.presence_source.mkdir()
        self.args.profile = self.root / "profile.json"
        self.args.profile.write_bytes(raw(fixture()))
        self.args.profile.chmod(0o600)
        selected = ps.selected_inputs(self.args)
        self.assertEqual(selected[-1], parse(raw(fixture())))
        self.args.profile.chmod(0o644)
        with self.assertRaises(pc.Refused):
            ps.selected_inputs(self.args)
        self.args.profile.chmod(0o600)
        self.write_plan(["local_presence"], ["telegram"], "existing_directory")
        with self.assertRaises(ValueError):
            ps.selected_inputs(self.args)

    def test_missing_managed_enrollment_or_oversized_count(self):
        self.write_plan(["managed_sftp"], [])
        with self.assertRaises(pc.Refused):
            ps.selected_inputs(self.args)
        self.args.enrollment = self.root / "enrollment.json"
        self.args.enrollment.write_text("{}")
        with patch.object(pc, "parse_enrollment", return_value={"devices": [{}, {}]}):
            with self.assertRaises(pc.Refused):
                ps.selected_inputs(self.args)

    def test_apply_requires_explicit_approval_before_reading_input(self):
        args = ["setup", "--project", "test", "--plan", "missing.json"]
        for extra in (["--apply"], ["--check", "--approval", ps.APPROVAL]):
            with patch("sys.argv", args + extra), patch.object(ps, "selected_inputs") as read:
                self.assertEqual(ps.main(), 1)
                read.assert_not_called()

    def test_inline_plan_matches_file_for_check_and_apply(self):
        self.write_plan(["native"], [])
        expected = ps.selected_inputs(self.args)
        encoded = base64.b64encode(self.args.plan.read_bytes()).decode("ascii")
        self.args.plan = None
        self.args.plan_b64 = encoded
        self.assertEqual(ps.selected_inputs(self.args), expected)
        for action in (["--check"], ["--apply", "--approval", ps.APPROVAL]):
            with self.subTest(action=action), patch("sys.argv", [
                "setup", "--project", "test", "--plan-b64=" + encoded, *action,
            ]), patch.object(pc, "environment", return_value={}), \
                    patch.object(pc, "Stack") as stack, patch.object(ps, "commission") as commission:
                self.assertEqual(ps.main(), 0)
                commission.assert_called_once_with(stack.return_value, None, ["native"], [],
                    {"devices": []}, None, None, "--apply" in action)

    def test_inline_plan_refuses_malformed_oversized_or_invalid_schema_before_docker(self):
        self.write_plan(["native"], [])
        encoded = base64.b64encode(self.args.plan.read_bytes()).decode("ascii")
        for value in ("", "!!!!", encoded + "\n", "YR==", "YQ====",
                      "A" * (ps.ENCODED_PLAN_LIMIT + 1),
                      base64.b64encode(b" " * (pc.PLAN_LIMIT + 1)).decode("ascii"),
                      base64.b64encode(b'{"version":1,"version":1}').decode("ascii"),
                      base64.b64encode(b'{"secret":"not allowed"}').decode("ascii")):
            with self.subTest(length=len(value)), patch("sys.argv", [
                "setup", "--project", "test", "--plan-b64=" + value, "--apply", "--approval", ps.APPROVAL,
            ]), patch.object(pc, "environment") as env, patch.object(pc, "Stack") as stack:
                self.assertEqual(ps.main(), 1)
                env.assert_not_called()
                stack.assert_not_called()

    def test_inline_and_file_are_mutually_exclusive(self):
        with patch("sys.argv", ["setup", "--project", "test", "--plan", "file.json",
                               "--plan-b64=YQ=="]), patch.object(pc, "Stack") as stack:
            with self.assertRaises(SystemExit) as result:
                ps.main()
            self.assertEqual(result.exception.code, 2)
            stack.assert_not_called()


class SequenceTests(unittest.TestCase):
    def setUp(self):
        self.base, self.target = Mock(), Mock()
        self.policy = {"devices": [{"device": 1, "rule": 1}]}
        self.modes = ["native", "managed_sftp", "local_presence"]
        self.channels = ["email"]
        self.provider = parse(raw(fixture()))
        self.target.snapshot.side_effect = pc.Refused("not active")
        self.contract = self.enterContext(patch.object(pn, "contract",
            return_value=({}, {"networks": {}, "volumes": {}}, {}, {}, {}, {})))
        self.notifier = self.enterContext(patch.object(pn, "commission"))

    def invoke(self, apply=True, provider=None):
        ps.commission(self.base, self.target, self.modes, self.channels,
                      self.policy, b"enrollment", provider or self.provider, apply)

    def test_one_apply_orders_backup_then_notification(self):
        order = Mock()
        order.attach_mock(self.base.commission, "backup")
        order.attach_mock(self.notifier, "notifications")
        self.invoke()
        self.assertEqual([call[0] for call in order.mock_calls], ["backup", "notifications"])
        self.base.commission.assert_called_once_with(self.policy, b"enrollment", True, True, True, True, verify_existing=True)
        self.notifier.assert_called_once_with(self.base, self.target, self.modes, self.channels, self.provider, True)

    def test_check_new_runtime_does_not_apply_or_seal(self):
        self.invoke(False)
        self.base.commission.assert_called_once_with(self.policy, b"enrollment", False, True, True, True, verify_existing=True)
        self.target.compose.assert_not_called()
        self.notifier.assert_not_called()

    def test_contract_floor_and_backup_refusal_never_launch_notification(self):
        with self.assertRaises(ValueError):
            self.invoke(provider=raw(fixture("2000-01-01 00:00:00")))
        self.base.commission.assert_not_called()
        self.notifier.assert_not_called()
        self.contract.side_effect = pc.Refused("contract")
        with self.assertRaises(pc.Refused):
            self.invoke()
        self.base.commission.assert_not_called()
        self.contract.side_effect = None
        self.base.commission.side_effect = pc.Refused("backup")
        with self.assertRaises(pc.Refused):
            self.invoke()
        self.notifier.assert_not_called()

    def test_existing_notified_profile_uses_exact_final_stack_and_same_provider(self):
        self.target.snapshot.side_effect = None
        self.target.snapshot.return_value = {"app": "existing"}
        old = parse(raw(fixture("2000-01-01 00:00:00")))
        path = "/run/rconfig-notifications/notification_runtime_config"
        self.target.command.return_value = f"{hashlib.sha256(old).hexdigest()}  {path}\n".encode()
        self.invoke(provider=old)
        self.base.commission.assert_not_called()
        self.target.commission.assert_called_once_with(self.policy, b"enrollment", True, True, True, True, verify_existing=True)
        self.notifier.assert_called_once_with(self.base, self.target, self.modes, self.channels, old, True)
        self.target.commission.reset_mock()
        self.notifier.reset_mock()
        with self.assertRaises(pc.Refused):
            self.invoke(False)
        self.target.commission.assert_not_called()
        self.notifier.assert_not_called()

    def test_no_channel_selection_only_uses_backup_stage(self):
        ps.commission(self.base, None, ["native"], [], {"devices": []}, None, None, True)
        self.base.commission.assert_called_once_with({"devices": []}, None, True, False, True, False, verify_existing=True)
        self.contract.assert_not_called()
        self.notifier.assert_not_called()


class ExactStackTests(unittest.TestCase):
    def test_notification_terminal_stack_never_considers_lower_profiles(self):
        stack = pc.Stack("synthetic", {}, notifications=True)
        profile = (True, False, False)
        ids = {name: name for name in pc.BASE_SERVICES | set(pc.ROLES)}
        config = {"volumes": {"storage": {}, "notification_config": {}},
                  "networks": {"backend": {}, "ingress": {}, "device_egress": {}}}
        stack.config = Mock(return_value=config)
        stack.hashes = Mock(return_value=ids)
        stack.images = Mock(return_value=ids)
        stack.volumes = Mock()
        stack.networks = Mock()
        stack.snapshot = Mock(return_value=ids)
        stack.check_rules = Mock()
        stack.check_native_work = Mock()
        stack.compose = Mock()
        stack.verify_enrollment = Mock()
        policy = {"devices": [{"device": 1, "rule": 1}]}
        stack.commission(policy, b"enrollment", True, *profile, verify_existing=True)
        stack.config.assert_called_once_with(*profile)
        stack.verify_enrollment.assert_called_once_with(policy, "sftp")
        self.assertEqual(stack.compose.call_count, 2)
        self.assertFalse(any(c.args[0][0] == "up" for c in stack.compose.call_args_list))
        self.assertEqual(stack.networks.call_args.args[-1], "horizon")
        stack.snapshot.side_effect = pc.Refused("profile differs")
        stack.compose.reset_mock()
        with self.assertRaises(pc.Refused):
            stack.commission(policy, b"enrollment", True, *profile, verify_existing=True)
        stack.compose.assert_not_called()

    def test_enrollment_digest_check_uses_only_output_digest(self):
        stack = pc.Stack("synthetic", {})
        policy = {"devices": []}
        digest = hashlib.sha256(pc.serialized(policy)).hexdigest()
        stack.command = Mock(return_value=f"{digest}  /run/rconfig-f02/enrollment.json\n".encode())
        stack.verify_enrollment(policy, "sftp-id")
        self.assertEqual(stack.command.call_args.args[0], ["docker", "exec", "--user", "0:0", "sftp-id",
                                                          "sha256sum", "/run/rconfig-f02/enrollment.json"])
        stack.command.return_value = b"different"
        with self.assertRaises(pc.Refused):
            stack.verify_enrollment(policy, "sftp-id")
