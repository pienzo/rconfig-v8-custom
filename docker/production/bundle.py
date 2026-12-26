#!/usr/bin/env python3
"""Build/check/import/prepare a local amd64 candidate. No registry or services."""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile

ROLES = ("app", "db", "redis")  # legacy v1
PORTABLE_ROLES = ROLES + ("init", "sftp")
FILES = ("bundle.py", "images.env", "images.tar.gz", "manifest.json", "source.tar.gz")
SHA = re.compile(r"[0-9a-f]{64}")
REV = re.compile(r"[0-9a-f]{40}")
SOURCE_FILES = ("Dockerfile", "LICENSE.txt", "docker/production/bundle.py", "docker/production/provision.py",
                "tools/f02/publisher/install.py", "docker/staging/redis-init.sh", "compose.production.yaml",
                "compose.production-bootstrap.yaml", "compose.production-roles.yaml", "compose.production-https.yaml",
                "compose.production-managed.yaml", "compose.production-native.yaml", "compose.production-presence.yaml",
                "compose.production-notifications.yaml")

PORTABLE_SOURCE_FILES = SOURCE_FILES + (
    "compose.portable.yaml", "compose.portable-app-storage.yaml",
    "compose.portable-managed.yaml", "compose.portable-managed-storage.yaml",
    "compose.portable-managed-ingress.yaml", "compose.portable-native.yaml",
    "compose.portable-presence.yaml", "compose.portable-notifications.yaml",
    "compose.portable-trusted-tls.yaml", "docker/production/portable_setup.py",
    "docker/production/portable_commission.py", "docker/production/portable_notify.py",
    "docker/production/portable_tls.py", "docker/production/portable_storage.py",
    "tools/f02/portable/Coordinator.Dockerfile", "tools/f02/portable/Dockerfile",
    "docs/PORTABLE_COMPOSE.md",
)


class Refused(Exception):
    pass


def require(ok, reason):
    if not ok:
        raise Refused(reason)


def command(*args, cwd=None):
    return subprocess.check_output(args, cwd=cwd, stderr=subprocess.DEVNULL, text=True).strip()


def regular(path):
    require(path.is_file() and not path.is_symlink() and stat.S_ISREG(path.lstat().st_mode),
            "missing or nonregular bundle member")
    return path


