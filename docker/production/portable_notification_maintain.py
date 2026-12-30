#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Operator-only maintenance of an already sealed portable provider profile."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys

import portable_commission as pc
import portable_notify as pn
from portable_notification_profile import CHANNELS, SCHEMA, maintenance_replacement, parse

APPROVAL = "notifications-maintenance-v1"
ROLES = pn.ROLES
GUARD = r'''
ini_set("display_errors", "0");
ini_set("log_errors", "0");
function productionRequire(bool $ok, string $reason): void { if (!$ok) exit(1); }
try {
require "vendor/autoload.php";
Illuminate\Support\Env::disablePutenv();
$a = require "bootstrap/app.php";
$a->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
$db = Illuminate\Support\Facades\DB::class;
$q = Illuminate\Support\Facades\Queue::class;
if ($db::table("tasks")->where("is_system", 0)->where("is_paused", 0)->exists()
    || $db::table("external_backup_rules")->where("enabled", 1)->exists()
    || $db::table("external_backup_check_runs")->where("status", "pending")->exists()
    || $db::table("local_backup_presence_rules")->where("enabled", 1)->exists()
    || $db::table("local_backup_presence_runs")->where("status", "pending")->exists()
    || $db::table("local_backup_presence_manual_sessions")->whereNotIn("status", ["present", "absent", "error"])->exists()
    || $db::table("custom_backup_notification_deliveries")->whereNotIn("status", ["accepted", "uncertain"])->exists()) exit(1);
foreach (config("horizon.environments.production", []) as $supervisor) {
    foreach ($supervisor["queue"] as $queue) {
        if ($q::connection($supervisor["connection"])->size($queue) !== 0) exit(1);
    }
}
// Also check gated queues even when the current runtime disables them.
if ($q::connection("redis_backup_notifications")->size("BackupNotifications") !== 0
    || $q::connection("redis_external_backups")->size("ExternalBackupChecks") !== 0
    || $q::connection("redis_local_backup_presence")->size("LocalBackupPresence") !== 0) exit(1);
$next = json_decode(stream_get_contents(STDIN), true, 16, JSON_THROW_ON_ERROR);
// Do not assume database timestamps are all in the past (clock skew or
// future scheduled occurrences). Require the new floor to exclude every
// existing source row, using the exact reconciliation timestamp columns.
foreach ([
    [$next["custom-backup-notifications"]["f02_from_utc"], "external_backup_check_runs", "scheduled_at_utc"],
    [$next["custom-backup-notifications"]["local_presence_from_utc"], "local_backup_presence_runs", "scheduled_at_utc"],
    [$next["rconfig-native-backup-notifications"]["from_utc"], "custom_native_backup_outcomes", "occurred_at_utc"],
] as [$floor, $table, $column]) {
    if ($floor !== "" && $db::table($table)->where($column, ">=", $floor)->exists()) exit(1);
}
foreach ($next as $section => $settings) {
    foreach ($settings as $key => $value) config([$section . "." . $key => $value]);
}
if (config("custom-backup-notifications.enabled") === true) {
    require "docker/production/notification-preflight.php";
    productionNotificationPreflight(getenv("RCONFIG_PRODUCTION_RUNTIME") === "managed-v1",
        getenv("RCONFIG_PRODUCTION_PRESENCE") === "local-presence-v1", false);
}
echo "NOTIFICATION_MAINTENANCE_IDLE\n";
} catch (Throwable) { exit(1); }
'''


def replacement(raw, modes, channels):
    return maintenance_replacement(raw, modes=modes, channels=channels)


def candidate_settings(content):
    settings = json.loads(content)["settings"]
    defaults = {section: dict(values) for section, values in SCHEMA.items()}
    # Match the PHP default settings when optional values are omitted.
    defaults[CHANNELS["whatsapp"]].update(graph_version="v26.0", template_language="it")
    return json.dumps({section: values | settings.get(section, {})
                       for section, values in defaults.items()}).encode()


def idle(base, target, profile, before, content, stopped):
    data = candidate_settings(content)
    if stopped:
        # Use the validated base overlay: no provider volume is mounted, so
        # even an interrupted seal cannot prevent this read-only DB/queue check.
        result = base.compose(["run", "--rm", "--no-deps", "-T", "--entrypoint", "php",
                               "horizon", "-r", GUARD],
                              "quiescent maintenance runtime", *profile, data=data, timeout=180)
    else:
        result = target.command(["docker", "exec", "-i", "--user", "1000:33",
                                 before["horizon"], "php", "-r", GUARD],
                                "quiescent maintenance runtime", data=data)
    pc.demand(result == b"NOTIFICATION_MAINTENANCE_IDLE\n", "maintenance requires drained queues and inactive rules")


def seal(target, profile, current, content, apply):
    result = target.compose(["run", "--rm", "--no-deps", "-T", "-e",
                             "RCONFIG_PORTABLE_NOTIFICATION_MAINTENANCE=" + APPROVAL,
                             "notification-config-init", "--maintenance", "apply" if apply else "check"],
                            "notification maintenance seal", *profile,
                            data=current + b"\x00" + content, timeout=180)
    prefix = b"PORTABLE_NOTIFICATION_CONFIG="
    pc.demand(result.startswith(prefix) and result.endswith(b"\n"), "unexpected maintenance result")
    state = result[len(prefix):-1].decode("ascii")
    pc.demand(state in (("UPDATED", "EXISTING") if apply else ("READY", "RESUME", "EXISTING")),
              "unexpected seal state")
    return state


def consumers(target, config, permitted):
    name = config["volumes"]["notification_config"]["name"]
    # Also refuse a different project's running consumer of this private volume.
    ids = target.command(["docker", "ps", "-q", "--no-trunc", "--filter", "volume=" + name],
                         "notification volume consumers").decode().splitlines()
    pc.demand(set(ids) == set(permitted), "unexpected running notification volume consumer")


