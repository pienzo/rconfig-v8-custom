import hashlib
import io
import json
import subprocess
from pathlib import Path
import tempfile
import tarfile
import unittest
from unittest.mock import patch

import bundle


class BundleTests(unittest.TestCase):
    def manifest(self, portable=False):
        images = {role: {"id": "sha256:" + digit * 64, "tag": bundle.alias(role, "sha256:" + digit * 64)}
                  for role, digit in zip(bundle.PORTABLE_ROLES if portable else bundle.ROLES, "12345")}
        return {"version": 2 if portable else 1,
                "purpose": "portable-release-candidate" if portable else "local-release-candidate", "source_revision": "a" * 40,
                "source_tree": "b" * 40, "platform": "linux/amd64", "images": images}

    def fixture(self, path, manifest, *, extra=(), omit=None):
        for name in bundle.FILES:
            if name == "source.tar.gz":
                continue
            value = (json.dumps(manifest).encode("ascii") if name == "manifest.json"
                     else bundle.images_env(manifest["images"]) if name == "images.env"
                     else b"synthetic archive or helper")
            (path / name).write_bytes(value)
        with tarfile.open(path / "source.tar.gz", "w:gz", format=tarfile.PAX_FORMAT,
                          pax_headers={"comment": manifest["source_revision"]}) as archive:
            required = bundle.PORTABLE_SOURCE_FILES if manifest["version"] == 2 else bundle.SOURCE_FILES
            for name in required:
                if name == omit:
                    continue
                contents = (path / "bundle.py").read_bytes() if name == "docker/production/bundle.py" else b"fixture"
                member = tarfile.TarInfo(name)
                member.size = len(contents)
                archive.addfile(member, io.BytesIO(contents))
            for member in extra:
                archive.addfile(member, io.BytesIO(b"x" * member.size) if member.isfile() else None)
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


    def infos(self, manifest):
        base = ["sha256:" + "1" * 64]
        return {
            role: {"Id": entry["id"], "Os": "linux", "Architecture": "amd64",
                   "RootFS": {"Layers": base + ["sha256:" + "2" * 64] if role == "init" else base},
                   "Config": {"Labels": {"org.opencontainers.image.revision": manifest["source_revision"],
                                         "org.rconfig.custom.base-image-id": manifest["images"]["app"]["id"]}}}
            for role, entry in manifest["images"].items()
        }

    def test_portable_exact_inventory_and_environment(self):
        manifest = self.manifest(portable=True)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            expected = self.fixture(path, manifest)
            self.assertEqual(bundle.verify(path, expected), manifest)
            self.assertEqual(set(line.split("=")[0] for line in (path / "images.env").read_text().splitlines()),
                             {"RCONFIG_APP_IMAGE", "RCONFIG_DB_IMAGE", "RCONFIG_REDIS_IMAGE",
                              "RCONFIG_INIT_IMAGE", "RCONFIG_SFTP_IMAGE"})
            manifest["images"].pop("sftp")
            with self.assertRaises(bundle.Refused):
                bundle.validate_manifest(manifest)

    def test_portable_manifest_refuses_mixed_version_purpose(self):
        for version, purpose in ((1, "portable-release-candidate"), (2, "local-release-candidate")):
            manifest = self.manifest(portable=True)
            manifest.update(version=version, purpose=purpose)
            with self.assertRaises(bundle.Refused):
                bundle.validate_manifest(manifest)

    def test_portable_requires_all_overlays(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            expected = self.fixture(path, self.manifest(portable=True), omit="compose.portable-managed-ingress.yaml")
            with self.assertRaises(bundle.Refused):
                bundle.verify(path, expected)

    def test_portable_revision_and_ancestry(self):
        manifest = self.manifest(portable=True)
        bundle.check_images(manifest, self.infos(manifest))
        for role, change in (
                ("sftp", {"Config": {"Labels": {"org.opencontainers.image.revision": "c" * 40}}}),
                ("init", {"Config": {"Labels": {"org.opencontainers.image.revision": manifest["source_revision"],
                                               "org.rconfig.custom.base-image-id": "sha256:" + "b" * 64}}}),
                ("init", {"RootFS": {"Layers": ["sha256:" + "9" * 64, "sha256:" + "2" * 64]}})):
            with self.subTest(role=role, change=change):
                infos = self.infos(manifest)
                infos[role].update(change)
                with self.assertRaises(bundle.Refused):
                    bundle.check_images(manifest, infos)

    def test_portable_prepare_new_only_and_legacy_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            path, dest = parent / "bundle", parent / "deployment"
            path.mkdir()
            manifest = self.manifest(portable=True)
            expected = self.fixture(path, manifest)
            with patch.object(bundle, "check_local") as check:
                bundle.prepare(path, bundle.verify(path, expected), dest)
                check.assert_called_once_with(manifest)
                self.assertEqual((dest / "images.env").read_bytes(), bundle.images_env(manifest["images"]))
                self.assertEqual((dest / "compose.portable.yaml").read_bytes(), b"fixture")
                self.assertEqual(dest.stat().st_mode & 0o777, 0o700)
                with self.assertRaises(FileExistsError):
                    bundle.prepare(path, manifest, dest)
                with self.assertRaises(bundle.Refused):
                    bundle.prepare(path, self.manifest(), parent / "legacy")
                self.assertFalse((parent / "legacy").exists())

    def test_unsafe_archive_members_refused_before_preparation(self):
        for name, kind in (("../outside", tarfile.REGTYPE), ("/absolute", tarfile.REGTYPE),
                           ("images.env", tarfile.REGTYPE), ("compose.portable.yaml", tarfile.REGTYPE),
                           ("link", tarfile.SYMTYPE), ("hard", tarfile.LNKTYPE),
                           ("pipe", tarfile.FIFOTYPE), ("Dockerfile/child", tarfile.REGTYPE)):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                parent = Path(directory)
                path = parent / "bundle"
                path.mkdir()
                member = tarfile.TarInfo(name)
                member.type = kind
                if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                    member.linkname = "Dockerfile"
                expected = self.fixture(path, self.manifest(portable=True), extra=[member])
                with self.assertRaises(bundle.Refused):
                    bundle.verify(path, expected)
                self.assertFalse((parent / "deployment").exists())

    def test_actual_git_archive_portable_prepare(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            path, src, dest = parent / "bundle", parent / "source", parent / "deployment"
            path.mkdir()
            src.mkdir()
            manifest = self.manifest(portable=True)
            self.fixture(path, manifest)
            for name in bundle.PORTABLE_SOURCE_FILES:
                target = src / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes((path / "bundle.py").read_bytes()
                                   if name == "docker/production/bundle.py" else b"fixture")
            def git(*args):
                return subprocess.check_output(["git", "-C", str(src), *args], stderr=subprocess.DEVNULL)
            git("init", "-q")
            git("add", ".")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
            manifest["source_revision"] = git("rev-parse", "HEAD").decode().strip()
            manifest["source_tree"] = git("rev-parse", "HEAD^{tree}").decode().strip()
            (path / "manifest.json").write_text(json.dumps(manifest))
            (path / "source.tar.gz").write_bytes(git("archive", "--format=tar.gz", "HEAD"))
            with patch.object(bundle, "check_local"):
                bundle.prepare(path, bundle.verify(path, self.seal(path)), dest)
            self.assertEqual((dest / "compose.portable.yaml").read_bytes(), b"fixture")
            self.assertEqual((dest / "images.env").read_bytes(), bundle.images_env(manifest["images"]))

    def test_portable_prepare_checks_images_before_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            path = parent / "bundle"
            path.mkdir()
            manifest = self.manifest(portable=True)
            self.fixture(path, manifest)
            with patch.object(bundle, "check_local", side_effect=bundle.Refused("missing")):
                with self.assertRaises(bundle.Refused):
                    bundle.prepare(path, manifest, parent / "deployment")
            self.assertFalse((parent / "deployment").exists())


if __name__ == "__main__":
    unittest.main()
