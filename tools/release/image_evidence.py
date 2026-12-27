#!/usr/bin/env python3
"""Collect candidate image inventory/advisory evidence; not release approval."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "docker/production"))
import bundle


def tar_member(archive, name):
    bundle.require(type(name) is str, "invalid image archive member name")
    path = PurePosixPath(name)
    bundle.require(not path.is_absolute() and ".." not in path.parts, "unsafe image archive member")
    members = [member for member in archive.getmembers() if member.name == name]
    bundle.require(len(members) == 1 and members[0].isfile()
                   and members[0].size > 0, "invalid image archive member")
    return members[0]


def read_tar_member(archive, name, limit):
    member = tar_member(archive, name)
    bundle.require(member.size <= limit, "oversized image archive member")
    with archive.extractfile(member) as stream:
        return stream.read(limit + 1)


def sha256(raw):
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def descriptor_digest(descriptor):
    bundle.require(type(descriptor) is dict, "invalid OCI descriptor")
    digest = descriptor.get("digest")
    bundle.require(type(digest) is str and digest.startswith("sha256:")
                   and bundle.SHA.fullmatch(digest[7:])
                   and type(descriptor.get("size")) is int and descriptor["size"] > 0,
                   "invalid OCI descriptor identity")
    return digest


OCI_INDEX_TYPES = ("application/vnd.oci.image.index.v1+json",
                   "application/vnd.docker.distribution.manifest.list.v2+json")
OCI_MANIFEST_TYPES = ("application/vnd.oci.image.manifest.v1+json",
                      "application/vnd.docker.distribution.manifest.v2+json")


def verify_oci_identity(archive, saved, image_id, config):
    # containerd-backed Docker identifies the image by its target manifest or
    # index, not by the config. The export's index.json is only a wrapper.
    # Bind the actual target to the exact ID, then bind the Docker archive
    # consumed by Trivy to its unique Linux/amd64 image manifest.
    index = json.loads(read_tar_member(archive, "index.json", 1024 * 1024))
    bundle.require(type(index) is dict and index.get("schemaVersion") == 2
                   and type(index.get("manifests")) is list, "invalid OCI export index")
    roots = [desc for desc in index["manifests"] if descriptor_digest(desc) == image_id]
    bundle.require(len(roots) == 1, "saved OCI target digest mismatch")
    candidates = []
    seen = set()

    def visit(desc, depth):
        digest = descriptor_digest(desc)
        bundle.require(depth <= 8 and len(seen) < 128 and digest not in seen,
                       "ambiguous or excessive OCI descriptor graph")
        seen.add(digest)
        platform = desc.get("platform")
        if platform is not None:
            bundle.require(type(platform) is dict and type(platform.get("os")) is str
                           and type(platform.get("architecture")) is str,
                           "invalid OCI platform descriptor")
            if (platform["os"], platform["architecture"]) != ("linux", "amd64"):
                return
        raw = read_tar_member(archive, "blobs/sha256/" + digest[7:], 16 * 1024 * 1024)
        bundle.require(len(raw) == desc["size"] and sha256(raw) == digest,
                       "saved OCI descriptor content mismatch")
        obj = json.loads(raw)
        media = desc.get("mediaType")
        bundle.require(type(obj) is dict and obj.get("schemaVersion") == 2
                       and obj.get("mediaType", media) == media, "invalid OCI descriptor document")
        if media in OCI_INDEX_TYPES:
            bundle.require(type(obj.get("manifests")) is list and 0 < len(obj["manifests"]) <= 128,
                           "invalid OCI child descriptors")
            for child in obj["manifests"]:
                visit(child, depth + 1)
        else:
            bundle.require(media in OCI_MANIFEST_TYPES, "unsupported OCI descriptor type")
            candidates.append((digest, obj))

    visit(roots[0], 0)
    bundle.require(len(candidates) == 1, "missing or ambiguous Linux/amd64 OCI manifest")
    manifest_digest, manifest = candidates[0]
    config_digest = descriptor_digest(manifest.get("config"))
    bundle.require(config_digest == sha256(config) and manifest["config"]["size"] == len(config),
                   "saved OCI config digest mismatch")
    layers = manifest.get("layers")
    names = saved.get("Layers")
    bundle.require(type(layers) is list and type(names) is list and len(layers) == len(names),
                   "saved OCI layer list mismatch")
    # Trivy reads the Docker manifest's layer paths. Hash the bytes at those
    # very paths, not just the OCI manifest's metadata or filenames.
    for desc, name in zip(layers, names):
        expected = descriptor_digest(desc)
        member = tar_member(archive, name)
        bundle.require(member.size == desc["size"], "saved OCI layer size mismatch")
        with archive.extractfile(member) as stream:
            actual = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
        bundle.require(actual == expected, "saved OCI layer digest mismatch")
    return {"identity_kind": "oci-index" if roots[0].get("mediaType") in OCI_INDEX_TYPES else "oci-manifest",
            "manifest_digest": manifest_digest, "config_digest": config_digest}


def verify_saved_image(path, entry):
    # A Docker save made from a single alias must have one manifest entry.
    with tarfile.open(bundle.regular(path), "r:") as archive:
        manifest = json.loads(read_tar_member(archive, "manifest.json", 1024 * 1024))
        bundle.require(type(manifest) is list and len(manifest) == 1
                       and type(manifest[0]) is dict
                       and manifest[0].get("RepoTags") == [entry["tag"]], "unexpected saved image manifest")
        config = read_tar_member(archive, manifest[0]["Config"], 16 * 1024 * 1024)
        info = json.loads(config)
        bundle.require(type(info) is dict and info.get("os") == "linux" and info.get("architecture") == "amd64",
                       "saved image platform mismatch")
        config_digest = sha256(config)
        if config_digest == entry["id"]:
            # Classic Docker image identity remains the exact config digest.
            return {"identity_kind": "config", "config_digest": config_digest}
        return verify_oci_identity(archive, manifest[0], entry["id"], config)


def summarize(report, expected):
    bundle.require(type(report) is dict and report.get("ArtifactType") == "container_image",
                   "invalid scanner report type")
    meta = report.get("Metadata")
    bundle.require(type(meta) is dict and type(meta.get("OS")) is dict
                   and bool(meta["OS"].get("Family")), "missing OS inventory")
    # Trivy archive ImageID comes from Image.ConfigName(), not the OCI target
    # digest. The archive's exact config is already bound to the candidate ID.
    # A conflicting reported identity must never be accepted.
    bundle.require(not meta.get("ImageID") or meta["ImageID"] == expected, "scanner image identity mismatch")
    results = report.get("Results")
    bundle.require(type(results) is list and results, "missing scanner results")
    severities = dict.fromkeys(("UNKNOWN", "LOW", "MEDIUM", "HIGH", "CRITICAL"), 0)
    packages = os_packages = licenses = 0
    for result in results:
        bundle.require(type(result) is dict, "invalid scanner result")
        pkgs = result.get("Packages") or []
        vulns = result.get("Vulnerabilities") or []
        findings = result.get("Licenses") or []
        bundle.require(all(type(value) is list for value in (pkgs, vulns, findings)),
                       "invalid scanner inventory fields")
        packages += len(pkgs)
        if result.get("Class") == "os-pkgs":
            os_packages += len(pkgs)
        licenses += len(findings)
        for finding in vulns:
            severity = str(finding.get("Severity", "UNKNOWN")).upper()
            severities[severity if severity in severities else "UNKNOWN"] += 1
    bundle.require(os_packages > 0, "missing installed OS package inventory")
    return {"os_family": meta["OS"]["Family"], "os_version": meta["OS"].get("Name"),
            "package_entries": packages, "os_package_entries": os_packages,
            "license_findings": licenses, "vulnerability_findings": severities}


def scanner_command(scanner, work):
    # Do not let ambient Trivy configuration, ignore lists or credentials
    # select an unexpected scanner policy. DB download uses official defaults.
    env = {key: value for key, value in os.environ.items() if not key.startswith("TRIVY_")}
    env["HOME"] = str(work)
    env["DOCKER_CONFIG"] = str(work / "docker-config")
    env.pop("DOCKER_AUTH_CONFIG", None)
    env.pop("DOCKER_HOST", None)
    config = work / "config.yaml"
    config.write_text("{}\n")
    ignore = work / "ignore"
    ignore.write_text("")
    args = [str(scanner), "--config", str(config), "--cache-dir", str(work / "cache"),
            "--timeout", "15m", "image"]
    return args, env, ignore


def preflight(args):
    bundle.require(args.bundle.resolve() == args.bundle.absolute()
                   and args.destination.parent.resolve() == args.destination.parent.absolute(),
                   "symlinked or noncanonical paths")
    manifest = bundle.verify(args.bundle, args.expected_sums_sha256)
    bundle.require(manifest["version"] == 2, "five-image portable candidate required")
    bundle.check_local(manifest)
    bundle.require(args.trivy.is_absolute() and args.trivy.resolve() == args.trivy
                   and stat.S_ISREG(bundle.regular(args.trivy).stat().st_mode)
                   and os.access(args.trivy, os.X_OK)
                   and bundle.SHA.fullmatch(args.trivy_sha256)
                   and bundle.digest(args.trivy) == args.trivy_sha256, "scanner identity mismatch")
    bundle.require(args.destination.parent.is_dir() and not args.destination.exists()
                   and not args.destination.is_symlink()
                   and args.destination.resolve().is_relative_to(args.destination.parent.resolve())
                   and not args.destination.resolve().is_relative_to(args.bundle.resolve()),
                   "destination must be new and outside bundle")
    largest = max(int(bundle.image_inspect(entry["tag"])["Size"]) for entry in manifest["images"].values())
    bundle.require(largest > 0 and shutil.disk_usage(args.destination.parent).free >= largest * 2 + 3 * 1024**3,
                   "insufficient working space")
    return manifest


def run_checked(command, *, env=None, stdout=None, stderr=None, cwd=None, timeout=1200):
    return subprocess.run(command, env=env, stdout=stdout or subprocess.DEVNULL,
                          stderr=stderr or subprocess.DEVNULL, cwd=cwd, timeout=timeout, check=True)


def collect(args, manifest):
    args.destination.mkdir(mode=0o700)
    summary = {"schema": 1, "source_revision": manifest["source_revision"],
               "source_tree": manifest["source_tree"], "bundle_checksums_sha256": args.expected_sums_sha256,
               "collector_sha256": bundle.digest(Path(__file__).resolve()),
               "bundle_helper_sha256": bundle.digest(Path(bundle.__file__).resolve()),
               "started_utc": datetime.now(timezone.utc).isoformat(), "scanner_sha256": args.trivy_sha256,
               "images": {}, "release_approval": "not_granted"}
    with tempfile.TemporaryDirectory(prefix="image-evidence-", dir=args.destination) as directory:
        work = Path(directory)
        command, env, ignore = scanner_command(args.trivy, work)
        with (args.destination / "scanner-version.txt").open("xb") as out, (args.destination / "database.log").open("xb") as log:
            run_checked([str(args.trivy), "--version"], env=env, stdout=out, stderr=log, cwd=work, timeout=30)
            print("G1_ADVISORY_DATABASE_DOWNLOAD", flush=True)
            run_checked(command + ["--download-db-only", "--no-progress"], env=env, stderr=log, cwd=work)
        database = work / "cache/db/trivy.db"
        db_metadata = work / "cache/db/metadata.json"
        summary["database_sha256"] = bundle.digest(database)
        bundle.write_new(args.destination / "database-metadata.json", bundle.small(db_metadata))
        for role in bundle.PORTABLE_ROLES:
            entry = manifest["images"][role]
            bundle.check_local(manifest)
            saved = work / "image.tar"
            try:
                print(f"{role}: SCAN_START", flush=True)
                with (args.destination / (role + ".log")).open("xb") as log:
                    with saved.open("xb") as out:
                        run_checked(["docker", "image", "save", entry["tag"]], stdout=out, stderr=log)
                    identity = verify_saved_image(saved, entry)
                    report_path = args.destination / (role + ".json")
                    with report_path.open("xb") as out:
                        run_checked(command + ["--input", str(saved), "--format", "json",
                                    "--scanners", "vuln,license", "--list-all-pkgs", "--license-full",
                                    "--severity", "UNKNOWN,LOW,MEDIUM,HIGH,CRITICAL", "--ignorefile", str(ignore),
                                    "--exit-code", "0", "--skip-db-update", "--skip-java-db-update",
                                    "--offline-scan", "--no-progress"], env=env, stdout=out, stderr=log, cwd=work)
                with bundle.regular(report_path).open("rb") as stream:
                    stats = summarize(json.load(stream), identity["config_digest"])
                summary["images"][role] = {"id": entry["id"], "tag": entry["tag"],
                                           **identity, "report_sha256": bundle.digest(report_path), **stats}
                print(f"{role}: INVENTORY_COLLECTED", flush=True)
            finally:
                saved.unlink(missing_ok=True)
        bundle.require(bundle.digest(database) == summary["database_sha256"]
                       and bundle.digest(db_metadata) == bundle.digest(args.destination / "database-metadata.json"),
                       "advisory database changed during scan")
    bundle.check_local(manifest)
    bundle.require(bundle.digest(args.trivy) == args.trivy_sha256, "scanner identity changed")
    bundle.require(bundle.digest(Path(__file__).resolve()) == summary["collector_sha256"]
                   and bundle.digest(Path(bundle.__file__).resolve()) == summary["bundle_helper_sha256"],
                   "collector identity changed")
    summary["finished_utc"] = datetime.now(timezone.utc).isoformat()
    bundle.write_new(args.destination / "summary.json", (json.dumps(summary, indent=2, sort_keys=True) + "\n").encode())
    files = ("scanner-version.txt", "database-metadata.json", "database.log",
             *(role + ".json" for role in bundle.PORTABLE_ROLES),
             *(role + ".log" for role in bundle.PORTABLE_ROLES), "summary.json")
    bundle.write_new(args.destination / "SHA256SUMS",
                     "".join(f"{bundle.digest(args.destination / name)}  {name}\n" for name in files).encode())
    # This marker certifies collection/identity only, not a vulnerability pass.
    print("G1_IMAGE_EVIDENCE_COLLECTED (REVIEW_REQUIRED; NOT RELEASE APPROVAL)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--expected-sums-sha256", required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--trivy", type=Path, required=True)
    parser.add_argument("--trivy-sha256", required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true")
    action.add_argument("--collect", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        # Absolute paths keep subprocess cwd changes independent of input.
        bundle.require(args.bundle.is_absolute() and args.destination.is_absolute(), "absolute paths required")
        manifest = preflight(args)
        if args.check:
            print("G1_IMAGE_EVIDENCE_CHECK=PASS (no changes)")
        else:
            collect(args, manifest)
    except (bundle.Refused, OSError, ValueError, TypeError, KeyError, tarfile.TarError,
            subprocess.SubprocessError) as exc:
        print("image evidence refused: " + (str(exc) if isinstance(exc, bundle.Refused) else "operation failed"),
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
