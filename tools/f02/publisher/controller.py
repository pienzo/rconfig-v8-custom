#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Operator-only local managed F02 controller; no listener or automatic install.

Install reviewed root-owned code outside writable checkouts. Never grant this
command, the Docker socket or the publisher identity to a sender.
"""
import contextlib
import fcntl
import grp
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys

if __package__:
    from .issue_grant import issue, load_bindings, validate_scope
    from .publish import (MAX_FILE, MAX_RECORD, Refused, basename, bounded_read, decode,
                         directory, exists, own_fd, rename_exclusive, require,
                         root_fd, valid_grant, window, write_all)
else:
    from issue_grant import issue, load_bindings, validate_scope
    from publish import (MAX_FILE, MAX_RECORD, Refused, basename, bounded_read, decode,
                         directory, exists, own_fd, rename_exclusive, require,
                         root_fd, valid_grant, window, write_all)

ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/nonexistent"}
DOCKER = ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock"]
APP_DIR = "/var/www/html/rconfig"
APP_USER = "1000:33"


def command(args, data=None, timeout=30, **kwargs):
    result = subprocess.run(args, input=data, stdin=subprocess.DEVNULL if data is None else None,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=timeout, env=ENV, cwd="/", **kwargs)
    require(result.returncode == 0 and len(result.stdout) <= MAX_RECORD + 1)
    return result.stdout


def json_line(raw):
    require(0 < len(raw) <= MAX_RECORD + 1 and raw.endswith(b"\n") and raw.count(b"\n") == 1)
    return decode(raw[:-1])


def positive(value):
    require(type(value) is str and re.fullmatch(r"[1-9][0-9]{0,18}", value))
    number = int(value)
    require(number <= 9223372036854775807)
    return number


class DockerReader:
    def __init__(self, path, config):
        require(set(config) == {"version", "container_id", "image_id", "intake_destination"}
                and type(config["version"]) is int and config["version"] == 1)
        require(type(config["container_id"]) is str and re.fullmatch(r"[a-f0-9]{64}", config["container_id"]))
        require(type(config["image_id"]) is str and re.fullmatch(r"sha256:[a-f0-9]{64}", config["image_id"]))
        target = config["intake_destination"]
        require(type(target) is str and target.startswith("/") and target != "/"
                and os.path.normpath(target) == target)
        self.container = config["container_id"]
        self.image = config["image_id"]
        self.target = target
        self.source = path + "/published"

    def validate(self):
        # Only selected metadata, not full inspect output (which may contain secrets).
        metadata = command(DOCKER + ["inspect", "--type", "container", "--format",
            '{{.Id}} {{.Image}} {{.State.Running}} {{.HostConfig.Privileged}} {{.HostConfig.ReadonlyRootfs}}',
            self.container], timeout=10)
        require(metadata.strip().decode("ascii") == f"{self.container} {self.image} true false true")
        mounts = json.loads(command(DOCKER + ["inspect", "--type", "container", "--format",
                                            "{{json .Mounts}}", self.container], timeout=10))
        matching = [m for m in mounts if m.get("Destination") == self.target]
        require(len(matching) == 1 and matching[0].get("Type") == "bind"
                and matching[0].get("Source") == self.source and matching[0].get("RW") is False)
        require(not any(m.get("Destination") in ("/var/run/docker.sock", "/run/docker.sock")
                        for m in mounts))
        return mounts

    def __call__(self, operation, data):
        require(operation in ("authorize-grant", "admit-publication", "next-managed-delivery"))
        self.validate()
        # Never pass proof, nonce, database credentials or sender text in argv.
        return command(DOCKER + ["exec", "-i", "--user", APP_USER, "--workdir", APP_DIR,
                                self.container, "php", "artisan", "rconfig:f02-" + operation],
                       data, timeout=35)


def identities(config, devices):
    publisher = config["publisher_uid"]
    publisher_gid = config["publisher_gid"]
    require(publisher != 1000 and publisher_gid != 33
            and pwd.getpwuid(publisher).pw_gid == publisher_gid)
    groups = {}
    reader_groups = {entry["reader_gid"] for entry in devices.values()}
    require(publisher_gid not in reader_groups and reader_groups == {33})
    for device, entry in devices.items():
        uid = entry["uploader_uid"]
        account = pwd.getpwuid(uid)
        gid = account.pw_gid
        # Dedicated uploader primary group. No sharing with any reader or
        # publisher; no supplementary memberships that cross this boundary.
        require(uid != 1000 and gid > 0 and gid not in reader_groups
                and gid != publisher_gid and gid not in groups.values()
                and set(os.getgrouplist(account.pw_name, gid)) == {gid}
                and set(grp.getgrgid(gid).gr_mem) <= {account.pw_name}
                and all(other.pw_uid == uid or other.pw_gid != gid for other in pwd.getpwall()))
        groups[device] = gid
    return groups


def private_delivery(path, response, group):
    raw = json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    require(len(raw) <= MAX_RECORD)
    name = str(response["run"]) + ".json"
    pending = ".deliver-" + str(response["run"])
    with contextlib.ExitStack() as stack:
        root = root_fd(stack, path)
        quarantine = directory(stack, root, "quarantine", owner=0)
        jail = directory(stack, quarantine, str(response["device"]), owner=0)
        delivery = directory(stack, jail, "grants", owner=0)
        st = os.fstat(delivery)
        require(st.st_gid == group and stat.S_IMODE(st.st_mode) == 0o750)
        require(not exists(delivery, pending))
        if exists(delivery, name):
            require(bounded_read(delivery, name, MAX_RECORD, 0, 0o440) == raw)
            require(os.stat(name, dir_fd=delivery, follow_symlinks=False).st_gid == group)
        else:
            window(response)
            with contextlib.ExitStack() as temp:
                fd = own_fd(temp, os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                                         | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=delivery))
                write_all(fd, raw)
                os.fchown(fd, 0, group)
                os.fchmod(fd, 0o440)
                os.fsync(fd)
            os.fsync(delivery)
            window(response)
            rename_exclusive(delivery, pending, delivery, name)
        os.fsync(delivery)
        window(response)


def authorized_grant(path, reader, run, device, filename, expected_rule=None, capacity_check=None):
    require(os.geteuid() == 0 and type(run) is int and run > 0
            and type(device) is int and device > 0 and basename(filename))
    with contextlib.ExitStack() as stack:
        root = root_fd(stack, path)
        grants = directory(stack, root, "grants", owner=0)
        config, devices = load_bindings(root, grants)
        groups = identities(config, devices)
        selected = devices.get(device)
        require(selected is not None)
        # Preflight the sender-visible protected directory before creating a grant.
        quarantine = directory(stack, root, "quarantine", owner=0)
        jail = directory(stack, quarantine, str(device), owner=0)
        delivery = directory(stack, jail, "grants", owner=0)
        st = os.fstat(delivery)
        require(st.st_gid == groups[device] and stat.S_IMODE(st.st_mode) == 0o750)
        request = json.dumps([1, run, device, filename], ensure_ascii=False).encode("utf-8") + b"\n"
        scope = json_line(reader("authorize-grant", request))
        validate_scope(scope)
        require(scope["run"] == run and scope["device"] == device and scope["filename"] == filename)
        require(expected_rule is None or scope["rule"] == expected_rule)
        if capacity_check is not None:
            # New grant: budget both incoming bytes and a private copy. An
            # immutable existing grant may already have consumed upload space.
            new_grant = not exists(grants, str(run) + ".json")
            capacity_check(2 * scope["max_bytes"] if new_grant else 0,
                           upload=scope["max_bytes"] if new_grant else 0,
                           publication=scope["max_bytes"] if new_grant else 0)
        response = issue(path, selected["uploader_uid"], scope)
        private_delivery(path, response, groups[device])


def publish_and_admit(path, reader, run, capacity_check=None, *,
                      python_executable="/usr/bin/python3", pass_fds=()):
    require(os.geteuid() == 0 and type(run) is int and run > 0)
    with contextlib.ExitStack() as stack:
        root = root_fd(stack, path)
        grants = directory(stack, root, "grants", owner=0)
        config, devices = load_bindings(root, grants)
        groups = identities(config, devices)
        grant = decode(bounded_read(grants, str(run) + ".json", MAX_RECORD, 0, 0o440))
        valid_grant(grant, run)
        selected = devices.get(grant["device"])
        require(selected is not None and selected["uploader_uid"] == grant["uploader_uid"]
                and selected["reader_gid"] == grant["reader_gid"])
        window(grant)
        if capacity_check is not None:
            # Conservative even for a recovery with a persisted private copy.
            capacity_check(grant["max_bytes"], publication=grant["max_bytes"])
        proof = command([python_executable, "-E", "-s", "-B",
                         str(Path(__file__).with_name("publish.py").resolve()), path, str(run)],
                        timeout=120, user=config["publisher_uid"], group=config["publisher_gid"],
                        extra_groups=[groups[grant["device"]], grant["reader_gid"]],
                        **({"pass_fds": pass_fds} if pass_fds else {}))
        require(re.fullmatch(rb"[A-Za-z0-9+/=]+\.[A-Za-z0-9+/=]+\n", proof))
        window(grant)
        response = reader("admit-publication", proof)
        require(response.strip() == b"F02 publication admission recorded (not backup SUCCESS).")


def automation_policy(root, device):
    policy = decode(bounded_read(root, "automation.json", 131072, 0, 0o600))
    require(set(policy) == {"version", "devices"} and type(policy["version"]) is int
            and policy["version"] == 1 and type(policy["devices"]) is list
            and 0 < len(policy["devices"]) <= 1000)
    entries = {}
    rules = set()
    for entry in policy["devices"]:
        require(type(entry) is dict and set(entry) == {"device", "rule", "filename"})
        for key in ("device", "rule"):
            require(type(entry[key]) is int and 0 < entry[key] <= 4294967294)
        template = entry["filename"]
        require(type(template) is str and template.count("{run}") == 1
                and re.fullmatch(r"[A-Za-z0-9._-]*\{run\}[A-Za-z0-9._-]*", template)
                and basename(template.replace("{run}", "9223372036854775807")))
        require(entry["device"] not in entries and entry["rule"] not in rules)
        entries[entry["device"]] = entry
        rules.add(entry["rule"])
    require(device in entries)
    return entries[device]


def next_delivery(reader, device, rule):
    request = json.dumps([1, device, rule], separators=(",", ":")).encode() + b"\n"
    candidate = json_line(reader("next-managed-delivery", request))
    if candidate == {"run": None}:
        return None
    require(set(candidate) == {"run", "rule", "device", "admitted"}
            and type(candidate["run"]) is int and 0 < candidate["run"] <= 9223372036854775807
            and type(candidate["rule"]) is int and candidate["rule"] == rule
            and type(candidate["device"]) is int and candidate["device"] == device
            and type(candidate["admitted"]) is bool)
    return candidate


def dedicated_storage(root):
    # A same-device bind or an ordinary directory on the OS filesystem is
    # not a dedicated storage volume. This is a conservative layout check,
    # not proof of kernel quota configuration or underlying disk isolation.
    with contextlib.ExitStack() as stack:
        parent = own_fd(stack, os.open("..", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=root))
        return os.fstat(root).st_dev != os.fstat(parent).st_dev


def quota_snapshot(root, uid, gid):
    require(type(uid) is int and uid > 0 and type(gid) is int and gid > 0)
    binary = Path(__file__).absolute().with_name("f02-quota-probe")
    require(binary.resolve(strict=True) == binary)
    st = binary.stat()
    require(st.st_uid == 0 and stat.S_ISREG(st.st_mode) and not st.st_mode & 0o6022
            and st.st_mode & 0o111 == 0o111)
    for parent in binary.parents:
        st = parent.stat()
        require(st.st_uid == 0 and stat.S_ISDIR(st.st_mode) and not st.st_mode & 0o022)
    # Pass only the protected volume descriptor; query as the quota subject,
    # never as a privileged quota administrator. No CAP_SYS_ADMIN required.
    data = command([str(binary), str(root)], timeout=5, user=uid, group=gid,
                   extra_groups=[], pass_fds=(root,))
    return json_line(data)


def quota_limits(value):
    require(type(value) is dict and set(value) == {"hard_bytes", "hard_inodes"})
    require(type(value["hard_bytes"]) is int and 1024 <= value["hard_bytes"] <= 9223372036854775807
            and value["hard_bytes"] % 1024 == 0
            and type(value["hard_inodes"]) is int and 1 <= value["hard_inodes"] <= 9223372036854775807)


def quota_policy(root, devices):
    policy = decode(bounded_read(root, "quota.json", 131072, 0, 0o600))
    require(set(policy) == {"version", "publisher", "devices"}
            and type(policy["version"]) is int and policy["version"] == 1
            and type(policy["devices"]) is list and 0 < len(policy["devices"]) <= 1000)
    quota_limits(policy["publisher"])
    limits = {}
    for entry in policy["devices"]:
        require(type(entry) is dict and set(entry) == {"device", "hard_bytes", "hard_inodes"}
                and type(entry["device"]) is int and entry["device"] in devices
                and entry["device"] not in limits)
        limits[entry["device"]] = {k: entry[k] for k in ("hard_bytes", "hard_inodes")}
        quota_limits(limits[entry["device"]])
    require(set(limits) == set(devices))
    return policy["publisher"], limits


def quota_guard(root, config, devices, device, upload, publication):
    publisher_limit, limits = quota_policy(root, devices)
    require(device in limits)
    sender = devices[device]["uploader_uid"]
    publisher = config["publisher_uid"]
    # Aggregate publisher cap covers private copies, published files and
    # claims. Sender cap covers all files/inodes charged to its dedicated UID.
    subjects = [(sender, pwd.getpwuid(sender).pw_gid, limits[device], upload),
                (publisher, config["publisher_gid"], publisher_limit, publication)]
    for uid, gid, expected, extra in subjects:
        actual = quota_snapshot(root, uid, gid)
        require(type(actual) is dict
                and set(actual) == {"hard_bytes", "used_bytes", "hard_inodes", "used_inodes"}
                and all(type(value) is int and 0 <= value <= 9223372036854775807
                        for value in actual.values()))
        require(all(actual[k] == expected[k] for k in ("hard_bytes", "hard_inodes")))
        if extra:
            # One file plus manifest/claim overhead. Soft quota/grace,
            # filesystem metadata and races may cause earlier refusal.
            require(actual["hard_bytes"] - actual["used_bytes"] >= extra + 16384
                    and actual["hard_inodes"] - actual["used_inodes"] >= 4)


def volume_guard(root, extra_bytes=0):
    policy = decode(bounded_read(root, "storage.json", MAX_RECORD, 0, 0o600))
    require(set(policy) == {"version", "minimum_free_bytes", "minimum_free_inodes"}
            and type(policy["version"]) is int and policy["version"] == 1)
    for key, floor in (("minimum_free_bytes", 64 * 1024 * 1024), ("minimum_free_inodes", 128)):
        require(type(policy[key]) is int and floor <= policy[key] <= 9223372036854775807)
    require(dedicated_storage(root))
    usage = os.fstatvfs(root)
    # f_bavail excludes filesystem-reserved blocks; f_favail is the
    # available inode count. Unknown/unusable accounting fails closed.
    require(usage.f_frsize > 0 and usage.f_bavail >= 0 and usage.f_favail >= 0
            and usage.f_files > 0
            and not usage.f_flag & os.ST_RDONLY
            and usage.f_bavail * usage.f_frsize >= policy["minimum_free_bytes"] + extra_bytes
            and usage.f_favail >= policy["minimum_free_inodes"] + 8)
    return policy, usage


def storage_guard(path, device, extra_bytes=0, upload=0, publication=0):
    """Read-only admission headroom guard, never a hard quota or cleanup."""
    require(os.geteuid() == 0 and type(device) is int and device > 0
            and type(extra_bytes) is int and 0 <= extra_bytes <= 2 * MAX_FILE
            and type(upload) is int and 0 <= upload <= MAX_FILE
            and type(publication) is int and 0 <= publication <= MAX_FILE
            and upload + publication == extra_bytes)
    with contextlib.ExitStack() as stack:
        root = root_fd(stack, path)
        volume_guard(root, extra_bytes)
        grants = directory(stack, root, "grants", owner=0)
        config, devices = load_bindings(root, grants)
        selected = devices.get(device)
        require(selected is not None)
        publisher = config["publisher_uid"]
        claims = directory(stack, root, "claims", owner=publisher, private=True)
        quarantine = directory(stack, root, "quarantine", owner=0)
        jail = directory(stack, quarantine, str(device), owner=0)
        incoming = directory(stack, jail, "incoming", owner=selected["uploader_uid"])
        delivery = directory(stack, jail, "grants", owner=0)
        published = directory(stack, root, "published", owner=0)
        final = directory(stack, published, str(device), owner=publisher)
        private = directory(stack, published, ".private-" + str(device), owner=publisher, private=True)
        filesystem = os.fstat(root).st_dev
        require(all(os.fstat(fd).st_dev == filesystem for fd in (
            grants, claims, quarantine, jail, incoming, delivery, published, final, private
        )))
        quota_guard(root, config, devices, device, upload, publication)


def tick(path, reader, device, unattended=False):
    """One bounded attempt for one enrolled sender. No new occurrence or TTL."""
    require(os.geteuid() == 0 and type(device) is int and device > 0)
    with contextlib.ExitStack() as stack:
        root = root_fd(stack, path)
        require(bounded_read(root, "provisioned-v1", MAX_RECORD, 0, 0o400)
                == b"offline-layout-validated\n")
        entry = automation_policy(root, device)
        grants = directory(stack, root, "grants", owner=0)
        config, devices = load_bindings(root, grants)
        identities(config, devices)
        require(device in devices)
        quarantine = directory(stack, root, "quarantine", owner=0)
        jail = directory(stack, quarantine, str(device), owner=0)
        # Separate directory flock serializes concurrent ticks, not SFTP.
        fcntl.flock(jail, fcntl.LOCK_EX | fcntl.LOCK_NB)
        capacity_check = None
        if unattended:
            def capacity_check(extra, upload=0, publication=0):
                storage_guard(path, device, extra, upload, publication)

            capacity_check(0)
        rule = entry["rule"]
        candidate = next_delivery(reader, device, rule)
        if candidate is None:
            return "idle"
        if candidate["admitted"]:
            return "awaiting receipt"
        run = candidate["run"]
        filename = entry["filename"].replace("{run}", str(run))
        authorized_grant(path, reader, run, device, filename, expected_rule=rule,
                         capacity_check=capacity_check)
        # Re-read before publication; an admission or newly recovered older
        # occurrence must not cause another publication in this tick.
        current = next_delivery(reader, device, rule)
        if current is None or current["run"] != run:
            return "selection changed"
        if current["admitted"]:
            return "awaiting receipt"
        publish_and_admit(path, reader, run, capacity_check=capacity_check)
        return "admitted (not backup SUCCESS)"


def timer_tick(path, reader, device):
    # A timer unit alone must never authorize work. The root-owned per-device
    # marker is a separate, revocable operator approval for unattended ticks.
    require(os.geteuid() == 0 and type(device) is int and 0 < device <= 4294967294)
    with contextlib.ExitStack() as stack:
        root = root_fd(stack, path)
        enabled = directory(stack, root, "timer-enabled", owner=0, private=True)
        require(os.fstat(enabled).st_gid == 0)
        require(bounded_read(enabled, str(device), MAX_RECORD, 0, 0o400) == b"enabled-v1\n")
    return tick(path, reader, device, unattended=True)


def protected_install():
    # A trusted installation is a precondition to importing any Python code
    # as root. These checks also reject accidental invocation from a checkout.
    for name in ("controller.py", "issue_grant.py", "publish.py"):
        file = Path(__file__).absolute().with_name(name)
        require(file.resolve(strict=True) == file)
        st = file.stat()
        require(st.st_uid == 0 and stat.S_ISREG(st.st_mode) and not st.st_mode & 0o022)
        for parent in file.parents:
            st = parent.stat()
            require(st.st_uid == 0 and stat.S_ISDIR(st.st_mode) and not st.st_mode & 0o022)


def main():
    try:
        require(os.geteuid() == 0 and len(sys.argv) in (4, 6))
        protected_install()
        os.umask(0o077)
        path, operation = sys.argv[1:3]
        run = positive(sys.argv[3])
        with contextlib.ExitStack() as stack:
            root = root_fd(stack, path)
            config = decode(bounded_read(root, "controller.json", MAX_RECORD, 0, 0o600))
        if operation == "storage-check" and len(sys.argv) == 4:
            with contextlib.ExitStack() as stack:
                root = root_fd(stack, path)
                grants = directory(stack, root, "grants", owner=0)
                bindings, devices = load_bindings(root, grants)
                identities(bindings, devices)
            storage_guard(path, run)
            print("F02 storage and kernel quota preflight passed (no backup SUCCESS).")
            return 0
        reader = DockerReader(path, config)
        if operation == "grant" and len(sys.argv) == 6:
            authorized_grant(path, reader, run, positive(sys.argv[4]), sys.argv[5])
            print("F02 grant delivered to protected sender directory.")
        elif operation == "tick" and len(sys.argv) == 4:
            print("F02 managed tick: " + tick(path, reader, run) + ".")
        elif operation == "timer-tick" and len(sys.argv) == 4:
            print("F02 managed tick: " + timer_tick(path, reader, run) + ".")
        elif operation == "publish" and len(sys.argv) == 4:
            publish_and_admit(path, reader, run)
            print("F02 publication admitted (not backup SUCCESS).")
        else:
            raise Refused()
        return 0
    except (OSError, ValueError, UnicodeError, RecursionError, Refused, KeyError,
            TypeError, AttributeError, subprocess.SubprocessError):
        print("F02 controller refused.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
