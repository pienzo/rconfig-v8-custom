#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Seal or verify a provider profile without contacting any provider."""
import argparse
import fcntl
import hashlib
import json
from contextlib import contextmanager
import os
from pathlib import Path
import stat
import sys

from managed import approval_text, dormant_settings
from portable_init import checked_path, require
from portable_notification_profile import LIMIT, maintenance_replacement, parse
from provision import Refused, sync_directory, write_exclusive

ROOT = Path("/run/rconfig-notification-init")
CONFIG = "notification_runtime_config"
APPROVAL = "notification_runtime_approval"


def verified_base(root):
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
    return dest, dotenv


def seal_for(dotenv, content):
    return ("production-notifications-v1\n" + hashlib.sha256(dotenv).hexdigest()
            + "\n" + hashlib.sha256(content).hexdigest() + "\n")


@contextmanager
def locked(dest):
    fd = os.open(dest, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def derive(root, raw):
    dest, dotenv = verified_base(root)
    with locked(dest):
        return derive_locked(dest, dotenv, raw)


def derive_locked(dest, dotenv, raw):
    entries = {p.name for p in dest.iterdir()}
    content = parse(raw, prospective=not entries, allow_disabled=bool(entries))
    seal = seal_for(dotenv, content)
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


JOURNAL = ".notification-maintenance"
STAGED = {CONFIG: ".next-config", APPROVAL: ".next-approval"}


def atomic_write(dest, name, content, mode, owner, temp):
    path = dest / temp
    if path.exists() or path.is_symlink():
        # A previous interrupted write is permitted only at the known
        # transaction staging path, never at the active filenames.
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0
                and info.st_nlink == 1 and path.resolve(strict=True) == path
                and info.st_size <= LIMIT)
        path.unlink()
    write_exclusive(path, content.decode("ascii"), mode, owner)
    sync_directory(dest)
    os.replace(path, dest / name)
    sync_directory(dest)


def maintain(root, current, replacement, apply=False):
    """CAS replacement; the extra journal entry fences all normal roles."""
    dest, dotenv = verified_base(root)
    with locked(dest):
        checked_path(dest, 0o750, 33, directory=True)
        old = parse(current, allow_disabled=True)
        new = maintenance_replacement(replacement)
        old_seal, new_seal = (seal_for(dotenv, x).encode("ascii") for x in (old, new))
        expected = {CONFIG, APPROVAL}
        entries = {p.name for p in dest.iterdir()}
        require(expected <= entries <= expected | {JOURNAL, JOURNAL + ".tmp", *STAGED.values()})
        checked_path(dest / CONFIG, 0o440, 33)
        checked_path(dest / APPROVAL, 0o444, 0)
        observed = ((dest / CONFIG).read_bytes(), (dest / APPROVAL).read_bytes())
        initial, final = (old, old_seal), (new, new_seal)
        marker = b"notification-maintenance-v1\n" + old_seal + new_seal
        if JOURNAL in entries:
            require(JOURNAL + ".tmp" not in entries and old != new)
            checked_path(dest / JOURNAL, 0o400, 0)
            require((dest / JOURNAL).read_bytes() == marker)
            require(observed in (initial, (new, old_seal), final))
            state = "RESUME"
        elif entries == expected and observed == final:
            return "EXISTING"
        else:
            require(observed == initial and old != new
                    and entries <= expected | {JOURNAL + ".tmp"})
            maintenance_replacement(new, prospective=True)
            state = "READY"
        # Staged paths can exist after power loss; validate even on check.
        for name in entries - expected - {JOURNAL}:
            info = (dest / name).lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_uid == 0
                    and info.st_nlink == 1 and info.st_size <= LIMIT
                    and (dest / name).resolve(strict=True) == dest / name)
        if not apply:
            return state
        if state == "READY":
            atomic_write(dest, JOURNAL, marker, 0o400, (0, 0), JOURNAL + ".tmp")
        if observed[0] != new:
            atomic_write(dest, CONFIG, new, 0o440, (0, 33), STAGED[CONFIG])
        if observed[1] != new_seal:
            atomic_write(dest, APPROVAL, new_seal, 0o444, (0, 0), STAGED[APPROVAL])
        require((dest / CONFIG).read_bytes() == new
                and (dest / APPROVAL).read_bytes() == new_seal
                and {p.name for p in dest.iterdir()} == expected | {JOURNAL})
        (dest / JOURNAL).unlink()
        sync_directory(dest)
        return "UPDATED"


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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--maintenance", choices=["check", "apply"])
    args = parser.parse_args()
    try:
        require(os.geteuid() == 0 and Path("/.dockerenv").is_file()
                and os.environ.get("RCONFIG_PORTABLE_NOTIFICATION_APPROVAL") == "notifications-loopback-v1")
        os.umask(0o077)
        validate_mounts()
        if args.maintenance:
            require(os.environ.get("RCONFIG_PORTABLE_NOTIFICATION_MAINTENANCE") == "notifications-maintenance-v1")
            raw = sys.stdin.buffer.read(2 * LIMIT + 2)
            current, replacement = raw.split(b"\x00", 1)
            result = maintain(ROOT, current, replacement, args.maintenance == "apply")
        else:
            raw = sys.stdin.buffer.read(LIMIT + 1)
            result = derive(ROOT, raw)
        print("PORTABLE_NOTIFICATION_CONFIG=" + result)
        return 0
    except (Refused, OSError, ValueError, TypeError, KeyError, RecursionError):
        print("PORTABLE_NOTIFICATION_CONFIG=REFUSED; preserve configuration", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
