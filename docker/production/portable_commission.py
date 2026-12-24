#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Operator-side commissioning for the reviewed, loopback-only Managed profile.

Run from the trusted release on the Docker host. Never expose this CLI or
Docker authority to the web application. Plans are input, not authorization.
"""
import argparse
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "tools/f02"))
from portable.provision import MAX_INPUT, parse as parse_enrollment
from publisher.publish import Refused as EnrollmentRefused

BASE = "compose.portable.yaml"
OVERLAY = "compose.portable-managed.yaml"
APPROVAL = "managed-loopback-v1"
BASE_SERVICES = {"init", "bootstrap", "db", "redis", "app", "horizon", "scheduler"}
ROLES = ("app", "horizon", "scheduler", "sftp", "coordinator")
SETUP = {"managed-storage-init", "managed-config-init"}
IMAGE_VARS = ("RCONFIG_APP_IMAGE", "RCONFIG_INIT_IMAGE", "RCONFIG_DB_IMAGE",
              "RCONFIG_REDIS_IMAGE", "RCONFIG_SFTP_IMAGE")
PLAN_LIMIT = 65536


class Refused(Exception):
    pass


def demand(condition, reason):
    if not condition:
        raise Refused(reason)


def read_file(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        demand(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= limit, "invalid input file")
        raw = stream.read(limit + 1)
    demand(0 < len(raw) <= limit, "input too large")
    return raw


def unique(pairs):
    result = {}
    for key, value in pairs:
        demand(key not in result, "duplicate JSON field")
        result[key] = value
    return result


def keys(value, expected):
    demand(type(value) is dict and set(value) == set(expected), "unexpected plan schema")


def integer(value, low, high):
    return type(value) is int and low <= value <= high


def validate_plan(raw):
    plan = json.loads(raw, object_pairs_hook=unique)
    keys(plan, ("version", "plan_only", "applied", "workload", "resources", "recommendation"))
    demand(type(plan["version"]) is int and plan["version"] == 1
           and plan["plan_only"] is True and plan["applied"] is False, "not a version-1 unapplied plan")
    w = plan["workload"]
    limits = {"devices": 10000, "backups_per_device_per_day": 24,
              "average_backup_kib": 102400, "retention_days": 3650}
    keys(w, (*limits, "storage", "backup_modes", "notification_channels"))
    demand(all(integer(w[k], 1, high) for k, high in limits.items()), "invalid workload")
    demand(w["storage"] == "named_volume" and w["backup_modes"] == ["managed_sftp"]
           and w["notification_channels"] == [], "profile not yet supported; choose Managed SFTP only, named volume, no notifications")
    r = plan["resources"]
    flags = ("cpu_quota_observed", "memory_limit_observed")
    numbers = ("cpu_affinity_millicores", "cpu_quota_millicores", "cpu_visible_ceiling_millicores",
               "memory_visible_total_mib", "memory_visible_available_mib", "memory_limit_mib",
               "memory_visible_ceiling_mib", "application_storage_free_mib")
    keys(r, (*flags, *numbers))
    demand(all(type(r[k]) is bool for k in flags)
           and all(r[k] is None or integer(r[k], 0, (1 << 63) - 1) for k in numbers),
           "invalid resource observations")
    rec = plan["recommendation"]
    keys(rec, ("resource_tier", "native_workers_per_supervisor_hint", "estimated_payload_mib",
               "suggested_backup_space_mib", "application_storage_comparison", "selected_storage_requires_separate_check"))
    payload = (w["devices"] * w["backups_per_device_per_day"] * w["average_backup_kib"] * w["retention_days"] + 1023) // 1024
    demand(rec["resource_tier"] in ("unverified", "constrained", "compact", "balanced", "expanded")
           and integer(rec["native_workers_per_supervisor_hint"], 1, 5)
           and integer(rec["estimated_payload_mib"], payload, payload)
           and integer(rec["suggested_backup_space_mib"], payload * 2 + 5120, payload * 2 + 5120)
           and rec["application_storage_comparison"] in ("above_estimate", "below_estimate", "unverified")
           and rec["selected_storage_requires_separate_check"] is True, "invalid recommendations")
    # Recommendations are advisory only, never runtime limits or deletion settings.
    return w


def environment():
    # Ignore ambient Compose file/profile/project overrides and implicit .env.
    env = {k: v for k, v in os.environ.items() if not k.startswith("COMPOSE_")}
    demand(env.get("RCONFIG_PORTABLE_LAB_APPROVAL") == "loopback-only-v1", "reviewed portable lab not selected")
    for name in IMAGE_VARS:
        value = env.get(name, "")
        demand(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./:_@-]{0,255}", value), "missing or invalid reviewed image reference")
    env["RCONFIG_PORTABLE_MANAGED_APPROVAL"] = APPROVAL
    return env


class Stack:
    def __init__(self, project, env):
        demand(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", project), "invalid Compose project")
        self.project = project
        self.env = env
        self.prefix = ["docker", "compose", "--env-file", "/dev/null", "-p", project, "-f", str(ROOT / BASE)]
        self.managed = self.prefix + ["-f", str(ROOT / OVERLAY)]

    def command(self, args, stage, data=None, timeout=60):
        # Do not echo arbitrary Docker errors/configuration (may contain secrets).
        result = subprocess.run(args, cwd=ROOT, env=self.env, input=data,
                                stdin=subprocess.DEVNULL if data is None else None,
                                capture_output=True, timeout=timeout, check=False)
        demand(result.returncode == 0, stage + " refused")
        return result.stdout

    def compose(self, args, stage, managed=False, **kwargs):
        return self.command((self.managed if managed else self.prefix) + args, stage, **kwargs)

    def decode(self, args, stage):
        return json.loads(self.command(args, stage))

    def hashes(self, managed=False):
        result = {}
        # Both Compose v2 and v5 use a string flag; "*" explicitly means
        # all active services. Pass it as one argument without shell expansion.
        for line in self.compose(["config", "--hash=*"], "Compose config hash", managed).decode().splitlines():
            parts = line.split()
            demand(len(parts) == 2, "invalid Compose config hash output")
            name, digest = parts
            demand(name not in result and re.fullmatch(r"[0-9a-f]{64}", digest), "invalid Compose config hash")
            result[name] = digest
        return result

    def config(self, managed=False):
        args = (["--profile", "managed-setup"] if managed else []) + ["config", "--format", "json"]
        config = json.loads(self.compose(args, "Compose config", managed))
        services = config["services"]
        expected = BASE_SERVICES | set(ROLES) | SETUP if managed else BASE_SERVICES
        demand(set(services) == expected, "unexpected Compose services")
        demand(config["name"] == self.project and config["networks"]["backend"]["internal"] is True, "unexpected Compose project or network")
        for name, service in services.items():
            demand(not service.get("privileged") and service.get("pull_policy") == "never", "unexpected service privileges or pull policy")
            demand(all(v["type"] == "volume" or
                       (name == "redis" and v["type"] == "bind" and v["read_only"]
                        and v["source"] == str(ROOT / "docker/staging/redis-init.sh"))
                       for v in service.get("volumes", [])), "unexpected Compose mount")
            ports = service.get("ports", [])
            demand((name in ("app", "sftp") and len(ports) == 1 and ports[0]["host_ip"] == "127.0.0.1")
                   or (name not in ("app", "sftp") and not ports), "unexpected published ports")
        # No external volumes, custom driver, options or name aliases.
        for name, volume in config["volumes"].items():
            demand(volume.get("name") == self.project + "_" + name
                   and not volume.get("external") and not volume.get("driver_opts")
                   and volume.get("driver", "local") == "local", "unexpected volume configuration")
        return config

    def images(self, config):
        result = {}
        for name, svc in config["services"].items():
            info = self.decode(["docker", "image", "inspect", svc["image"]], "local image identity")
            demand(len(info) == 1 and re.fullmatch(r"sha256:[0-9a-f]{64}", info[0]["Id"]), "invalid local image identity")
            result[name] = info[0]["Id"]
        return result

    def volumes(self, config, required):
        names = set(self.command(["docker", "volume", "ls", "-q"], "list volumes").decode().splitlines())
        for logical, volume in config["volumes"].items():
            name = volume["name"]
            if name not in names:
                demand(logical not in required, "missing existing Compose volume")
                continue
            info = self.decode(["docker", "volume", "inspect", name], "volume identity")[0]
            labels = info.get("Labels") or {}
            demand(info["Driver"] == "local" and not info.get("Options")
                   and labels.get("com.docker.compose.project") == self.project
                   and labels.get("com.docker.compose.volume") == logical, "foreign or incompatible Compose volume")

    def snapshot(self, config, images, hashes, managed=False):
        ids = self.command(["docker", "ps", "-aq", "--filter",
                            "label=com.docker.compose.project=" + self.project], "list project").decode().splitlines()
        demand(bool(ids), "project is not bootstrapped")
        rows = self.decode(["docker", "inspect", "--type", "container", *ids], "inspect project")
        found = {}
        expected = BASE_SERVICES | set(ROLES) if managed else BASE_SERVICES
        for row in rows:
            labels = row["Config"]["Labels"]
            service = labels.get("com.docker.compose.service")
            demand(labels.get("com.docker.compose.project") == self.project and service in expected
                   and service not in found and labels.get("com.docker.compose.oneoff", "").lower() == "false",
                   "unexpected or duplicate project container")
            demand(row["Image"] == images[service], "local image identity differs: " + service)
            demand(labels.get("com.docker.compose.config-hash") == hashes[service],
                   "Compose config hash differs: " + service)
            if service in ("init", "bootstrap"):
                demand(row["State"]["Status"] == "exited" and row["State"]["ExitCode"] == 0, "bootstrap incomplete")
            else:
                demand(row["State"]["Status"] == "running" and row["State"]["Health"]["Status"] == "healthy", "project service not healthy")
            actual = {v["Destination"]: v for v in row["Mounts"]}
            for mount in config["services"][service].get("volumes", []):
                v = actual[mount["target"]]
                demand(v["Type"] == mount["type"] and v["RW"] == (not mount.get("read_only", False)),
                       "existing mount type or access differs")
                if mount["type"] == "volume":
                    demand(v["Name"] == config["volumes"][mount["source"]]["name"], "existing mount volume differs")
                else:
                    demand(v["Source"] == mount["source"], "existing bind mount differs")
            found[service] = row["Id"]
        demand(set(found) == expected, "incomplete project")
        return found

    def check_rules(self, policy, horizon):
        # Query only declared IDs and disabled state. Do not select device secrets.
        php = r'''
require "vendor/autoload.php";
Illuminate\Support\Env::disablePutenv();
$a = require "bootstrap/app.php";
$a->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
$db = Illuminate\Support\Facades\DB::class;
$pairs = json_decode(stream_get_contents(STDIN), true, 16, JSON_THROW_ON_ERROR);
if ($db::table("external_backup_rules")->where("enabled", 1)->exists()
    || $db::table("external_backup_check_runs")->where("status", "pending")->exists()) exit(1);
foreach ($pairs as $pair) {
    if (!$db::table("external_backup_rules as r")->join("tasks as t", "t.id", "=", "r.task_id")
        ->join("devices as d", "d.id", "=", "r.device_id")->where("r.id", $pair[1])
        ->where("r.device_id", $pair[0])->where("r.enabled", 0)->where("t.is_paused", 1)->exists()) exit(1);
}
echo "RULES_OK\n";
'''
        pairs = [[d["device"], d["rule"]] for d in policy["devices"]]
        result = self.command(["docker", "exec", "-i", "--user", "1000:33", horizon, "php", "-r", php],
                              "inactive enrolled rules", data=json.dumps(pairs).encode())
        demand(result == b"RULES_OK\n", "enrolled rules not confirmed")

    def commission(self, policy, raw, apply):
        base, managed = self.config(), self.config(True)
        base_images, managed_images = self.images(base), self.images(managed)
        base_hashes, managed_hashes = self.hashes(), self.hashes(True)
        demand(BASE_SERVICES <= set(base_hashes) and BASE_SERVICES | set(ROLES) <= set(managed_hashes), "incomplete config hashes")
        self.volumes(managed, set(base["volumes"]))
        # A repeat with an exactly healthy Managed stack verifies the sealed
        # enrollment but does not recreate running services. Partial runtime
        # transitions are refused for reviewed recovery, never reset.
        try:
            before = self.snapshot(base, base_images, base_hashes)
            already = False
        except Refused as dormant_error:
            try:
                before = self.snapshot(managed, managed_images, managed_hashes, True)
            except Refused as managed_error:
                raise Refused("dormant: " + str(dormant_error) + "; managed: " + str(managed_error)) from None
            already = True
        self.check_rules(policy, before["horizon"])
        print("PORTABLE_COMMISSION_CHECK=PASS", flush=True)
        if not apply:
            return
        self.compose(["run", "--rm", "--no-deps", "-T", "managed-storage-init", "init"],
                     "sealed Managed storage initialization", True, data=raw, timeout=180)
        self.compose(["run", "--rm", "--no-deps", "-T", "managed-config-init"],
                     "sealed Managed config initialization", True, timeout=180)
        demand(self.images(managed) == managed_images, "image identity changed")
        if not already:
            demand(self.snapshot(base, base_images, base_hashes) == before, "project changed during setup")
            self.compose(["up", "-d", "--no-deps", "--force-recreate", "--wait", "--wait-timeout", "180", *ROLES],
                         "Managed service startup", True, timeout=420)
        after = self.snapshot(managed, managed_images, managed_hashes, True)
        demand(all(before[name] == after[name] for name in ("init", "bootstrap", "db", "redis")),
               "infrastructure unexpectedly recreated")
        if already:
            demand(before == after, "repeat apply unexpectedly recreated service")
        self.check_rules(policy, after["horizon"])
        self.volumes(managed, set(managed["volumes"]))
        print("PORTABLE_COMMISSION_APPLY=PASS (rules and device approvals unchanged)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--enrollment", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="read-only preflight (default)")
    mode.add_argument("--apply", action="store_true", help="initialize Managed volumes and start reviewed lab services")
    parser.add_argument("--approval", choices=[APPROVAL])
    args = parser.parse_args()
    try:
        demand(not args.apply or args.approval == APPROVAL, "explicit Managed lab approval required")
        w = validate_plan(read_file(args.plan, PLAN_LIMIT))
        raw = read_file(args.enrollment, MAX_INPUT)
        policy = parse_enrollment(raw)
        demand(len(policy["devices"]) <= w["devices"], "enrollment exceeds planned device count")
        Stack(args.project, environment()).commission(policy, raw, args.apply)
    except Refused as exc:
        print("PORTABLE_COMMISSION=REFUSED: " + str(exc), file=sys.stderr)
        return 1
    except (EnrollmentRefused, OSError, ValueError, KeyError, TypeError, RecursionError, subprocess.SubprocessError):
        print("PORTABLE_COMMISSION=REFUSED: invalid input or incomplete operation", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
