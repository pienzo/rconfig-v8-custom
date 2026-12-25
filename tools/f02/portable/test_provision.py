# SPDX-License-Identifier: GPL-3.0-or-later
import base64
import unittest

from portable.provision import (identities, parse, records, serialized, ingress_selection,
                                INGRESS_APPROVAL_VAR, INGRESS_APPROVAL, INGRESS_BIND_VAR, INGRESS_PORT_VAR)
from publisher.publish import Refused


def key(n):
    wire = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes([n]) * 32
    return "ssh-ed25519 " + base64.b64encode(wire).decode()


def fixture():
    return {"version": 1, "budget": {
        "version": 1, "total": {"bytes": 131072, "files": 1000},
        "publication": {"bytes": 512, "files": 1},
        "metadata": {"bytes": 65536, "files": 100},
        "reserve_bytes": 67108864, "reserve_inodes": 128}, "devices": [
        {"device": d, "rule": d + 100, "filename": "backup-{run}.cfg",
         "public_key": key(i + 1), "limits": {
             "max_bytes": 2048, "max_files": 8, "max_file_bytes": 512,
             "reserve_bytes": 67108864, "reserve_inodes": 128}}
        for i, d in enumerate((424242, 3))]}


class ProvisionTest(unittest.TestCase):
    def test_explicit_sftp_ingress_selection_and_default(self):
        self.assertIsNone(ingress_selection({}))
        self.assertIsNone(ingress_selection({INGRESS_PORT_VAR: "22222"}))
        selected = {INGRESS_APPROVAL_VAR: INGRESS_APPROVAL, INGRESS_BIND_VAR: "192.0.2.23",
                    INGRESS_PORT_VAR: "22"}
        self.assertEqual(ingress_selection(selected), ("192.0.2.23", "22"))
        for key in selected:
            with self.subTest(missing=key), self.assertRaises((Refused, ValueError)):
                ingress_selection({k: v for k, v in selected.items() if k != key})
        for key, value in ((INGRESS_APPROVAL_VAR, "yes"), (INGRESS_BIND_VAR, "0.0.0.0"),
                           (INGRESS_BIND_VAR, "127.0.0.2"), (INGRESS_BIND_VAR, "224.0.0.1"),
                           (INGRESS_BIND_VAR, "255.255.255.255"), (INGRESS_BIND_VAR, "::"),
                           (INGRESS_BIND_VAR, "192.0.02.23"), (INGRESS_BIND_VAR, "example.invalid"),
                           (INGRESS_PORT_VAR, "0"), (INGRESS_PORT_VAR, "65536"),
                           (INGRESS_PORT_VAR, "022"), (INGRESS_PORT_VAR, "22-23"),
                           (INGRESS_PORT_VAR, "22/tcp")):
            with self.subTest(key=key, value=value), self.assertRaises((Refused, ValueError)):
                ingress_selection(selected | {key: value})


    def reject(self, mutate):
        value = fixture()
        mutate(value)
        with self.assertRaises((Refused, KeyError, TypeError, ValueError)):
            parse(serialized(value))

    def test_numeric_identities_are_canonical_and_independent_of_device_id(self):
        value = fixture()
        first = parse(serialized(value))
        value["devices"].reverse()
        second = parse(serialized(value))
        self.assertEqual(first, second)
        self.assertEqual([(e["device"], uid) for e, uid in identities(first)], [(3, 20000), (424242, 20001)])
        self.assertEqual(records(first), records(second))

    def test_rejects_duplicate_devices_rules_and_keys(self):
        for name in ("device", "rule", "public_key"):
            with self.subTest(name=name):
                self.reject(lambda v: v["devices"][1].update({name: v["devices"][0][name]}))

    def test_rejects_options_comments_multiline_and_non_ed25519(self):
        for invalid in ("command=\"id\" " + key(2), key(2) + " comment", key(2) + "\n",
                        "ssh-rsa " + key(2).split()[1], "ssh-ed25519 " + "A" * 68):
            with self.subTest(invalid=invalid):
                self.reject(lambda v: v["devices"][0].update(public_key=invalid))

    def test_rejects_invalid_templates_and_implicit_approval(self):
        for value in ("../backup-{run}.cfg", "backup-{run}-{run}.cfg", "backup.cfg"):
            self.reject(lambda v: v["devices"][0].update(filename=value))
        self.reject(lambda v: v["devices"][0].update(enabled=True))

    def test_rejects_invalid_capacity(self):
        self.reject(lambda v: v["budget"]["total"].update(bytes=65536))
        self.reject(lambda v: v["budget"]["metadata"].update(files=12))
        self.reject(lambda v: v["devices"][0]["limits"].update(max_bytes=512))
        self.reject(lambda v: v["devices"][0]["limits"].update(reserve_bytes=1))
        self.reject(lambda v: v["devices"][0]["limits"].update(max_files=1))

    def test_rejects_invalid_types_and_duplicate_json_fields(self):
        self.reject(lambda v: v.update(version=True))
        self.reject(lambda v: v["devices"][0].update(device=True))
        self.reject(lambda v: v["devices"][0].update(limits=[]))
        with self.assertRaises(Refused):
            parse(b'{"version":1,"version":1}')


if __name__ == "__main__":
    unittest.main()