def maintain(base, target, modes, channels, raw_current, raw_new, apply):
    profile = tuple(name in modes for name in ("managed_sftp", "native", "local_presence"))
    managed, _, presence = profile
    current = parse(raw_current, modes=modes, allow_disabled=True)
    content = replacement(raw_new, modes, channels)
    source_id = base.source_identity() if presence else None
    _, desired, _, images, _, hashes = pn.contract(base, target, profile)
    target.volumes(desired, set(desired["volumes"]))
    try:
        before = target.snapshot(desired, images, hashes, managed)
        stopped = False
    except pc.Refused:
        before = target.snapshot(desired, images, hashes, managed, stopped=True)
        stopped = True
    target.networks(desired, set(desired["networks"]), None if stopped else before["horizon"])
    consumers(target, desired, [] if stopped else [before[role] for role in ROLES])
    if not stopped:
        pn.verify_source(base, source_id, before["horizon"])
    state = seal(target, profile, current, content, False)
    pc.demand(stopped or state != "RESUME", "interrupted maintenance requires stopped roles")
    if state == "EXISTING" and not stopped:
        print("PORTABLE_NOTIFICATION_MAINTENANCE=EXISTING (no changes)")
        return
    idle(base, target, profile, before, content, stopped)
    pc.demand(not presence or base.source_identity() == source_id, "presence source changed")
    print("PORTABLE_NOTIFICATION_MAINTENANCE_CHECK=PASS (no persistent changes)", flush=True)
    if not apply:
        return
    if not stopped:
        pc.demand(target.snapshot(desired, images, hashes, managed) == before,
                  "project changed during maintenance preflight")
        target.compose(["stop", "-t", "120", "app", "scheduler"], "stop notification producers",
                       *profile, timeout=180)
        target.compose(["stop", "-t", "120", "horizon"], "stop notification worker",
                       *profile, timeout=180)
    # Recheck after all producers and workers have ceased. Never clear a queue
    # or reinterpret a claimed or uncertain delivery as unsent.
    pc.demand(target.snapshot(desired, images, hashes, managed, stopped=True) == before,
              "maintenance project changed")
    consumers(target, desired, [])
    idle(base, target, profile, before, content, True)
    pc.demand(target.images(desired) == images, "image identity changed")
    consumers(target, desired, [])
    if not stopped and state == "READY":
        parse(content, prospective=True, allow_disabled=True)
    if state != "EXISTING":
        seal(target, profile, current, content, True)
    target.compose(["run", "--rm", "--no-deps", "-T", "app", "app", "--check"],
                   "provider configuration preflight (no sends)", *profile, timeout=180)
    consumers(target, desired, [])
    pc.demand(target.snapshot(desired, images, hashes, managed, stopped=True) == before,
              "project changed before maintenance restart")
    # Same Compose config/image/volumes: restart the original containers.
    target.compose(["up", "-d", "--no-deps", "--no-recreate", "--wait", "--wait-timeout", "180", *ROLES],
                   "notification role restart", *profile, timeout=420)
    after = target.snapshot(desired, images, hashes, managed)
    pc.demand(after == before, "maintenance unexpectedly recreated a container")
    target.volumes(desired, set(desired["volumes"]))
    target.networks(desired, set(desired["networks"]), after["horizon"])
    pn.verify_source(target, source_id, after["horizon"])
    pc.demand(seal(target, profile, current, content, False) == "EXISTING", "replacement seal not confirmed")
    print("PORTABLE_NOTIFICATION_MAINTENANCE_APPLY=PASS (no rule or device activation)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--plan", type=Path, required=True, help="wizard plan with desired remaining channels")
    parser.add_argument("--current-profile", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--presence-source", type=Path)
    parser.add_argument("--app-storage", type=Path)
    parser.add_argument("--managed-storage", type=Path)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true")
    action.add_argument("--apply", action="store_true")
    parser.add_argument("--approval", choices=[APPROVAL])
    args = parser.parse_args()
    try:
        pc.demand(not args.apply or args.approval == APPROVAL, "explicit maintenance approval required")
        w = pc.validate_plan(pc.read_file(args.plan, pc.PLAN_LIMIT), allow_notifications=True)
        modes, channels = w["backup_modes"], w["notification_channels"]
        pc.demand((args.presence_source is not None) == ("local_presence" in modes),
                  "source required only for Local Presence")
        source = pc.presence_source(args.presence_source) if args.presence_source else None
        current, new = pn.private_input(args.current_profile), pn.private_input(args.profile)
        managed = "managed_sftp" in modes
        storage = pc.selection(w, args.app_storage, args.managed_storage, source)
        env = pc.environment(managed, source, storage)
        target_env = env | {"RCONFIG_PORTABLE_NOTIFICATION_APPROVAL": pn.APPROVAL,
                            "RCONFIG_PORTABLE_NOTIFICATION_ENV_VOLUME": "managed_config" if managed else "app_config"}
        # Serialize maintenance commands in the selected release directory.
        # The volume sealer separately holds a nonblocking lock on the volume.
        fd = os.open(pc.ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            maintain(pc.Stack(args.project, env), pc.Stack(args.project, target_env, notifications=True),
                     modes, channels, current, new, args.apply)
        finally:
            os.close(fd)
    except pc.Refused as exc:
        print("PORTABLE_NOTIFICATION_MAINTENANCE=REFUSED: " + str(exc)
              + "; preserve profiles and any stopped roles", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, RecursionError, subprocess.SubprocessError):
        print("PORTABLE_NOTIFICATION_MAINTENANCE=REFUSED; preserve profiles and any stopped roles", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
