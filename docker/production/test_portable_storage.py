# SPDX-License-Identifier: GPL-3.0-or-later
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import portable_commission as pc
import portable_storage as ps
from test_portable_commission import plan


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.app, self.managed, self.presence = (self.root / p for p in ("app data", "managed", "presence"))
        for path in (self.app, self.managed, self.presence):
            path.mkdir()
        self.paths = {"storage": self.app, "managed_data": self.managed}
        self.stack = pc.Stack("synthetic", dict(zip(pc.STORAGE_VARS.values(), map(str, self.paths.values()))))

    def test_exact_host_binding_and_independent_overlays(self):
        self.assertIn(str(pc.ROOT / pc.STORAGE_OVERLAYS["storage"]), self.stack.prefix)
        self.assertNotIn(str(pc.ROOT / pc.STORAGE_OVERLAYS["managed_data"]), self.stack.prefix)
        self.assertIn(str(pc.ROOT / pc.STORAGE_OVERLAYS["managed_data"]), self.stack.managed)
        self.assertEqual(pc.driver_options(self.app), {"type": "none", "o": "bind", "device": str(self.app)})

    def test_selection_plan_and_no_ambient_storage(self):
        w = plan()["workload"]
        with self.assertRaises(pc.Refused):
            pc.selection(w, self.app, self.managed, None)
        w["storage"] = "existing_directory"
        self.assertEqual(pc.selection(w, self.app, self.managed, None), self.paths)
        w["backup_modes"] = ["native"]
        with self.assertRaises(pc.Refused):
            pc.selection(w, self.app, self.managed, None)
        self.assertEqual(pc.selection(w, self.app, None, None), {"storage": self.app})
        env = dict.fromkeys(pc.IMAGE_VARS, "reviewed:image") | {"RCONFIG_PORTABLE_LAB_APPROVAL": "loopback-only-v1"}
        env.update(dict(zip(pc.STORAGE_VARS.values(), ("/untrusted", "/other"))))
        with patch.dict(os.environ, env, clear=True):
            self.assertTrue(set(pc.STORAGE_VARS.values()).isdisjoint(pc.environment()))
            self.assertEqual(pc.environment(storage=self.paths)[pc.STORAGE_VARS["storage"]], str(self.app))

    def test_overlapping_missing_or_symlink_sources_refused(self):
        nested = self.app / "nested"
        nested.mkdir()
        link = self.root / "link"
        link.symlink_to(self.managed)
        for app, managed, presence in ((self.app, self.app, None), (self.app, nested, None),
                (self.app, self.managed, self.app), (link, None, None),
                (Path("/etc"), None, None), (self.root / "absent", None, None)):
            with self.subTest(app=app, managed=managed), self.assertRaises((pc.Refused, OSError)):
                pc.storage_paths(app, managed, presence)

    def test_nested_mount_refused(self):
        actual = Path.read_text
        def read(p, *args, **kwargs):
            if p == Path("/proc/self/mountinfo"):
                return "1 0 0:1 / " + str(self.app / "nested").replace(" ", r"\040") + " rw - tmpfs tmpfs rw\n"
            return actual(p, *args, **kwargs)
        with patch.object(Path, "read_text", read), self.assertRaises(pc.Refused):
            pc.writable_source(self.app)

    def test_same_path_replaced_refused(self):
        with patch.object(self.stack, "local_docker_root", return_value=self.root / "docker"):
            self.stack.storage_guard()
            self.app.rename(self.root / "previous")
            self.app.mkdir()
            with self.assertRaises(pc.Refused):
                self.stack.storage_guard()

    def test_exact_inspected_volume_and_wrong_binding_refusal(self):
        config = {"volumes": {"storage": {"name": "synthetic_storage"}}}
        row = {"Driver": "local", "Options": pc.driver_options(self.app),
               "Labels": {"com.docker.compose.project": "synthetic", "com.docker.compose.volume": "storage"}}
        with patch.object(self.stack, "storage_guard"), patch.object(self.stack, "foreign_mount_guard"), patch.object(self.stack, "command", return_value=b"synthetic_storage\n"), \
                patch.object(self.stack, "decode", return_value=[row]):
            self.stack.volumes(config, {"storage"})
            for bad in ({}, pc.driver_options(self.managed), {"type":"none", "o":"rbind", "device":str(self.app)}):
                row["Options"] = bad
                with self.assertRaises(pc.Refused):
                    self.stack.volumes(config, {"storage"})

    def test_foreign_volume_alias_refused(self):
        config = {"volumes": {"storage": {"name": "synthetic_storage"}}}
        ours = {"Driver": "local", "Options": pc.driver_options(self.app),
                "Labels": {"com.docker.compose.project": "synthetic", "com.docker.compose.volume": "storage"}}
        foreign = {"Driver": "local", "Options": pc.driver_options(self.managed)}
        with patch.object(self.stack, "storage_guard"), \
                patch.object(self.stack, "command", return_value=b"synthetic_storage\nforeign\n"), \
                patch.object(self.stack, "decode", side_effect=[[ours], [foreign]]), self.assertRaises(pc.Refused):
            self.stack.volumes(config, {"storage"})

    def test_other_container_bind_refused(self):
        with patch.object(self.stack, "command", return_value=b"other\n"), \
                patch.object(self.stack, "decode", return_value=[{"Mounts": [{"Type":"bind","Source":str(self.app)}]}]), \
                self.assertRaises(pc.Refused):
            self.stack.foreign_mount_guard()

    def test_runtime_identity_mismatch_refused(self):
        a = self.app.stat()
        with patch.object(self.stack, "storage_guard"), \
                patch.object(self.stack, "command", return_value=f"{a.st_dev}:{a.st_ino}\n".encode()) as run:
            self.stack.verify_storage_mounts({"horizon": "worker"}, False)
            self.assertIn(pc.STORAGE_TARGET, run.call_args.args[0])
            run.return_value = b"0:0\n"
            with self.assertRaises(pc.Refused):
                self.stack.verify_storage_mounts({"horizon": "worker"}, False)

    def test_fresh_directory_contract(self):
        if os.geteuid() == 0:
            self.managed.chmod(0o755)
            pc.fresh_storage(self.managed)
        else:
            with self.assertRaises(pc.Refused):
                pc.fresh_storage(self.managed)
        (self.managed / "sentinel").write_bytes(b"untouched")
        with self.assertRaises(pc.Refused):
            pc.fresh_storage(self.managed)
        self.assertEqual((self.managed / "sentinel").read_bytes(), b"untouched")

    def test_fresh_project_refusal_no_write(self):
        with patch.object(self.stack, "storage_guard"), patch.object(pc, "fresh_storage"), \
                patch.object(self.stack, "command", return_value=b"existing\n"), \
                patch.object(self.stack, "compose") as compose, self.assertRaises(pc.Refused):
            ps.check(self.stack)
        compose.assert_not_called()


if __name__ == "__main__":
    unittest.main()
