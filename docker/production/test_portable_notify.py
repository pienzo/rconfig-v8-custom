# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import portable_commission as pc
import portable_notify as pn
from portable_notification_profile import parse
from test_portable_commission import plan


def fixture(floor="2099-01-01 00:00:00"):
    return {"version": 1, "settings": {
        "custom-backup-notifications": {"enabled": True, "local_presence_enabled": True,
                                       "local_presence_from_utc": floor, "local_presence_events_email": "presence.present"},
        "rconfig-backup-email": {"enabled": True, "host": "127.0.0.1", "port": 2465, "mode": "smtps",
                                 "username": "synthetic", "password": "synthetic-only",
                                 "from": "source@example.invalid", "recipient": "sink@example.invalid"}}}


def raw(doc):
    return json.dumps(doc).encode()


class ProfileTests(unittest.TestCase):
    def test_exact_plan_channels_and_source_only(self):
        value = parse(raw(fixture()), prospective=True, modes=["local_presence"], channels=["email"])
        self.assertEqual(value, parse(value))
        for modes, channels in ((["native"], ["email"]), (["local_presence"], ["telegram"])):
            with self.assertRaises(ValueError):
                parse(value, modes=modes, channels=channels)

    def test_reject_unknown_fields_types_and_bad_events(self):
        for section, key, value in (
            ("rconfig-backup-email", "foreign", True),
            ("rconfig-backup-email", "port", True),
            ("rconfig-backup-email", "password", "invalid\nsecret"),
            ("custom-backup-notifications", "local_presence_events_email", "backup.success"),
            ("custom-backup-notifications", "local_presence_events_telegram", "presence.present"),
            ("custom-backup-notifications", "local_presence_events_email", "presence.present,presence.present"),
            ("custom-backup-notifications", "local_presence_enabled", False),
        ):
            doc = fixture()
            doc["settings"].setdefault(section, {})[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                parse(raw(doc))

    def test_prospective_on_creation_only(self):
        old = fixture("2000-01-01 00:00:00")
        self.assertTrue(parse(raw(old), prospective=False))
        with self.assertRaises(ValueError):
            parse(raw(old), prospective=True)
        with self.assertRaises(ValueError):
            parse(b'{"version":1,"version":1,"settings":{}}')

    def test_full_channel_plan(self):
        doc = fixture()
        settings = doc["settings"]
        floor = settings["custom-backup-notifications"]["local_presence_from_utc"]
        settings["custom-backup-notifications"].update(f02_from_utc=floor,
            local_presence_events_telegram="presence.present,presence.error",
            local_presence_events_whatsapp="presence.present,presence.absent")
        settings["rconfig-native-backup-notifications"] = {"enabled": True, "from_utc": floor}
        settings["rconfig-telegram"] = {"enabled": True, "bot_token": "synthetic", "chat_id": "123"}
        settings["rconfig-whatsapp"] = {"enabled": True, "from_utc": floor, "policy_approved": True,
                                        "presence_policy_approved": True}
        self.assertTrue(parse(raw(doc), modes=["native","managed_sftp","local_presence"], channels=["email","telegram","whatsapp"]))
        settings["rconfig-whatsapp"]["presence_policy_approved"] = False
        with self.assertRaises(ValueError):
            parse(raw(doc))

    def test_plan_validator_opt_in_only(self):
        doc = plan()
        doc["workload"]["notification_channels"] = ["email"]
        self.assertEqual(pc.validate_plan(raw(doc), allow_notifications=True)["notification_channels"], ["email"])
        with self.assertRaises(pc.Refused):
            pc.validate_plan(raw(doc))
        for channels in (["email","email"], ["unknown"], "email"):
            doc["workload"]["notification_channels"] = channels
            with self.assertRaises(pc.Refused):
                pc.validate_plan(raw(doc), allow_notifications=True)

    def test_private_input(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "provider.json"
            path.write_bytes(raw(fixture()))
            path.chmod(0o600)
            self.assertEqual(pn.private_input(path), raw(fixture()))
            path.chmod(0o644)
            with self.assertRaises(pc.Refused):
                pn.private_input(path)
            sym = path.with_name("link")
            sym.symlink_to(path)
            with self.assertRaises(OSError):
                pn.private_input(sym)


class SequenceTests(unittest.TestCase):
    def setUp(self):
        self.base, self.target = Mock(), Mock()
        self.before = {name: name + "-old" for name in pc.BASE_SERVICES}
        self.after = self.before | {name: name + "-new" for name in pn.ROLES}
        self.base.config.return_value = {"volumes": {"storage": {}}, "networks": {"backend": {}, "ingress": {}}}
        self.target.config.return_value = {"volumes": {"storage": {}, "notification_config": {}},
                                          "networks": {"backend": {}, "ingress": {}, "device_egress": {}}}
        self.base.images.return_value = self.target.images.return_value = dict.fromkeys(pc.BASE_SERVICES, "image")
        self.base.hashes.return_value = dict.fromkeys(pc.BASE_SERVICES, "old")
        self.target.hashes.return_value = self.base.hashes.return_value | dict.fromkeys(pn.ROLES, "new")
        self.base.snapshot.return_value = self.before
        self.target.snapshot.return_value = self.after
        self.base.source_identity.return_value = b"123:456\n"
        self.target.source_identity.return_value = self.base.source_identity.return_value
        self.base.command.return_value = self.target.command.return_value = b"123:456\n"

    def run_commission(self, apply=True, config=None):
        pn.commission(self.base, self.target, ["local_presence"], ["email"], raw(config or fixture()), apply)

    def test_check_read_only_then_apply(self):
        self.run_commission(False)
        self.target.compose.assert_not_called()
        self.run_commission()
        calls = [c.args[0] for c in self.target.compose.call_args_list]
        self.assertEqual(calls[0][-1], "notification-config-init")
        self.assertEqual(calls[1][-3:], ["app", "app", "--check"])
        self.assertEqual(calls[2][-3:], list(pn.ROLES))

    def test_repeated_apply_verifies_seal_without_restarts(self):
        self.base.snapshot.side_effect = pc.Refused("profile differs")
        self.target.snapshot.return_value = self.before
        self.run_commission(config=fixture("2000-01-01 00:00:00"))
        self.assertEqual(self.target.compose.call_count, 1)

    def test_past_initial_floor_refused_without_writes(self):
        with self.assertRaises(ValueError):
            self.run_commission(config=fixture("2000-01-01 00:00:00"))
        self.target.compose.assert_not_called()

    def test_seal_refusal_leaves_runtime_unchanged(self):
        self.target.compose.side_effect = pc.Refused("seal")
        with self.assertRaises(pc.Refused):
            self.run_commission()
        self.assertEqual(self.target.compose.call_count, 1)

    def test_unknown_profile_and_wrong_worker_source_refused(self):
        self.base.command.return_value = b"different"
        with self.assertRaises(pc.Refused):
            self.run_commission()
        self.target.compose.assert_not_called()


if __name__ == "__main__":
    unittest.main()
