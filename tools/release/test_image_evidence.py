import hashlib
import io
import json
from pathlib import Path
import tempfile
import tarfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import image_evidence as evidence


def image_fixture(path, role, *, architecture="amd64", extra=False):
    config = json.dumps({"architecture": architecture, "os": "linux", "role": role}).encode()
    image_id = "sha256:" + hashlib.sha256(config).hexdigest()
    entry = {"id": image_id, "tag": evidence.bundle.alias(role, image_id)}
    name = "blobs/sha256/" + image_id[7:]
    manifest = [{"RepoTags": [entry["tag"]], "Config": name, "Layers": []}]
    if extra:
        manifest *= 2
    with tarfile.open(path, "w") as archive:
        for member, value in (("manifest.json", json.dumps(manifest).encode()), (name, config)):
            info = tarfile.TarInfo(member)
            info.size = len(value)
            archive.addfile(info, io.BytesIO(value))
    return entry


def oci_fixture(path, *, indexed=True, fault=None):
    """Model the containerd export: wrapper index, target, amd64 manifest,
    attestation, and a Docker manifest used by archive scanners."""
    members = {}

    def blob(raw, media):
        digest = evidence.sha256(raw)
        name = "blobs/sha256/" + digest[7:]
        members[name] = raw
        return {"digest": digest, "size": len(raw), "mediaType": media}, name

    def document(data, media):
        return blob(json.dumps(data).encode(), media)

    config, config_name = document({"architecture": "amd64", "os": "linux"},
                                    "application/vnd.oci.image.config.v1+json")
    layer, layer_name = blob(b"synthetic compressed layer", "application/vnd.oci.image.layer.v1.tar+gzip")
    manifest, manifest_name = document({"schemaVersion": 2, "config": config, "layers": [layer]},
                                       evidence.OCI_MANIFEST_TYPES[0])
    target = manifest
    if indexed:
        attestation, _ = document({"schemaVersion": 2, "config": {}, "layers": []},
                                  evidence.OCI_MANIFEST_TYPES[0])
        amd64 = {"os": "linux", "architecture": "amd64"}
        children = [{**manifest, "platform": amd64},
                    {**attestation, "platform": {"os": "unknown", "architecture": "unknown"}}]
        if fault == "ambiguous":
            other, _ = document({"schemaVersion": 2, "config": config, "layers": []},
                                evidence.OCI_MANIFEST_TYPES[0])
            children.append({**other, "platform": amd64})
        if fault == "wrong-platform":
            children[0]["platform"] = {"os": "linux", "architecture": "arm64"}
        target, _ = document({"schemaVersion": 2, "manifests": children}, evidence.OCI_INDEX_TYPES[0])
    entry = {"id": target["digest"], "tag": evidence.bundle.alias("app", target["digest"])}
    wrapper = {"schemaVersion": 2, "manifests": [target]}
    if fault == "wrong-root":
        wrapper["manifests"] = [manifest]
    if fault == "wrong-size":
        wrapper["manifests"] = [{**target, "size": target["size"] + 1}]
    if fault == "tampered-manifest":
        members[manifest_name] += b" "
    if fault == "unbound-config":
        _, config_name = document({"architecture": "amd64", "os": "linux", "other": True},
                                  "application/vnd.oci.image.config.v1+json")
    if fault == "tampered-layer":
        members[layer_name] = b"X" * layer["size"]
    if fault == "unbound-layer":
        _, layer_name = blob(b"different compressed layer", "application/vnd.oci.image.layer.v1.tar+gzip")
    members["index.json"] = json.dumps(wrapper).encode()
    members["manifest.json"] = json.dumps([{"RepoTags": [entry["tag"]], "Config": config_name,
                                           "Layers": [layer_name]}]).encode()
    with tarfile.open(path, "w") as archive:
        for name, value in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(value)
            archive.addfile(info, io.BytesIO(value))
    return entry, config["digest"], manifest["digest"]


