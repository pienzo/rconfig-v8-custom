#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Seal or verify a provider profile without contacting any provider."""
import hashlib
import os
from pathlib import Path
import stat
import sys

from managed import approval_text, dormant_settings
from portable_init import checked_path, require
from portable_notification_profile import LIMIT, parse
from provision import Refused, sync_directory, write_exclusive

ROOT = Path("/run/rconfig-notification-init")
CONFIG = "notification_runtime_config"
APPROVAL = "notification_runtime_approval"


def derive(root, raw):
    base, dest = root / "base", root / "config"
    checked_path(base, 0o750, 33, directory=True)
    env = base / ".env"
    checked_path(env, 0o640, 33)
    dotenv = env.read_bytes()
    names = {p.name for p in base.iterdir()}
    if names == {".env", "managed_runtime_approval"}:
        managed = base / "managed_runtime_approval"
        checked_path(managed, 0o444, 0)
        require(managed.read_bytes() == approval_text(dotenv.decode("ascii")).encode("ascii"))
    else:
        require(names == {".env"})
        dormant_settings(dotenv.decode("ascii"))
    info = dest.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
            and dest.resolve(strict=True) == dest)
    entries = {p.name for p in dest.iterdir()}
    content = parse(raw, prospective=not entries)
    seal = ("production-notifications-v1\n" + hashlib.sha256(dotenv).hexdigest()
            + "\n" + hashlib.sha256(content).hexdigest() + "\n")
    if entries:
        checked_path(dest, 0o750, 33, directory=True)
        require(entries == {CONFIG, APPROVAL})
        checked_path(dest / CONFIG, 0o440, 33)
        checked_path(dest / APPROVAL, 0o444, 0)
        require((dest / CONFIG).read_bytes() == content and (dest / APPROVAL).read_text() == seal)
        return "EXISTING"
    os.chown(dest, 0, 33)
    os.chmod(dest, 0o750)
    sync_directory(dest)
    write_exclusive(dest / CONFIG, content.decode("ascii"), 0o440, (0, 33))
    sync_directory(dest)
    write_exclusive(dest / APPROVAL, seal, 0o444, (0, 0))
    sync_directory(dest)
    return "CREATED"


def validate_mounts():
    expected = {str(ROOT / "base"): "ro", str(ROOT / "config"): "rw"}
    seen = set()
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = line.split()
        name = fields[4]
        if name in expected:
            require(name not in seen and expected[name] in fields[5].split(","))
            seen.add(name)
        elif name.startswith(str(ROOT) + "/"):
            raise Refused("unexpected nested notification mount")
    require(seen == set(expected))
    require(len({(Path(name).stat().st_dev, Path(name).stat().st_ino) for name in expected}) == 2)


def main():
    try:
        require(os.geteuid() == 0 and Path("/.dockerenv").is_file()
                and os.environ.get("RCONFIG_PORTABLE_NOTIFICATION_APPROVAL") == "notifications-loopback-v1")
        os.umask(0o077)
        validate_mounts()
        raw = sys.stdin.buffer.read(LIMIT + 1)
        print("PORTABLE_NOTIFICATION_CONFIG=" + derive(ROOT, raw))
        return 0
    except (Refused, OSError, ValueError, TypeError, KeyError, RecursionError):
        print("PORTABLE_NOTIFICATION_CONFIG=REFUSED; preserve configuration", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
