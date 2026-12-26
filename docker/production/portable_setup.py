#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""One operator handoff for a reviewed portable first-run plan.

The web plan is nonsecret input, never authority over Docker. Use only from
the trusted release on the deployment host after authenticated bootstrap.
"""
import argparse
import base64
import hashlib
from pathlib import Path
import subprocess
import sys

import portable_commission as pc
import portable_notify as pn
from portable_notification_profile import parse

APPROVAL = "portable-setup-v1"
MODE_ORDER = ("managed_sftp", "native", "local_presence")
ENCODED_PLAN_LIMIT = 4 * ((pc.PLAN_LIMIT + 2) // 3)


def read_plan(args):
    if args.plan is not None:
        return pc.read_file(args.plan, pc.PLAN_LIMIT)
    encoded = args.plan_b64
    pc.demand(isinstance(encoded, str) and 0 < len(encoded) <= ENCODED_PLAN_LIMIT,
              "invalid inline plan length")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, UnicodeError):
        raise pc.Refused("invalid inline plan encoding") from None
    pc.demand(0 < len(raw) <= pc.PLAN_LIMIT and base64.b64encode(raw).decode("ascii") == encoded,
              "invalid inline plan encoding or size")
    return raw


def selected_inputs(args):
    w = pc.validate_plan(read_plan(args), allow_notifications=True)
    modes, channels = w["backup_modes"], w["notification_channels"]
    managed, _, presence = (name in modes for name in MODE_ORDER)
    pc.demand((args.enrollment is not None) == managed, "enrollment required only for Managed SFTP")
    pc.demand((args.presence_source is not None) == presence, "source required only for Local Presence")
    pc.demand((args.profile is not None) == bool(channels), "private provider profile required only for selected channels")
    source = pc.presence_source(args.presence_source) if presence else None
    raw = pc.read_file(args.enrollment, pc.MAX_INPUT) if managed else None
    policy = pc.parse_enrollment(raw) if managed else {"devices": []}
    pc.demand(len(policy["devices"]) <= w["devices"], "enrollment exceeds planned device count")
    storage = pc.selection(w, args.app_storage, args.managed_storage, source)
    provider = parse(pn.private_input(args.profile), modes=modes, channels=channels) if channels else None
    return modes, channels, policy, raw, source, storage, provider


def verify_provider(target, app, content):
    path = "/run/rconfig-notifications/notification_runtime_config"
    observed = target.command(["docker", "exec", "--user", "1000:33", app,
                               "sha256sum", path], "existing provider identity")
    expected = hashlib.sha256(content).hexdigest()
    pc.demand(observed == f"{expected}  {path}\n".encode(), "existing provider profile differs")


def commission(base, target, modes, channels, policy, raw, provider, apply):
    profile = tuple(name in modes for name in MODE_ORDER)
    selected = base
    if channels:
        # Validate both desired Compose contracts and all local images before
        # any backup setup can mutate volumes or recreate a role.
        _, desired, _, images, _, hashes = pn.contract(base, target, profile)
        target.volumes(desired, set())
        target.networks(desired, set())
        try:
            before = target.snapshot(desired, images, hashes, profile[0])
        except pc.Refused:
            existing = False
        else:
            existing = True
            selected = target
        provider = parse(provider, prospective=not existing, modes=modes, channels=channels)
        if existing:
            verify_provider(target, before["app"], provider)

    # Previous backup CLI is reused, including exact project identity,
    # storage/mount checks, inactive rule/queue checks and sealed provisioners.
    # An already-notified project can only match its exact complete profile.
    selected.commission(policy, raw, apply, *profile, verify_existing=True)
    if channels:
        if apply or existing:
            # Notification stage cannot run until all selected backup modes
            # are healthy, and rechecks the prospective floor before sealing.
            pn.commission(base, target, modes, channels, provider, apply)
        else:
            print("PORTABLE_SETUP_NOTIFICATION_PLAN=PASS (runtime preflight follows backup setup)", flush=True)
    print("PORTABLE_SETUP_" + ("APPLY=PASS (rules and device approvals unchanged)" if apply else "CHECK=PASS (no changes)"),
          flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    plan = parser.add_mutually_exclusive_group(required=True)
    plan.add_argument("--plan", type=Path, help="reviewed nonsecret JSON file")
    plan.add_argument("--plan-b64", help="reviewed nonsecret JSON embedded by the wizard")
    parser.add_argument("--enrollment", type=Path, help="reviewed public sender enrollment (Managed SFTP only)")
    parser.add_argument("--profile", type=Path, help="private provider JSON file (0600; selected channels only)")
    parser.add_argument("--presence-source", type=Path)
    parser.add_argument("--app-storage", type=Path)
    parser.add_argument("--managed-storage", type=Path)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="read-only preflight (default)")
    action.add_argument("--apply", action="store_true", help="apply the reviewed plan")
    parser.add_argument("--approval", choices=[APPROVAL])
    args = parser.parse_args()
    try:
        pc.demand(args.approval == (APPROVAL if args.apply else None), "explicit apply approval required")
        modes, channels, policy, raw, source, storage, provider = selected_inputs(args)
        managed = "managed_sftp" in modes
        env = pc.environment(managed, source, storage)
        base = pc.Stack(args.project, env)
        target = None
        if channels:
            target_env = env | {"RCONFIG_PORTABLE_NOTIFICATION_APPROVAL": pn.APPROVAL,
                                "RCONFIG_PORTABLE_NOTIFICATION_ENV_VOLUME": "managed_config" if managed else "app_config"}
            target = pc.Stack(args.project, target_env, notifications=True)
        commission(base, target, modes, channels, policy, raw, provider, args.apply)
    except pc.Refused as exc:
        print("PORTABLE_SETUP=REFUSED: " + str(exc), file=sys.stderr)
        return 1
    except (pc.EnrollmentRefused, OSError, ValueError, KeyError, TypeError, RecursionError, subprocess.SubprocessError):
        print("PORTABLE_SETUP=REFUSED: invalid input or incomplete operation", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