def report_for(entry, config_digest=None):
    return {"ArtifactType": "container_image", "Metadata": {"ImageID": config_digest or entry["id"],
            "OS": {"Family": "debian", "Name": "12"}},
            "Results": [{"Class": "os-pkgs", "Packages": [{"Name": "libc6"}],
                         "Vulnerabilities": [{"Severity": "HIGH"}, {"Severity": "LOW"}]},
                        {"Class": "lang-pkgs", "Packages": [{"Name": "fixture"}], "Licenses": []}]}


class ImageEvidenceTests(unittest.TestCase):
    def test_exact_saved_config_and_repo_tag(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "image.tar"
            entry = image_fixture(path, "app")
            evidence.verify_saved_image(path, entry)
            for incorrect in ({**entry, "id": "sha256:" + "f" * 64}, {**entry, "tag": "wrong:tag"}):
                with self.assertRaises(evidence.bundle.Refused):
                    evidence.verify_saved_image(path, incorrect)
            entry = image_fixture(path, "app", architecture="arm64")
            with self.assertRaises(evidence.bundle.Refused):
                evidence.verify_saved_image(path, entry)
            entry = image_fixture(path, "app", extra=True)
            with self.assertRaises(evidence.bundle.Refused):
                evidence.verify_saved_image(path, entry)

    def test_oci_index_and_direct_manifest_bind_exact_config_and_layers(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "image.tar"
            for indexed in (True, False):
                entry, config, manifest = oci_fixture(path, indexed=indexed)
                self.assertNotEqual(entry["id"], config)
                self.assertEqual(evidence.verify_saved_image(path, entry),
                                 {"identity_kind": "oci-index" if indexed else "oci-manifest",
                                  "config_digest": config, "manifest_digest": manifest})
                self.assertEqual(evidence.summarize(report_for(entry, config), config)["package_entries"], 2)
                with self.assertRaises(evidence.bundle.Refused):
                    evidence.summarize(report_for(entry), config)

    def test_oci_identity_refuses_tampering_and_ambiguous_platform(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "image.tar"
            for fault in ("wrong-root", "wrong-size", "tampered-manifest", "unbound-config",
                          "tampered-layer", "unbound-layer", "ambiguous", "wrong-platform"):
                with self.subTest(fault=fault):
                    entry, _, _ = oci_fixture(path, fault=fault)
                    with self.assertRaises(evidence.bundle.Refused):
                        evidence.verify_saved_image(path, entry)

    def test_report_counts_and_refusals(self):
        entry = {"id": "sha256:" + "a" * 64}
        report = report_for(entry)
        summary = evidence.summarize(report, entry["id"])
        self.assertEqual(summary["package_entries"], 2)
        self.assertEqual(summary["os_package_entries"], 1)
        self.assertEqual(summary["vulnerability_findings"]["HIGH"], 1)
        self.assertEqual(summary["vulnerability_findings"]["LOW"], 1)
        for incomplete in ({**report, "ArtifactType": "filesystem"}, {**report, "Results": []},
                           {**report, "Results": [{"Class": "lang-pkgs", "Packages": [{}]}]},
                           {**report, "Metadata": {"ImageID": "wrong", "OS": {"Family": "debian"}}}):
            with self.assertRaises(evidence.bundle.Refused):
                evidence.summarize(incomplete, entry["id"])

    def test_preflight_has_no_output_or_scanner_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            scanner = root / "trivy"
            scanner.write_text("synthetic tool")
            scanner.chmod(0o700)
            source = root / "bundle"
            source.mkdir()
            entries = {role: image_fixture(root / (role + ".tar"), role)
                       for role in evidence.bundle.PORTABLE_ROLES}
            manifest = {"version": 2, "images": entries}
            args = SimpleNamespace(bundle=source, destination=root / "reports",
                                   trivy=scanner, trivy_sha256=evidence.bundle.digest(scanner),
                                   expected_sums_sha256="b" * 64)
            with patch.object(evidence.bundle, "verify", return_value=manifest), \
                    patch.object(evidence.bundle, "check_local"), \
                    patch.object(evidence.bundle, "image_inspect", return_value={"Size": 10}), \
                    patch.object(evidence.shutil, "disk_usage", return_value=SimpleNamespace(free=20 * 1024**3)), \
                    patch.object(evidence, "run_checked") as command:
                self.assertEqual(evidence.preflight(args), manifest)
                self.assertFalse(args.destination.exists())
                command.assert_not_called()
                args.trivy_sha256 = "f" * 64
                with self.assertRaises(evidence.bundle.Refused):
                    evidence.preflight(args)
                args.trivy_sha256 = evidence.bundle.digest(scanner)
                args.destination.symlink_to(root / "absent")
                with self.assertRaises(evidence.bundle.Refused):
                    evidence.preflight(args)
                self.assertFalse((root / "absent").exists())

    def test_all_five_reports_and_fail_closed_on_mismatched_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scanner = root / "trivy"
            scanner.write_text("synthetic tool")
            inputs = root / "inputs"
            inputs.mkdir()
            entries = {role: image_fixture(inputs / (role + ".tar"), role)
                       for role in evidence.bundle.PORTABLE_ROLES}
            entries["app"], app_config, app_manifest = oci_fixture(inputs / "app.tar")
            tags = {entry["tag"]: role for role, entry in entries.items()}
            manifest = {"source_revision": "a" * 40, "source_tree": "b" * 40, "images": entries}
            args = SimpleNamespace(destination=root / "reports", trivy=scanner,
                                   trivy_sha256=evidence.bundle.digest(scanner), expected_sums_sha256="c" * 64)
            current = None
            mismatch = False

            def fake_run(command, *, env=None, stdout=None, stderr=None, cwd=None, timeout=1200):
                nonlocal current
                if "--version" in command:
                    stdout.write(b"synthetic scanner version\n")
                elif "--download-db-only" in command:
                    db = cwd / "cache/db"
                    db.mkdir(parents=True)
                    (db / "trivy.db").write_bytes(b"synthetic database")
                    (db / "metadata.json").write_text("{}")
                elif command[:3] == ["docker", "image", "save"]:
                    current = tags[command[-1]]
                    role = "db" if mismatch and current == "app" else current
                    stdout.write((inputs / (role + ".tar")).read_bytes())
                elif "--input" in command:
                    self.assertIn("--list-all-pkgs", command)
                    self.assertIn("--skip-db-update", command)
                    self.assertIn("--offline-scan", command)
                    self.assertIn("--license-full", command)
                    stdout.write(json.dumps(report_for(entries[current],
                                                       app_config if current == "app" else None)).encode())
                else:
                    self.fail("unexpected command")

            with patch.object(evidence.bundle, "check_local"), patch.object(evidence, "run_checked", fake_run):
                evidence.collect(args, manifest)
                summary = json.loads((args.destination / "summary.json").read_text())
                self.assertEqual(set(summary["images"]), set(entries))
                self.assertEqual(summary["release_approval"], "not_granted")
                self.assertEqual(summary["collector_sha256"], evidence.bundle.digest(Path(evidence.__file__)))
                self.assertEqual(summary["images"]["app"]["config_digest"], app_config)
                self.assertEqual(summary["images"]["app"]["manifest_digest"], app_manifest)
                self.assertEqual(summary["images"]["app"]["identity_kind"], "oci-index")
                for role, info in summary["images"].items():
                    self.assertEqual(info["id"], entries[role]["id"])
                    self.assertEqual(info["report_sha256"], evidence.bundle.digest(args.destination / (role + ".json")))
                for line in (args.destination / "SHA256SUMS").read_text().splitlines():
                    digest, name = line.split("  ")
                    self.assertEqual(digest, evidence.bundle.digest(args.destination / name))
                self.assertFalse(any(args.destination.glob("image-evidence-*")))
                args.destination = root / "failed-reports"
                mismatch = True
                with self.assertRaises(evidence.bundle.Refused):
                    evidence.collect(args, manifest)
                self.assertFalse((args.destination / "SHA256SUMS").exists())
                self.assertFalse((args.destination / "summary.json").exists())


if __name__ == "__main__":
    unittest.main()