def digest(path):
    with regular(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def small(path, limit=65536):
    with regular(path).open("rb") as stream:
        raw = stream.read(limit + 1)
    require(len(raw) <= limit, "oversized bundle metadata")
    return raw


def alias(role, image_id):
    require(role in PORTABLE_ROLES and isinstance(image_id, str)
            and image_id.startswith("sha256:") and SHA.fullmatch(image_id[7:]),
            "invalid image identity")
    return f"rconfig-v8-custom-offline-{role}:sha-{image_id[7:]}"


def images_env(images):
    return "".join(f"RCONFIG_{role.upper()}_IMAGE={images[role]['tag']}\n" for role in PORTABLE_ROLES if role in images).encode("ascii")


def validate_manifest(m):
    require(type(m) is dict and set(m) == {"version", "purpose", "source_revision", "source_tree", "platform", "images"}
            and type(m["version"]) is int and m["version"] in (1, 2)
            and m["purpose"] == ("local-release-candidate" if m["version"] == 1 else "portable-release-candidate")
            and m["platform"] == "linux/amd64", "invalid candidate manifest")
    require(all(isinstance(m[k], str) and REV.fullmatch(m[k]) for k in ("source_revision", "source_tree")),
            "invalid source identity")
    images = m["images"]
    roles = ROLES if m["version"] == 1 else PORTABLE_ROLES
    require(type(images) is dict and set(images) == set(roles), "invalid image inventory")
    for role, entry in images.items():
        require(type(entry) is dict and set(entry) == {"id", "tag"}, "invalid image inventory entry")
        require(entry["tag"] == alias(role, entry["id"]), "invalid image reference")
    require(len({entry["id"] for entry in images.values()}) == len(roles), "duplicate image identities")
    return m


def image_inspect(ref, *, optional=False):
    result = subprocess.run(["docker", "image", "inspect", ref], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, check=False)
    if result.returncode != 0:
        if optional:
            return None
        raise Refused("required local image unavailable")
    info = json.loads(result.stdout)
    require(isinstance(info, list) and len(info) == 1, "invalid Docker image inspection")
    return info[0]


def check_image(info, expected, revision=None):
    require(info is not None and info.get("Id") == expected and info.get("Os") == "linux"
            and info.get("Architecture") == "amd64", "image identity/platform mismatch")
    if revision is not None:
        labels = (info.get("Config") or {}).get("Labels") or {}
        require(labels.get("org.opencontainers.image.revision") == revision, "application revision mismatch")


def check_images(manifest, infos, *, allow_missing=False):
    for role, entry in manifest["images"].items():
        info = infos[role]
        revision = manifest["source_revision"] if role in ("app", "init", "sftp") else None
        if info is not None or not allow_missing:
            check_image(info, entry["id"], revision)
    if manifest["version"] == 2 and infos["init"] is not None:
        init = infos["init"]
        labels = (init.get("Config") or {}).get("Labels") or {}
        require(labels.get("org.rconfig.custom.base-image-id") == manifest["images"]["app"]["id"],
                "coordinator base image identity mismatch")
        if infos["app"] is not None:
            base = (infos["app"].get("RootFS") or {}).get("Layers")
            layers = (init.get("RootFS") or {}).get("Layers")
            require(isinstance(base, list) and base and isinstance(layers, list)
                    and len(layers) > len(base) and layers[:len(base)] == base,
                    "coordinator filesystem ancestry mismatch")


def check_local(manifest, *, allow_missing=False):
    infos = {role: image_inspect(entry["tag"], optional=allow_missing)
             for role, entry in manifest["images"].items()}
    check_images(manifest, infos, allow_missing=allow_missing)


def write_new(path, contents):
    with path.open("xb") as stream:
        stream.write(contents)
        stream.flush()
        os.fsync(stream.fileno())


def portable_members(archive):
    members = archive.getmembers()
    paths = {}
    for member in members:
        name = member.name
        path = PurePosixPath(name)
        require(not path.is_absolute() and path.parts and path.as_posix() == name
                and ".." not in path.parts and all(ord(c) >= 32 for c in name)
                and "\\" not in name and path.parts[0] != "images.env"
                and (member.isfile() or member.isdir())
                and name not in paths, "unsafe or ambiguous source archive member")
        paths[name] = member
    for name in paths:
        for parent in PurePosixPath(name).parents:
            if parent.as_posix() in paths:
                require(paths[parent.as_posix()].isdir(), "source archive parent is not a directory")
    return members


def check_source_archive(path, revision, helper_hash, *, portable=False):
    # Git archive of a commit records its full revision in the global PAX
    # comment. Ensure operational files are really present in the archive.
    with tarfile.open(regular(path), "r:gz") as archive:
        members = portable_members(archive) if portable else archive.getmembers()
        require(archive.pax_headers.get("comment") == revision, "source archive revision mismatch")
        for name in PORTABLE_SOURCE_FILES if portable else SOURCE_FILES:
            matches = [member for member in members if member.name == name]
            require(len(matches) == 1 and matches[0].isfile(), "required source archive file missing")
        with archive.extractfile("docker/production/bundle.py") as source_helper:
            require(hashlib.file_digest(source_helper, "sha256").hexdigest() == helper_hash,
                    "bundle helper differs from archived source")


def verify(bundle, expected):
    require(isinstance(expected, str) and SHA.fullmatch(expected), "authenticated checksum-list SHA256 required")
    require(bundle.is_dir() and not bundle.is_symlink(), "invalid bundle directory")
    raw = small(bundle / "SHA256SUMS", 4096)
    require(hashlib.sha256(raw).hexdigest() == expected, "checksum-list identity mismatch")
    lines = raw.decode("ascii").splitlines()
    require(len(lines) == len(FILES), "invalid checksum inventory")
    for line, name in zip(lines, FILES):
        require(len(line) == 66 + len(name) and line[64:] == "  " + name and SHA.fullmatch(line[:64]),
                "invalid checksum entry")
        require(digest(bundle / name) == line[:64], f"checksum mismatch: {name}")
    manifest = validate_manifest(json.loads(small(bundle / "manifest.json")))
    require(small(bundle / "images.env") == images_env(manifest["images"]), "Compose image references mismatch")
    check_source_archive(bundle / "source.tar.gz", manifest["source_revision"], digest(bundle / "bundle.py"),
                         portable=manifest["version"] == 2)
    return manifest


def export(args):
    source = args.source.resolve(strict=True)
    require(source == Path(command("git", "rev-parse", "--show-toplevel", cwd=source)),
            "source must be Git worktree root")
    require(REV.fullmatch(args.revision) and command("git", "rev-parse", "HEAD", cwd=source) == args.revision,
            "source HEAD differs from approved revision")
    require(not command("git", "status", "--porcelain", "--untracked-files=normal", cwd=source),
            "source worktree must be clean")
    tree = command("git", "rev-parse", f"{args.revision}^{{tree}}", cwd=source)
    require(bool(args.init_id) == bool(args.sftp_id), "both portable images required together")
    roles = PORTABLE_ROLES if args.init_id else ROLES
    portable = roles == PORTABLE_ROLES
    ids = {role: getattr(args, f"{role}_id") for role in roles}
    manifest = validate_manifest({
        "version": 2 if portable else 1,
        "purpose": "portable-release-candidate" if portable else "local-release-candidate",
        "source_revision": args.revision,
        "source_tree": tree, "platform": "linux/amd64",
        "images": {role: {"id": ids[role], "tag": alias(role, ids[role])} for role in roles},
    })
    check_images(manifest, {role: image_inspect(entry["id"]) for role, entry in manifest["images"].items()})
    check_local(manifest, allow_missing=True)
    # Exclusive destination; failure leaves the partial private candidate for review.
    args.bundle.mkdir(mode=0o700)
    for entry in manifest["images"].values():
        if image_inspect(entry["tag"], optional=True) is None:
            subprocess.run(["docker", "image", "tag", entry["id"], entry["tag"]], check=True)
    check_local(manifest)
    with (args.bundle / "source.tar.gz").open("xb") as out:
        subprocess.run(["git", "archive", "--format=tar.gz", args.revision], cwd=source,
                       stdout=out, check=True)
    # Stream image tar directly to gzip; no large temporary uncompressed archive.
    tags = [manifest["images"][role]["tag"] for role in roles]
    with (args.bundle / "images.tar.gz").open("xb") as out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=out, compresslevel=3, mtime=0) as zipped:
            with subprocess.Popen(["docker", "image", "save", *tags], stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL) as proc:
                try:
                    shutil.copyfileobj(proc.stdout, zipped, length=1024 * 1024)
                except BaseException:
                    proc.kill()
                    raise
                require(proc.wait() == 0, "Docker image export failed")
    check_local(manifest)
    helper = subprocess.check_output(["git", "show", f"{args.revision}:docker/production/bundle.py"], cwd=source)
    write_new(args.bundle / "bundle.py", helper)
    write_new(args.bundle / "images.env", images_env(manifest["images"]))
    write_new(args.bundle / "manifest.json", (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("ascii"))
    sums = "".join(f"{digest(args.bundle / name)}  {name}\n" for name in FILES).encode("ascii")
    write_new(args.bundle / "SHA256SUMS", sums)
    expected = hashlib.sha256(sums).hexdigest()
    verify(args.bundle, expected)
    print("CANDIDATE_BUNDLE_EXPORT=PASS")
    print("CHECKSUM_LIST_SHA256=" + expected)


def prepare(bundle, manifest, destination):
    """Extract only the verified portable source into a new private directory."""
    require(manifest["version"] == 2, "portable bundle required")
    check_local(manifest)
    # Validate the archive before creating anything; never merge/overwrite.
    with tarfile.open(regular(bundle / "source.tar.gz"), "r:gz") as archive:
        members = portable_members(archive)
        destination.mkdir(mode=0o700)
        archive.extractall(destination, members=members, filter="data")
    write_new(destination / "images.env", images_env(manifest["images"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    create = sub.add_parser("export")
    create.add_argument("--source", type=Path, required=True)
    create.add_argument("--revision", required=True)
    create.add_argument("--bundle", type=Path, required=True)
    for role in ROLES:
        create.add_argument("--" + role + "-id", required=True)
    for role in PORTABLE_ROLES[len(ROLES):]:
        create.add_argument("--" + role + "-id")
    for action in ("verify", "load", "check-local", "prepare"):
        check = sub.add_parser(action)
        check.add_argument("--bundle", type=Path, required=True)
        check.add_argument("--expected-sums-sha256", required=True)
        if action == "prepare":
            check.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action == "export":
            export(args)
        else:
            manifest = verify(args.bundle, args.expected_sums_sha256)
            if args.action == "load":
                # Refuse known collisions before Docker can overwrite any tag.
                check_local(manifest, allow_missing=True)
                subprocess.run(["docker", "image", "load", "--input", str(args.bundle / "images.tar.gz")],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            if args.action == "prepare":
                prepare(args.bundle, manifest, args.destination)
            elif args.action != "verify":
                check_local(manifest)
            print("CANDIDATE_BUNDLE_" + args.action.upper().replace("-", "_") + "=PASS")
    except (Refused, OSError, ValueError, TypeError, KeyError, tarfile.TarError, subprocess.SubprocessError) as exc:
        # Only constant diagnostics from our checks; never print Docker metadata or paths.
        print("candidate bundle refused: " + (str(exc) if isinstance(exc, Refused) else "operation failed"),
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
