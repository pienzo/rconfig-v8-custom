#!/usr/bin/env python3
"""Derive a separate Managed portable config; never change dormant state."""
import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys

from managed import managed_text, approval_text, dormant_settings
from portable_init import checked_path, require
from provision import Refused, write_exclusive, sync_directory

ROOT = Path("/run/rconfig-managed-init")
DER_HEADER = bytes.fromhex("302a300506032b6570032100")
APPROVAL = "managed_runtime_approval"


def public_value(pem):
    result = subprocess.run(["openssl", "pkey", "-pubin", "-outform", "DER"],
                            input=pem, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=10, check=True).stdout
    require(len(result) == 44 and result[:12] == DER_HEADER)
    return "base64:" + base64.b64encode(result[12:]).decode("ascii")


def protected_read(path, mode, gid):
    checked_path(path, mode, gid)
    return path.read_bytes()


def derive(root):
    base, transport, dest = (root / name for name in ("base", "transport", "config"))
    checked_path(base, 0o750, 33, directory=True)
    require(set(p.name for p in base.iterdir()) == {".env"})
    checked_path(transport, 0o755, 0, directory=True)
    dormant = protected_read(base / ".env", 0o640, 33).decode("ascii")
    dormant_settings(dormant)
    seal = json.loads(protected_read(transport / "provisioned-v1", 0o400, 0))
    require(type(seal) is dict and seal.get("version") == 1
            and protected_read(transport / "provisioning-v1", 0o400, 0) == b"attempt-v1\n")
    pem = protected_read(transport / "publisher.pub", 0o444, 0)
    require(hashlib.sha256(pem).hexdigest() == seal["publisher_public"])
    public = public_value(pem)
    st = dest.lstat()
    require(stat.S_ISDIR(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022
            and dest.resolve(strict=True) == dest)
    entries = set(p.name for p in dest.iterdir())
    if entries:
        checked_path(dest, 0o750, 33, directory=True)
        require(entries == {".env", APPROVAL})
        existing = protected_read(dest / ".env", 0o640, 33).decode("ascii")
        hmac = dict(line.split("=", 1) for line in existing.splitlines())["RCONFIG_F02_RECEIPT_HMAC_KEY"]
        require(existing == managed_text(dormant, public, hmac)
                and protected_read(dest / APPROVAL, 0o444, 0) == approval_text(existing).encode("ascii"))
        return "EXISTING"
    # Exclusive writes: a partial attempt is not automatically repaired.
    os.chown(dest, 0, 33)
    os.chmod(dest, 0o750)
    sync_directory(dest)
    hmac = "base64:" + base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    text = managed_text(dormant, public, hmac)
    write_exclusive(dest / ".env", text, 0o640, (0, 33))
    sync_directory(dest)
    write_exclusive(dest / APPROVAL, approval_text(text), 0o444, (0, 0))
    sync_directory(dest)
    return "CREATED"


def validate_mounts():
    expected = {str(ROOT / "base"): "ro", str(ROOT / "transport"): "ro",
                str(ROOT / "config"): "rw"}
    seen = set()
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = line.split()
        name = fields[4]
        if name in expected:
            require(name not in seen and expected[name] in fields[5].split(","))
            seen.add(name)
        elif name.startswith(str(ROOT) + "/"):
            raise Refused("unexpected nested managed configuration mount")
    require(seen == set(expected))
    require(len({(Path(name).stat().st_dev, Path(name).stat().st_ino) for name in expected}) == 3)


def main():
    try:
        require(os.geteuid() == 0 and Path("/.dockerenv").is_file()
                and os.environ.get("RCONFIG_PORTABLE_MANAGED_APPROVAL") == "managed-loopback-v1")
        os.umask(0o077)
        validate_mounts()
        print("PORTABLE_MANAGED_CONFIG=" + derive(ROOT))
        return 0
    except (Refused, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print("PORTABLE_MANAGED_CONFIG=REFUSED; preserve configuration", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
