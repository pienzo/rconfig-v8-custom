#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Commission notifications after the selected portable backup modes are healthy."""
import argparse
import os
from pathlib import Path
import stat
import subprocess
import sys

import portable_commission as pc
from portable_notification_profile import LIMIT, parse

APPROVAL = "notifications-loopback-v1"
ROLES = pc.PRESENCE_ROLES


def private_input(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        pc.demand(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                  and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
                  and 0 < info.st_size <= LIMIT, "notification input must be a private regular file (0600)")
        raw = stream.read(LIMIT + 1)
    pc.demand(0 < len(raw) <= LIMIT, "invalid notification input")
    return raw


def verify_source(stack, source_id, horizon):
    if source_id is not None:
        observed = stack.command(["docker", "exec", "--user", "1000:33", horizon,
                                  "/bin/sh", "/var/www/html/rconfig/docker/production/portable_presence_source.sh"],
                                 "running presence source identity")
        pc.demand(observed == source_id and stack.source_identity() == source_id, "presence source identity changed")


def contract(base, target, profile):
    managed = profile[0]
    original = base.config(*profile)
    desired = target.config(*profile)
    original_images, desired_images = base.images(original), target.images(desired)
    original_hashes, desired_hashes = base.hashes(*profile), target.hashes(*profile)
    runtime = pc.BASE_SERVICES | (set(pc.ROLES) if managed else set())
    pc.demand(set(original_hashes) == set(desired_hashes) == runtime
              and {k for k in runtime if original_hashes[k] != desired_hashes[k]} == set(ROLES)
              and all(original_images[name] == desired_images[name] for name in runtime),
              "unexpected notification runtime changes")
    pc.demand(set(desired["volumes"]) == set(original["volumes"]) | {"notification_config"},
              "unexpected notification volumes")
    return original, desired, original_images, desired_images, original_hashes, desired_hashes


def commission(base, target, modes, channels, raw, apply):
    managed, native, presence = profile = tuple(name in modes for name in ("managed_sftp", "native", "local_presence"))
    source_id = base.source_identity() if presence else None
    original, desired, original_images, desired_images, original_hashes, desired_hashes = contract(base, target, profile)
    target.volumes(desired, set(original["volumes"]))
    target.networks(desired, set(original["networks"]))
    try:
        before = base.snapshot(original, original_images, original_hashes, managed)
        existing = False
    except pc.Refused:
        before = target.snapshot(desired, desired_images, desired_hashes, managed)
        existing = True
    target.networks(desired, set(desired["networks"] if existing else original["networks"]),
                    before["horizon"] if existing or native else "")
    target.check_rules({"devices": []}, before["horizon"])
    target.check_native_work(before["horizon"])
    verify_source(base, source_id, before["horizon"])
    content = parse(raw, prospective=not existing, modes=modes, channels=channels)
    print("PORTABLE_NOTIFICATION_CHECK=PASS", flush=True)
    if not apply:
        return
    target.compose(["run", "--rm", "--no-deps", "-T", "notification-config-init"],
                   "sealed notification profile", *profile, data=content, timeout=180)
    pc.demand(target.images(desired) == desired_images, "image identity changed")
    if not existing:
        pc.demand(base.snapshot(original, original_images, original_hashes, managed) == before,
                  "project changed during notification setup")
        target.networks(desired, set(original["networks"]), before["horizon"] if native else "")
        # Full PHP transport preparation; --check exits before Apache,
        # scheduler or a delivery worker starts and sends no messages.
        target.compose(["run", "--rm", "--no-deps", "-T", "app", "app", "--check"],
                       "provider configuration preflight (no sends)", *profile, timeout=180)
        target.check_rules({"devices": []}, before["horizon"])
        target.check_native_work(before["horizon"])
        verify_source(base, source_id, before["horizon"])
        pc.demand(base.snapshot(original, original_images, original_hashes, managed) == before,
                  "project changed during provider preflight")
        target.compose(["up", "-d", "--no-deps", "--force-recreate", "--wait", "--wait-timeout", "180", *ROLES],
                       "notification role startup", *profile, timeout=420)
    after = target.snapshot(desired, desired_images, desired_hashes, managed)
    pc.demand(all(before[name] == after[name] for name in before if existing or name not in ROLES),
              "unrelated service unexpectedly recreated")
    target.check_rules({"devices": []}, after["horizon"])
    target.networks(desired, set(desired["networks"]), after["horizon"])
    target.volumes(desired, set(desired["volumes"]))
    verify_source(target, source_id, after["horizon"])
    print("PORTABLE_NOTIFICATION_APPLY=PASS (no rule or device activation)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True, help="private provider JSON file (0600)")
    parser.add_argument("--presence-source", type=Path)
    parser.add_argument("--app-storage", type=Path)
    parser.add_argument("--managed-storage", type=Path)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true")
    action.add_argument("--apply", action="store_true")
    parser.add_argument("--approval", choices=[APPROVAL])
    args = parser.parse_args()
    try:
        pc.demand(not args.apply or args.approval == APPROVAL, "explicit notification approval required")
        w = pc.validate_plan(pc.read_file(args.plan, pc.PLAN_LIMIT), allow_notifications=True)
        modes, channels = w["backup_modes"], w["notification_channels"]
        pc.demand(bool(channels), "select notification channels in the wizard")
        pc.demand((args.presence_source is not None) == ("local_presence" in modes), "source required only for Local Presence")
        source = pc.presence_source(args.presence_source) if args.presence_source else None
        raw = private_input(args.profile)
        content = parse(raw, modes=modes, channels=channels)
        managed = "managed_sftp" in modes
        storage = pc.selection(w, args.app_storage, args.managed_storage, source)
        env = pc.environment(managed, source, storage)
        target_env = env | {"RCONFIG_PORTABLE_NOTIFICATION_APPROVAL": APPROVAL,
                            "RCONFIG_PORTABLE_NOTIFICATION_ENV_VOLUME": "managed_config" if managed else "app_config"}
        commission(pc.Stack(args.project, env), pc.Stack(args.project, target_env, notifications=True),
                   modes, channels, content, args.apply)
    except pc.Refused as exc:
        print("PORTABLE_NOTIFICATION=REFUSED: " + str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, RecursionError, subprocess.SubprocessError):
        print("PORTABLE_NOTIFICATION=REFUSED: invalid input or incomplete operation", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
