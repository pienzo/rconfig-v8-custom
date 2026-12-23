#!/usr/bin/env python3
"""Seal an operator-reviewed notification profile; never starts services."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat

import managed
import provision


def require(ok):
    if not ok:
        raise ValueError("notification profile contract")


def read(path, mode, gid, limit):
    managed.protected(path)
    info = path.stat()
    require(stat.S_IMODE(info.st_mode) == mode and info.st_gid == gid)
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    require(0 < len(raw) <= limit)
    return raw


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result)
        result[key] = value
    return result


def seal(source, managed_runtime, *, check_only):
    require(os.geteuid() == 0)
    os.umask(0o077)
    for path in (Path(__file__).absolute(), Path(provision.__file__).absolute(), Path(managed.__file__).absolute()):
        managed.protected(path)
    base = provision.BASE
    for path in (base, base / "config", base / "secrets"):
        managed.protected(path, directory=True)
        require(stat.S_IMODE(path.stat().st_mode) == 0o700 and path.stat().st_gid == 0)
    require(read(base / "provisioned-v1", 0o400, 0, 128) == b"production-config-v1\n")
    dotenv = read(base / "config" / (".env.managed" if managed_runtime else ".env"), 0o640, 33, 8192)
    if managed_runtime:
        require(read(base / "secrets/managed_runtime_approval", 0o444, 0, 128)
                == managed.approval_text(dotenv.decode("ascii")).encode("ascii"))
    else:
        managed.dormant_settings(dotenv.decode("ascii"))
    raw = read(source, 0o600, 0, 16384)
    config = json.loads(raw, object_pairs_hook=unique_object)
    require(type(config) is dict and set(config) == {"version", "settings"}
            and type(config["version"]) is int and config["version"] == 1
            and type(config["settings"]) is dict)
    sections = {"custom-backup-notifications", "rconfig-native-backup-notifications",
                "rconfig-backup-email", "rconfig-telegram", "rconfig-whatsapp"}
    require(set(config["settings"]) <= sections)
    # First approval must be prospective. Reboots keep the identical sealed
    # floor; replacing a profile requires a new prospective approval.
    now = datetime.now(timezone.utc)
    floors = 0
    for section in config["settings"].values():
        require(type(section) is dict)
        for key, value in section.items():
            require(type(value) in (str, bool, int))
            if key.endswith("from_utc") and value != "":
                require(type(value) is str)
                parsed = datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                require(parsed.strftime("%Y-%m-%d %H:%M:%S") == value and parsed > now)
                floors += 1
    require(floors > 0)
    content = json.dumps(config, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n"
    require(len(content) <= 16384)
    target = base / "secrets/notification_runtime_config"
    approval = base / "secrets/notification_runtime_approval"
    for path in (target, approval):
        provision.ensure_absent(path)
    if check_only:
        return
    marker = ("production-notifications-v1\n" + hashlib.sha256(dotenv).hexdigest()
              + "\n" + hashlib.sha256(content.encode("ascii")).hexdigest() + "\n")
    provision.write_exclusive(target, content, 0o440, (0, 33))
    provision.sync_directory(target.parent)
    provision.write_exclusive(approval, marker, 0o444, (0, 0))
    provision.sync_directory(approval.parent)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true")
    action.add_argument("--approve", action="store_true")
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--managed", action="store_true")
    args = parser.parse_args()
    try:
        seal(args.input, args.managed, check_only=args.check)
        print("PRODUCTION_NOTIFICATION_PROFILE_PREFLIGHT=PASS" if args.check else
              "PRODUCTION_NOTIFICATION_PROFILE_SEALED=PASS (NO SERVICES STARTED)")
    except Exception:
        parser.exit(1, "production notification profile refused; inspect any partial private state\n")


if __name__ == "__main__":
    main()
