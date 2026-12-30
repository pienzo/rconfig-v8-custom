#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Operator-side commissioning for the reviewed portable profiles.

Run from the trusted release on the Docker host. Never expose this CLI or
Docker authority to the web application. Plans are input, not authorization.
"""
import argparse
import hashlib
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
from portable.provision import (MAX_INPUT, parse as parse_enrollment, serialized, ingress_selection,
                                INGRESS_APPROVAL, INGRESS_APPROVAL_VAR, INGRESS_BIND_VAR, INGRESS_PORT_VAR)
from publisher.publish import Refused as EnrollmentRefused
import portable_tls
from provision import Refused as TLSRefused

BASE = "compose.portable.yaml"
TRUSTED_TLS = "compose.portable-trusted-tls.yaml"
OVERLAY = "compose.portable-managed.yaml"
MANAGED_INGRESS = "compose.portable-managed-ingress.yaml"
NATIVE = "compose.portable-native.yaml"
PRESENCE = "compose.portable-presence.yaml"
NOTIFICATIONS = "compose.portable-notifications.yaml"
STORAGE_OVERLAYS = {"storage": "compose.portable-app-storage.yaml",
                    "managed_data": "compose.portable-managed-storage.yaml"}
STORAGE_VARS = {"storage": "RCONFIG_PORTABLE_APP_STORAGE",
                "managed_data": "RCONFIG_PORTABLE_MANAGED_STORAGE"}
STORAGE_TARGET = "/var/www/html/rconfig/storage"
NOTIFICATION_SETUP = {"notification-config-init"}
PRESENCE_TARGET = "/run/rconfig-local-presence"
PRESENCE_APPROVAL = "presence-loopback-v1"
PRESENCE_ROLES = ("app", "horizon", "scheduler")
PRESENCE_SETUP = {"presence-source-check", "presence-config-init"}
APPROVAL = "managed-loopback-v1"
APPROVALS = {
    (True, False, False): APPROVAL,
    (False, True, False): "native-loopback-v1",
    (True, True, False): "managed-native-loopback-v1",
    (False, False, True): PRESENCE_APPROVAL,
    (True, False, True): "managed-presence-loopback-v1",
    (False, True, True): "native-presence-loopback-v1",
    (True, True, True): "managed-native-presence-loopback-v1",
}
BASE_SERVICES = frozenset({"init", "bootstrap", "db", "redis", "app", "horizon", "scheduler"})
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


def validate_plan(raw, *, allow_notifications=False):
    plan = json.loads(raw, object_pairs_hook=unique)
    keys(plan, ("version", "plan_only", "applied", "workload", "resources", "recommendation"))
    demand(type(plan["version"]) is int and plan["version"] == 1
           and plan["plan_only"] is True and plan["applied"] is False, "not a version-1 unapplied plan")
    w = plan["workload"]
    limits = {"devices": 10000, "backups_per_device_per_day": 24,
              "average_backup_kib": 102400, "retention_days": 3650}
    keys(w, (*limits, "storage", "backup_modes", "notification_channels"))
    demand(all(integer(w[k], 1, high) for k, high in limits.items()), "invalid workload")
    modes = w["backup_modes"]
    demand(type(modes) is list and 1 <= len(modes) <= 3
           and all(m in ("native", "managed_sftp", "local_presence") for m in modes)
           and len(set(modes)) == len(modes),
           "unsupported backup modes")
    channels = w["notification_channels"]
    demand(type(channels) is list and all(c in ("email", "telegram", "whatsapp") for c in channels)
           and len(set(channels)) == len(channels)
           and (allow_notifications or not channels), "unsupported notification selection")
    demand(w["storage"] in ("named_volume", "existing_directory"), "unsupported storage preference")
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


def environment(managed=True, source=None, storage=None):
    # Ignore ambient Compose file/profile/project overrides and implicit .env.
    env = {k: v for k, v in os.environ.items() if not k.startswith("COMPOSE_")
           and k not in (*STORAGE_VARS.values(), "RCONFIG_PRESENCE_SOURCE", "RCONFIG_PORTABLE_PRESENCE_APPROVAL",
                         "RCONFIG_PORTABLE_NOTIFICATION_APPROVAL", "RCONFIG_PORTABLE_NOTIFICATION_ENV_VOLUME")}
    approval = env.get("RCONFIG_PORTABLE_LAB_APPROVAL")
    demand(approval in ("loopback-only-v1", portable_tls.APPROVAL), "reviewed portable profile not selected")
    if approval == portable_tls.APPROVAL:
        tls_selection(env)
    else:
        for name in portable_tls.VARS:
            env.pop(name, None)
    managed_ingress(env)
    for name in IMAGE_VARS if managed else IMAGE_VARS[:-1]:
        value = env.get(name, "")
        demand(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./:_@-]{0,255}", value), "missing or invalid reviewed image reference")
    env["RCONFIG_PORTABLE_MANAGED_APPROVAL"] = APPROVAL
    if source is not None:
        env["RCONFIG_PRESENCE_SOURCE"] = str(source)
        env["RCONFIG_PORTABLE_PRESENCE_APPROVAL"] = PRESENCE_APPROVAL
    for logical, path in (storage or {}).items():
        env[STORAGE_VARS[logical]] = str(path)
    return env


def managed_ingress(env):
    try:
        return ingress_selection(env)
    except (EnrollmentRefused, ValueError, TypeError):
        raise Refused("invalid explicit Managed SFTP network endpoint") from None


def overlaps(a, b):
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def tls_selection(env):
    try:
        portable_tls.endpoint(env["RCONFIG_PORTABLE_TLS_ORIGIN"], env["RCONFIG_HTTPS_BIND_IP"],
                              env["RCONFIG_HTTPS_PORT"])
        path = Path(env["RCONFIG_PORTABLE_TLS_SOURCE"])
        info = path.lstat()
        demand(path.is_absolute() and path.resolve(strict=True) == path
               and not any(ord(c) < 32 or ord(c) == 127 for c in str(path))
               and stat.S_ISDIR(info.st_mode) and info.st_uid == info.st_gid == 0
               and stat.S_IMODE(info.st_mode) == 0o700,
               "TLS source must be a dedicated canonical root:root 0700 directory")
        protected = (ROOT, Path("/proc"), Path("/sys"), Path("/dev"), Path("/run"),
                     Path("/root/.ssh"), Path("/etc/ssh"), Path("/etc/ssl/private"),
                     Path("/var/lib/docker"), Path("/var/lib/containerd"))
        demand(not any(overlaps(path, p) for p in protected)
               and path not in map(Path, ("/", "/root", "/home", "/usr", "/var", "/opt", "/etc", "/tmp", "/mnt", "/srv")),
               "TLS source overlaps protected system or release paths")
        return path
    except (TLSRefused, KeyError, ValueError, OSError):
        raise Refused("invalid explicit trusted TLS selection") from None


def presence_source(path):
    # The operator explicitly chooses a dedicated backup folder, not a path
    # from the web plan. Never create it, follow symlinks or change its mode.
    demand(path.is_absolute() and path.resolve(strict=True) == path and path.is_dir()
           and not any(ord(c) < 32 or ord(c) == 127 for c in str(path)),
           "source must be an existing canonical absolute directory")
    protected = (ROOT, Path("/etc"), Path("/proc"), Path("/sys"), Path("/dev"),
                 Path("/run"), Path("/var/lib/docker"), Path("/var/lib/containerd"),
                 Path("/root/.ssh"))
    demand(not any(overlaps(path, p) for p in protected)
           and str(path) not in ("/root", "/home", "/usr", "/var", "/opt", "/tmp", "/mnt", "/srv"),
           "source overlaps protected system or release paths")
    return path


def writable_source(path):
    presence_source(path)
    demand(not any(overlaps(path, p) for p in (Path("/bin"), Path("/sbin"), Path("/lib"),
               Path("/lib64"), Path("/boot"), Path("/usr"), Path("/etc"), Path("/var/lib/docker"),
               Path("/var/log"), Path("/var/cache"), Path("/var/spool"))),
           "storage overlaps protected system paths")
    demand(path != Path("/var/lib") and not any(c in str(path) for c in ("\\", "\x00")),
           "invalid writable storage path")
    # Refuse nested host mounts; the named bind must map exactly one directory tree.
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        target = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), line.split()[4]))
        demand(not (target != path and target.is_relative_to(path)), "nested host mount under writable storage")
    return path


def storage_paths(app, managed, presence=None):
    paths = {k: writable_source(p) for k, p in (("storage", app), ("managed_data", managed)) if p is not None}
    all_paths = list(paths.values()) + ([presence] if presence is not None else [])
    for i, first in enumerate(all_paths):
        for other in all_paths[i+1:]:
            a, b = first.stat(), other.stat()
            demand(not overlaps(first, other) and (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino),
                   "selected storage or presence directories overlap")
    return paths


def selection(workload, app, managed, presence):
    paths = storage_paths(app, managed, presence)
    demand("managed_data" not in paths or "managed_sftp" in workload["backup_modes"],
           "Managed storage supplied without Managed SFTP")
    if workload["storage"] == "named_volume":
        demand(not paths, "named-volume plan does not authorize writable bind storage")
    else:
        demand(bool(paths) or workload["backup_modes"] == ["local_presence"],
               "existing-directory plan requires explicit writable storage selection")
    return paths


def fresh_storage(path):
    info = path.stat()
    demand(info.st_uid == info.st_gid == 0 and stat.S_IMODE(info.st_mode) == 0o755
           and not any(path.iterdir()), "fresh storage must be an empty dedicated root:root 0755 directory")


def driver_options(path):
    return {"type": "none", "o": "bind", "device": str(path)} if path is not None else {}


class Stack:
    def __init__(self, project, env, notifications=False):
        demand(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", project), "invalid Compose project")
        self.project = project
        self.env = env
        self.notifications = notifications
        self.sftp_ingress = managed_ingress(env)
        self.source = Path(env["RCONFIG_PRESENCE_SOURCE"]) if "RCONFIG_PRESENCE_SOURCE" in env else None
        self.storage = storage_paths(*(Path(env[STORAGE_VARS[k]]) if STORAGE_VARS[k] in env else None
                                       for k in ("storage", "managed_data")), self.source)
        self.tls_source = tls_selection(env) if env.get("RCONFIG_PORTABLE_LAB_APPROVAL") == portable_tls.APPROVAL else None
        if self.tls_source is not None:
            demand(not any(overlaps(self.tls_source, path) for path in
                           list(self.storage.values()) + ([self.source] if self.source else [])),
                   "TLS source overlaps selected storage")
        self.storage_identity = None
        self.prefix = ["docker", "compose", "--env-file", "/dev/null", "-p", project, "-f", str(ROOT / BASE)]
        if "storage" in self.storage:
            self.prefix += ["-f", str(ROOT / STORAGE_OVERLAYS["storage"])]
        if self.tls_source is not None:
            self.prefix += ["-f", str(ROOT / TRUSTED_TLS)]
        self.managed = self.prefix + ["-f", str(ROOT / OVERLAY)]
        if "managed_data" in self.storage:
            self.managed += ["-f", str(ROOT / STORAGE_OVERLAYS["managed_data"])]
        if self.sftp_ingress is not None:
            self.managed += ["-f", str(ROOT / MANAGED_INGRESS)]

    def command(self, args, stage, data=None, timeout=60):
        # Do not echo arbitrary Docker errors/configuration (may contain secrets).
        result = subprocess.run(args, cwd=ROOT, env=self.env, input=data,
                                stdin=subprocess.DEVNULL if data is None else None,
                                capture_output=True, timeout=timeout, check=False)
        demand(result.returncode == 0, stage + " refused")
        return result.stdout

    def compose(self, args, stage, managed=False, native=False, presence=False, **kwargs):
        prefix = self.managed if managed else self.prefix
        if native:
            prefix = prefix + ["-f", str(ROOT / NATIVE)]
        if presence:
            prefix = prefix + ["-f", str(ROOT / PRESENCE)]
        if self.notifications:
            prefix = prefix + ["-f", str(ROOT / NOTIFICATIONS)]
        return self.command(prefix + args, stage, **kwargs)

    def decode(self, args, stage):
        return json.loads(self.command(args, stage))

    def hashes(self, managed=False, native=False, presence=False):
        result = {}
        # Both Compose v2 and v5 use a string flag; "*" explicitly means
        # all active services. Pass it as one argument without shell expansion.
        for line in self.compose(["config", "--hash=*"], "Compose config hash", managed, native, presence).decode().splitlines():
            parts = line.split()
            demand(len(parts) == 2, "invalid Compose config hash output")
            name, digest = parts
            demand(name not in result and re.fullmatch(r"[0-9a-f]{64}", digest), "invalid Compose config hash")
            result[name] = digest
        return result

    def config(self, managed=False, native=False, presence=False):
        args = (["--profile", "managed-setup"] if managed else [])
        if presence:
            args += ["--profile", "presence-setup"]
        if self.notifications:
            args += ["--profile", "notification-setup"]
        args += ["config", "--format", "json"]
        config = json.loads(self.compose(args, "Compose config", managed, native, presence))
        services = config["services"]
        expected = (BASE_SERVICES | set(ROLES) | SETUP if managed else BASE_SERVICES)
        if presence:
            expected |= PRESENCE_SETUP
        if self.notifications:
            expected |= NOTIFICATION_SETUP
        demand(set(services) == expected, "unexpected Compose services")
        networks = {"backend": True, "ingress": False}
        if native or self.notifications:
            networks["device_egress"] = False
        demand(config["name"] == self.project and set(config["networks"]) == set(networks),
               "unexpected Compose project or networks")
        for name, internal in networks.items():
            n = config["networks"][name]
            demand(n.get("internal", False) is internal and n.get("driver") == "bridge"
                   and n.get("name") == self.project + "_" + name and not n.get("external"),
                   "unexpected network definition")
        for name, service in services.items():
            expected_networks = (set() if name == "init" or name in SETUP | PRESENCE_SETUP | NOTIFICATION_SETUP else
                                 {"backend", "ingress"} if name == "app" else
                                 {"ingress"} if name == "sftp" else
                                 {"backend", "device_egress"} if name == "horizon" and (native or self.notifications) else {"backend"})
            demand(set(service.get("networks", {})) == expected_networks, "unexpected service networks")
            if name == "horizon" and (native or self.notifications):
                demand(service["networks"]["device_egress"].get("gw_priority") == 1, "unexpected native gateway priority")
            demand(not service.get("privileged") and service.get("pull_policy") == "never", "unexpected service privileges or pull policy")
            demand(all(v["type"] == "volume" or
                       (name == "redis" and v["type"] == "bind" and v["read_only"]
                        and v["source"] == str(ROOT / "docker/staging/redis-init.sh"))
                       or (self.tls_source is not None and name == "init" and v["type"] == "bind"
                           and v["source"] == str(self.tls_source) and v["target"] == portable_tls.TARGET
                           and v.get("read_only") is True
                           and v.get("bind", {}).get("create_host_path") is False
                           and v.get("bind", {}).get("propagation") == "rprivate")
                       or (presence and name in ("horizon", "presence-source-check")
                           and self.source is not None and v["type"] == "bind"
                           and v["source"] == str(self.source) and v["target"] == PRESENCE_TARGET
                           and v.get("read_only") is True
                           and v.get("bind", {}).get("create_host_path") is False
                           and v.get("bind", {}).get("propagation") == "rprivate")
                       for v in service.get("volumes", [])), "unexpected Compose mount")
            tls_mounts = [v for v in service.get("volumes", []) if v["target"] == portable_tls.TARGET]
            demand(len(tls_mounts) == int(self.tls_source is not None and name == "init"),
                   "unexpected TLS source access")
            if tls_mounts:
                demand(tls_mounts[0]["type"] == "bind" and service.get("network_mode") == "none"
                       and all(service["environment"].get(k) == self.env[k]
                               for k in ("RCONFIG_PORTABLE_LAB_APPROVAL", "RCONFIG_PORTABLE_TLS_ORIGIN",
                                         "RCONFIG_HTTPS_BIND_IP", "RCONFIG_HTTPS_PORT")),
                       "unexpected trusted TLS initializer configuration")
            if presence:
                mounts = {v["target"]: v for v in service.get("volumes", [])}
                demand((PRESENCE_TARGET in mounts) == (name in ("horizon", "presence-source-check")),
                       "presence source must be worker/preflight only")
                seal = mounts.get("/run/rconfig-presence")
                demand((seal is not None) == (name in (*PRESENCE_ROLES, "presence-config-init")),
                       "unexpected presence approval volume")
                if seal is not None:
                    demand(seal["type"] == "volume" and seal["source"] == "presence_approval"
                           and seal.get("read_only", False) == (name != "presence-config-init"),
                           "unexpected presence approval access")
            if self.notifications:
                mounts = {v["target"]: v for v in service.get("volumes", [])}
                target = "/run/rconfig-notification-init/config" if name in NOTIFICATION_SETUP else "/run/rconfig-notifications"
                seal = mounts.get(target)
                demand((seal is not None) == (name in PRESENCE_ROLES or name in NOTIFICATION_SETUP),
                       "unexpected notification volume access")
                if seal is not None:
                    demand(seal["type"] == "volume" and seal["source"] == "notification_config"
                           and seal.get("read_only", False) == (name not in NOTIFICATION_SETUP),
                           "unexpected notification volume mode")
                if name in NOTIFICATION_SETUP:
                    base = mounts.get("/run/rconfig-notification-init/base")
                    demand(set(mounts) == {target, "/run/rconfig-notification-init/base"} and base
                           and base["type"] == "volume" and base["source"] == ("managed_config" if managed else "app_config")
                           and base.get("read_only") is True and service.get("network_mode") == "none",
                           "unexpected notification initializer access")
                demand(all(v["source"] != "notification_config" or v is seal for v in mounts.values()),
                       "unexpected extra notification volume mount")
            ports = service.get("ports", [])
            bind = self.env["RCONFIG_HTTPS_BIND_IP"] if self.tls_source is not None and name == "app" else "127.0.0.1"
            if name == "sftp" and self.sftp_ingress is not None:
                bind = self.sftp_ingress[0]
            demand((name in ("app", "sftp") and len(ports) == 1 and ports[0]["host_ip"] == bind)
                   or (name not in ("app", "sftp") and not ports), "unexpected published ports")
            if self.tls_source is not None and name == "app":
                demand(ports[0]["target"] == 8443 and str(ports[0]["published"]) == self.env["RCONFIG_HTTPS_PORT"]
                       and ports[0]["protocol"] == "tcp"
                       and all(service["environment"].get(k) == self.env[k]
                               for k in ("RCONFIG_HTTPS_BIND_IP", "RCONFIG_HTTPS_PORT")),
                       "unexpected trusted HTTPS binding")
            if name == "sftp" and self.sftp_ingress is not None:
                address, port = self.sftp_ingress
                demand(ports[0]["target"] == 2222 and str(ports[0]["published"]) == port
                       and ports[0]["protocol"] == "tcp"
                       and all(service["environment"].get(k) == v for k, v in
                               ((INGRESS_APPROVAL_VAR, INGRESS_APPROVAL),
                                (INGRESS_BIND_VAR, address), (INGRESS_PORT_VAR, port))),
                       "unexpected Managed SFTP network binding")
                app_port = services["app"]["ports"][0]
                demand((app_port["host_ip"], str(app_port["published"])) != (address, port),
                       "HTTPS and SFTP endpoints collide")
        # Only the two reviewed data volumes may use the exact local bind driver.
        for name, volume in config["volumes"].items():
            demand(volume.get("name") == self.project + "_" + name
                   and not volume.get("external")
                   and (volume.get("driver_opts") or {}) == driver_options(self.storage.get(name))
                   and volume.get("driver", "local") == "local", "unexpected volume configuration")
        demand(all(k in config["volumes"] for k in self.storage if k != "managed_data" or managed),
               "selected storage volume absent")
        return config

    def images(self, config):
        result = {}
        for name, svc in config["services"].items():
            info = self.decode(["docker", "image", "inspect", svc["image"]], "local image identity")
            demand(len(info) == 1 and re.fullmatch(r"sha256:[0-9a-f]{64}", info[0]["Id"]), "invalid local image identity")
            result[name] = info[0]["Id"]
        return result

    def storage_guard(self):
        if self.tls_source is not None:
            demand(tls_selection(self.env) == self.tls_source
                   and not overlaps(self.tls_source, self.local_docker_root()),
                   "TLS source overlaps Docker storage")
            info = self.tls_source.stat()
            for other in list(self.storage.values()) + ([self.source] if self.source else []):
                alternate = other.stat()
                demand((info.st_dev, info.st_ino) != (alternate.st_dev, alternate.st_ino),
                       "TLS source aliases selected storage")
        if not self.storage:
            return
        storage_paths(self.storage.get("storage"), self.storage.get("managed_data"), self.source)
        root = self.local_docker_root()
        identities = {}
        for logical, path in self.storage.items():
            demand(not overlaps(path, root), "selected directory overlaps Docker storage")
            info = path.stat()
            identities[logical] = (info.st_dev, info.st_ino)
        demand(self.storage_identity is None or identities == self.storage_identity,
               "selected writable storage identity changed")
        self.storage_identity = identities

    def refuse_foreign_binding(self, device):
        if not isinstance(device, str) or not device.startswith("/"):
            return
        alternate = Path(device).resolve()
        for path in self.storage.values():
            demand(not overlaps(path, alternate), "selected directory overlaps another Docker mount")
            if alternate.is_dir():
                a, b = path.stat(), alternate.stat()
                demand((a.st_dev, a.st_ino) != (b.st_dev, b.st_ino),
                       "selected directory aliases another Docker mount")

    def foreign_mount_guard(self):
        # Also check existing direct binds on this host (including stopped
        # containers), not only the named volume inventory.
        ids = self.command(["docker", "ps", "-aq"], "existing container mounts").decode().splitlines()
        for offset in range(0, len(ids), 50):
            for row in self.decode(["docker", "inspect", "--type", "container", *ids[offset:offset+50]],
                                   "existing container mount identity"):
                for mount in row.get("Mounts", []):
                    if mount.get("Type") == "bind":
                        self.refuse_foreign_binding(mount.get("Source"))

    def volumes(self, config, required):
        self.storage_guard()
        names = set(self.command(["docker", "volume", "ls", "-q"], "list volumes").decode().splitlines())
        for logical, volume in config["volumes"].items():
            name = volume["name"]
            if name not in names:
                demand(logical not in required, "missing existing Compose volume")
                if logical in self.storage:
                    fresh_storage(self.storage[logical])
                continue
            rows = self.decode(["docker", "volume", "inspect", name], "volume identity")
            demand(len(rows) == 1, "ambiguous volume identity")
            info = rows[0]
            labels = info.get("Labels") or {}
            demand(info["Driver"] == "local" and (info.get("Options") or {}) == driver_options(self.storage.get(logical))
                   and labels.get("com.docker.compose.project") == self.project
                   and labels.get("com.docker.compose.volume") == logical, "foreign or incompatible Compose volume")
        if self.storage:
            # Refuse aliases to other Docker bind-backed volumes, including
            # overlapping non-project paths. No inspection of file contents.
            selected = {self.project + "_" + k for k in self.storage}
            for offset in range(0, len(names - selected), 50):
                batch = sorted(names - selected)[offset:offset+50]
                for info in self.decode(["docker", "volume", "inspect", *batch], "foreign volume identity"):
                    self.refuse_foreign_binding((info.get("Options") or {}).get("device", ""))
            self.foreign_mount_guard()

    def verify_storage_mounts(self, containers, managed, stopped=False):
        self.storage_guard()
        checks = []
        if "storage" in self.storage:
            checks.append(("horizon", STORAGE_TARGET, self.storage["storage"]))
            if managed:
                checks.append(("coordinator", STORAGE_TARGET, self.storage["storage"]))
        if managed and "managed_data" in self.storage:
            root = self.storage["managed_data"]
            checks += [("coordinator", "/var/lib/rconfig-f02", root),
                       ("horizon", "/run/rconfig-f02/published", root / "published"),
                       ("sftp", "/var/lib/rconfig-f02/quarantine", root / "quarantine")]
        for role, target, source in checks:
            if stopped and role == "horizon":
                continue
            info = source.stat()
            actual = self.command(["docker", "exec", containers[role], "stat", "-c", "%d:%i", target],
                                  "writable storage mount identity")
            demand(actual == f"{info.st_dev}:{info.st_ino}\n".encode(), "writable storage differs from selected host directory")

    def networks(self, config, required, horizon=None):
        names = set(self.command(["docker", "network", "ls", "--format", "{{.Name}}"],
                                 "list networks").decode().splitlines())
        for logical, network in config["networks"].items():
            name = network["name"]
            if name not in names:
                demand(logical not in required, "missing existing Compose network")
                continue
            info = self.decode(["docker", "network", "inspect", name], "network identity")
            demand(len(info) == 1, "ambiguous network identity")
            info = info[0]
            labels = info.get("Labels") or {}
            demand(info["Driver"] == "bridge" and info["Internal"] is network.get("internal", False)
                   and labels.get("com.docker.compose.project") == self.project
                   and labels.get("com.docker.compose.network") == logical, "foreign or incompatible Compose network")
            if logical == "device_egress" and horizon is not None:
                demand(set(info.get("Containers") or {}) == ({horizon} if horizon else set()),
                       "unexpected native network endpoints")

    def snapshot(self, config, images, hashes, managed=False, *, stopped=False):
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
            elif stopped and service in PRESENCE_ROLES:
                demand(row["State"]["Status"] == "exited" and row["State"]["ExitCode"] == 0
                       and not row["State"].get("OOMKilled"), "maintenance roles must be cleanly stopped")
            else:
                demand(row["State"]["Status"] == "running" and row["State"]["Health"]["Status"] == "healthy", "project service not healthy")
                expected_networks = {config["networks"][n]["name"] for n in config["services"][service].get("networks", {})}
                demand(set(row["NetworkSettings"]["Networks"]) == expected_networks,
                       "existing service networks differ: " + service)
            actual = {v["Destination"]: v for v in row["Mounts"]}
            if self.tls_source is not None:
                demand(all(v["Source"] != str(self.tls_source) or
                           (service == "init" and v["Destination"] == portable_tls.TARGET and not v["RW"])
                           for v in actual.values()), "unexpected TLS source mount")
                if service == "app":
                    demand(row["HostConfig"]["PortBindings"] ==
                           {"8443/tcp": [{"HostIp": self.env["RCONFIG_HTTPS_BIND_IP"],
                                          "HostPort": self.env["RCONFIG_HTTPS_PORT"]}]},
                           "existing trusted HTTPS binding differs")
            if service == "sftp" and self.sftp_ingress is not None:
                address, port = self.sftp_ingress
                demand(row["HostConfig"]["PortBindings"] ==
                       {"2222/tcp": [{"HostIp": address, "HostPort": port}]},
                       "existing Managed SFTP network binding differs")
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
        if self.storage:
            self.verify_storage_mounts(found, managed, stopped)
        return found

    def local_docker_root(self):
        host = self.env.get("DOCKER_HOST")
        if not host or self.env.get("DOCKER_CONTEXT"):
            host = self.command(["docker", "context", "inspect", "--format",
                                 '{{(index .Endpoints "docker").Host}}'],
                                "local Docker context").decode().strip()
        demand(host.startswith("unix://"), "existing-directory storage requires the local Linux Docker daemon")
        data_root = Path(self.command(["docker", "info", "--format", "{{.DockerRootDir}}"],
                                      "Docker storage identity").decode().strip())
        demand(data_root.is_absolute(), "invalid Docker storage identity")
        return data_root.resolve()

    def source_identity(self):
        demand(self.source is not None, "explicit Local Presence source required")
        presence_source(self.source)
        demand(not overlaps(self.source, self.local_docker_root()), "source overlaps Docker storage")
        st = self.source.stat()
        return f"{st.st_dev}:{st.st_ino}\n".encode()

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
    || $db::table("external_backup_check_runs")->where("status", "pending")->exists()
    || $db::table("local_backup_presence_rules")->where("enabled", 1)->exists()
    || $db::table("local_backup_presence_runs")->where("status", "pending")->exists()
    || $db::table("local_backup_presence_manual_sessions")->whereNotIn("status", ["present", "absent", "error"])->exists()) exit(1);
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

    def check_native_work(self, horizon):
        # Do not recreate a worker with active user schedules or queued/reserved
        # native jobs. The operator must also avoid concurrent manual dispatch.
        php = r'''
require "vendor/autoload.php";
Illuminate\Support\Env::disablePutenv();
$a = require "bootstrap/app.php";
$a->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
if (Illuminate\Support\Facades\DB::table("tasks")->where("is_system", 0)->where("is_paused", 0)->exists()) exit(1);
$seen = [];
foreach (config("horizon.environments.production", []) as $supervisor) {
    foreach ($supervisor["queue"] as $queue) {
        $seen[] = $queue;
        if ($queue !== "ExternalBackupChecks"
            && Illuminate\Support\Facades\Queue::connection($supervisor["connection"])->size($queue) !== 0) exit(1);
    }
}
if (array_diff(["TaskDownloadQueue", "ManualDownloadQueue", "TaskSnippetQueue"], $seen)) exit(1);
echo "NATIVE_IDLE\n";
'''
        result = self.command(["docker", "exec", "--user", "1000:33", horizon, "php", "-r", php],
                              "inactive user tasks and drained native queues")
        demand(result == b"NATIVE_IDLE\n", "native work not quiescent")

    def verify_enrollment(self, policy, sftp):
        # The installed transport exposes its canonical enrollment in a
        # root-only read-only mount. Compare a digest, never read keys to logs.
        path = "/run/rconfig-f02/enrollment.json"
        expected = hashlib.sha256(serialized(policy)).hexdigest()
        observed = self.command(["docker", "exec", "--user", "0:0", sftp,
                                 "sha256sum", path], "existing enrollment identity")
        demand(observed == f"{expected}  {path}\n".encode(), "existing enrollment differs")

    def commission(self, policy, raw, apply, target_managed=True, target_native=False, target_presence=False,
                   *, verify_existing=False):
        target = (target_managed, target_native, target_presence)
        source_id = self.source_identity() if target_presence else None
        demand(target in APPROVALS, "unsupported target profile")
        # Only additive transitions are allowed. Match the exact current
        # configuration against the target or one of its supported subsets.
        profiles = [mode for mask in range(8)
                    if all(not (mask & (1 << bit)) or enabled for bit, enabled in enumerate(target))
                    for mode in [tuple(bool(mask & (1 << bit)) for bit in range(3))]]
        # A sealed notification profile is an exact terminal setup state, not
        # an authorization to change its backup modes or downgrade the stack.
        if self.notifications:
            profiles = [target]
        states = {}
        for profile in profiles:
            cfg = self.config(*profile)
            images, hashes = self.images(cfg), self.hashes(*profile)
            required = BASE_SERVICES | (set(ROLES) if profile[0] else set())
            demand(required <= set(hashes), "incomplete config hashes")
            states[profile] = (cfg, images, hashes)
        cfg, images, hashes = states[target]
        base = cfg if self.notifications else states[(False, False, False)][0]
        self.volumes(cfg, set(base["volumes"]))
        self.networks(cfg, set(base["networks"]))
        errors = []
        for current in profiles:
            try:
                before = self.snapshot(*states[current], current[0])
                break
            except Refused as exc:
                errors.append(str(exc))
        else:
            raise Refused("no matching additive source profile: " + "; ".join(errors))
        self.networks(cfg, set(states[current][0]["networks"]),
                      before["horizon"] if current[1] or self.notifications else "")
        self.check_rules(policy, before["horizon"])
        if verify_existing and current[0]:
            self.verify_enrollment(policy, before["sftp"])
        if self.notifications or ((target_native or target_presence) and current != target):
            self.check_native_work(before["horizon"])
        print("PORTABLE_COMMISSION_CHECK=PASS", flush=True)
        if not apply:
            return

        if target_presence:
            observed = self.compose(["run", "--rm", "--no-deps", "-T", "presence-source-check"],
                                    "unprivileged read-only presence source preflight", *target, timeout=180)
            demand(observed == source_id and self.source_identity() == source_id,
                   "presence source identity changed or differs from local host")
            self.compose(["run", "--rm", "--no-deps", "-T", "presence-config-init"],
                         "sealed Local Presence approval", *target, timeout=180)
        if target_managed:
            # Even a repeat verifies the sealed policy, without creating or
            # recreating any healthy runtime containers.
            self.compose(["run", "--rm", "--no-deps", "-T", "managed-storage-init", "init"],
                         "sealed Managed storage initialization", *target, data=raw, timeout=180)
            self.compose(["run", "--rm", "--no-deps", "-T", "managed-config-init"],
                         "sealed Managed config initialization", *target, timeout=180)
        demand(self.images(cfg) == images, "image identity changed")
        if current != target:
            demand(self.snapshot(*states[current], current[0]) == before, "project changed during setup")
            self.networks(cfg, set(states[current][0]["networks"]),
                          before["horizon"] if current[1] else "")
            self.check_rules(policy, before["horizon"])
            if target_native or target_presence:
                self.check_native_work(before["horizon"])
            if target_presence:
                demand(self.source_identity() == source_id, "presence source identity changed during setup")
            recreate = (ROLES if target_managed and not current[0] else
                        PRESENCE_ROLES if target_presence and not current[2] else ("horizon",))
            self.compose(["up", "-d", "--no-deps", "--force-recreate", "--wait", "--wait-timeout", "180", *recreate],
                         "portable service startup", *target, timeout=420)
        else:
            recreate = ()
        after = self.snapshot(cfg, images, hashes, target_managed)
        demand(all(before[name] == after[name] for name in before if name not in recreate),
               "unrelated service unexpectedly recreated")
        self.check_rules(policy, after["horizon"])
        self.volumes(cfg, set(cfg["volumes"]))
        self.networks(cfg, set(cfg["networks"]), after["horizon"] if target_native or self.notifications else None)
        if target_presence:
            observed = self.command(["docker", "exec", "--user", "1000:33", after["horizon"],
                                     "/bin/sh", str(Path("/var/www/html/rconfig/docker/production/portable_presence_source.sh"))],
                                    "running worker source identity")
            demand(observed == source_id and self.source_identity() == source_id,
                   "running worker source differs")
        print("PORTABLE_COMMISSION_APPLY=PASS (rules and device approvals unchanged)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--enrollment", type=Path, help="required only for Managed SFTP")
    parser.add_argument("--presence-source", type=Path, help="existing approved read-only Local Presence directory")
    parser.add_argument("--app-storage", type=Path, help="existing reviewed Core application storage volume directory")
    parser.add_argument("--managed-storage", type=Path, help="existing reviewed Managed data volume directory")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="read-only preflight (default)")
    mode.add_argument("--apply", action="store_true", help="commission selected reviewed lab profile")
    parser.add_argument("--approval", choices=list(APPROVALS.values()))
    args = parser.parse_args()
    try:
        w = validate_plan(read_file(args.plan, PLAN_LIMIT))
        managed = "managed_sftp" in w["backup_modes"]
        native = "native" in w["backup_modes"]
        presence = "local_presence" in w["backup_modes"]
        demand(not args.apply or args.approval == APPROVALS[(managed, native, presence)], "explicit selected-profile lab approval required")
        demand((args.presence_source is not None) == presence, "source required only for Local Presence")
        source = presence_source(args.presence_source) if presence else None
        demand((args.enrollment is not None) == managed, "enrollment required only for Managed SFTP")
        raw = read_file(args.enrollment, MAX_INPUT) if managed else None
        policy = parse_enrollment(raw) if managed else {"devices": []}
        demand(len(policy["devices"]) <= w["devices"], "enrollment exceeds planned device count")
        storage = selection(w, args.app_storage, args.managed_storage, source)
        Stack(args.project, environment(managed, source, storage)).commission(policy, raw, args.apply, managed, native, presence)
    except Refused as exc:
        print("PORTABLE_COMMISSION=REFUSED: " + str(exc), file=sys.stderr)
        return 1
    except (EnrollmentRefused, OSError, ValueError, KeyError, TypeError, RecursionError, subprocess.SubprocessError):
        print("PORTABLE_COMMISSION=REFUSED: invalid input or incomplete operation", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
