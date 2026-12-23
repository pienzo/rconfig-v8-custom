import hashlib
import io
import json
from pathlib import Path
import tempfile
import tarfile
import unittest
from unittest.mock import patch

import bundle


class BundleTests(unittest.TestCase):
    def manifest(self):
        images = {role: {"id": "sha256:" + digit * 64, "tag": bundle.alias(role, "sha256:" + digit * 64)}
                  for role, digit in zip(bundle.ROLES, "123")}
        return {"version": 1, "purpose": "local-release-candidate", "source_revision": "a" * 40,
                "source_tree": "b" * 40, "platform": "linux/amd64", "images": images}

    def fixture(self, path, manifest):
        for name in bundle.FILES:
            if name == "source.tar.gz":
                continue
            value = (json.dumps(manifest).encode("ascii") if name == "manifest.json"
                     else bundle.images_env(manifest["images"]) if name == "images.env"
                     else b"synthetic archive or helper")
            (path / name).write_bytes(value)
        with tarfile.open(path / "source.tar.gz", "w:gz", format=tarfile.PAX_FORMAT,
                          pax_headers={"comment": manifest["source_revision"]}) as archive:
            for name in bundle.SOURCE_FILES:
                contents = (path / "bundle.py").read_bytes() if name == "docker/production/bundle.py" else b"fixture"
                member = tarfile.TarInfo(name)
                member.size = len(contents)
                archive.addfile(member, io.BytesIO(contents))
        return self.seal(path)

    def seal(self, path):
        data = "".join(f"{bundle.digest(path / name)}  {name}\n" for name in bundle.FILES).encode()
        (path / "SHA256SUMS").write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def test_exact_inventory_and_tamper(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            manifest = self.manifest()
            expected = self.fixture(path, manifest)
            self.assertEqual(bundle.verify(path, expected), manifest)
            with self.assertRaises(bundle.Refused):
                bundle.verify(path, "0" * 64)
            (path / "images.env").write_bytes(b"RCONFIG_APP_IMAGE=unexpected:latest\n")
            with self.assertRaises(bundle.Refused):
                bundle.verify(path, expected)
            with self.assertRaises(bundle.Refused):
                bundle.verify(path, self.seal(path))

    def test_missing_and_symlink_refusal(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            expected = self.fixture(path, self.manifest())
            (path / "images.tar.gz").unlink()
            with self.assertRaises(bundle.Refused):
                bundle.verify(path, expected)
            (path / "images.tar.gz").symlink_to(path / "source.tar.gz")
            with self.assertRaises(bundle.Refused):
                bundle.verify(path, expected)

    def test_source_revision_and_helper_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            manifest = self.manifest()
            self.fixture(path, manifest)
            manifest["source_revision"] = "c" * 40
            (path / "manifest.json").write_text(json.dumps(manifest))
            with self.assertRaises(bundle.Refused):
                bundle.verify(path, self.seal(path))
            manifest["source_revision"] = "a" * 40
            (path / "manifest.json").write_text(json.dumps(manifest))
            (path / "bundle.py").write_bytes(b"other helper")
            with self.assertRaises(bundle.Refused):
                bundle.verify(path, self.seal(path))

    def test_bad_image_manifest(self):
        for mutation in ("tag", "platform", "id"):
            with self.subTest(mutation=mutation):
                manifest = self.manifest()
                if mutation == "tag":
                    manifest["images"]["app"]["tag"] = "mariadb:latest"
                elif mutation == "platform":
                    manifest["platform"] = "linux/arm64"
                else:
                    manifest["images"]["app"]["id"] = "sha256:" + "F" * 64
                with self.assertRaises(bundle.Refused):
                    bundle.validate_manifest(manifest)

    def test_alias_collision_and_missing_image(self):
        manifest = self.manifest()
        with patch.object(bundle, "image_inspect", return_value={"Id": "sha256:" + "f" * 64,
                                                               "Os": "linux", "Architecture": "amd64"}):
            with self.assertRaises(bundle.Refused):
                bundle.check_local(manifest, allow_missing=True)
        with patch.object(bundle, "image_inspect", return_value=None):
            bundle.check_local(manifest, allow_missing=True)
            with self.assertRaises(bundle.Refused):
                bundle.check_local(manifest)

    def test_revision_and_architecture_gate(self):
        manifest = self.manifest()
        image_id = manifest["images"]["app"]["id"]
        revision = manifest["source_revision"]
        info = {"Id": image_id, "Os": "linux", "Architecture": "amd64",
                "Config": {"Labels": {"org.opencontainers.image.revision": revision}}}
        bundle.check_image(info, image_id, revision)
        with self.assertRaises(bundle.Refused):
            bundle.check_image(info, image_id, "b" * 40)
        with self.assertRaises(bundle.Refused):
            bundle.check_image({**info, "Architecture": "arm64"}, image_id, revision)


if __name__ == "__main__":
    unittest.main()
