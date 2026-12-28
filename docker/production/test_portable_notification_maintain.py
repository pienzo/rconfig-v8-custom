# SPDX-License-Identifier: GPL-3.0-or-later
import unittest
from unittest.mock import Mock, patch

import portable_commission as pc
import portable_notification_maintain as pm
from test_portable_notify import fixture, raw


class ProfileTests(unittest.TestCase):
    def test_disable_and_selective_revocation(self):
        disabled = b'{"version":1,"settings":{}}'
        self.assertEqual(pm.replacement(disabled, ["local_presence"], []),
                         b'{"settings":{},"version":1}\n')
        doc = fixture()
        doc["settings"]["rconfig-telegram"] = {"enabled": False, "bot_token": "must-remove"}
        with self.assertRaises(ValueError):
            pm.replacement(raw(doc), ["local_presence"], ["email"])
        del doc["settings"]["rconfig-telegram"]
        self.assertTrue(pm.replacement(raw(doc), ["local_presence"], ["email"]))
        with self.assertRaises(ValueError):
            pm.replacement(disabled, ["local_presence"], ["email"])


class SequenceTests(unittest.TestCase):
    def setUp(self):
        self.base, self.target = Mock(), Mock()
        self.ids = {role: role + "-id" for role in pc.BASE_SERVICES}
        self.target.snapshot.return_value = self.ids
        self.desired = {"volumes": {"notification_config": {"name": "project_notification_config"}},
                        "networks": {"backend": {}, "device_egress": {}}}
        self.images = dict.fromkeys(pc.BASE_SERVICES, "image")
        self.target.images.return_value = self.images
        self.base.source_identity.return_value = b"1:2\n"
        self.changed = fixture()
        self.changed["settings"]["rconfig-backup-email"]["recipient"] = "replacement@example.invalid"
        self.old = raw(fixture())
        self.new = raw(self.changed)
        for module, name, result in ((pm.pn, "contract", ({}, self.desired, {}, self.images, {}, {})),
                                     (pm.pn, "verify_source", None), (pm, "consumers", None),
                                     (pm, "idle", None), (pm, "seal", "READY")):
            mock = patch.object(module, name, return_value=result)
            self.addCleanup(mock.stop)
            setattr(self, name, mock.start())

    def call(self, apply):
        pm.maintain(self.base, self.target, ["local_presence"], ["email"], self.old, self.new, apply)

    def test_check_no_stop_no_write(self):
        self.call(False)
        self.target.compose.assert_not_called()
        self.assertFalse(self.seal.call_args.args[-1])

    def test_pending_delivery_refuses_before_stopping(self):
        self.idle.side_effect = pc.Refused("pending delivery")
        with self.assertRaises(pc.Refused):
            self.call(True)
        self.target.compose.assert_not_called()

    def test_late_pending_delivery_refuses_before_write(self):
        self.idle.side_effect = [None, pc.Refused("late pending delivery")]
        with self.assertRaises(pc.Refused):
            self.call(True)
        self.assertEqual([x.args[0][0] for x in self.target.compose.call_args_list], ["stop", "stop"])
        self.assertEqual(self.seal.call_count, 1)

    def test_rotation_and_repeat(self):
        self.seal.side_effect = ["READY", "UPDATED", "EXISTING"]
        self.call(True)
        self.assertEqual([x.args[0][0] for x in self.target.compose.call_args_list], ["stop", "stop", "run", "up"])
        self.assertEqual(self.idle.call_count, 2)
        self.target.compose.reset_mock()
        self.seal.side_effect = None
        self.seal.return_value = "EXISTING"
        self.call(True)
        self.target.compose.assert_not_called()

    def test_stopped_recovery_and_running_journal_refusal(self):
        self.seal.return_value = "RESUME"
        with self.assertRaises(pc.Refused):
            self.call(True)
        self.target.compose.assert_not_called()
        self.target.snapshot.side_effect = [pc.Refused("stopped"), self.ids, self.ids, self.ids, self.ids]
        self.seal.side_effect = ["RESUME", "UPDATED", "EXISTING"]
        self.call(True)
        self.assertEqual([x.args[0][0] for x in self.target.compose.call_args_list], ["run", "up"])
        self.assertTrue(self.idle.call_args.args[-1])


if __name__ == "__main__":
    unittest.main()
