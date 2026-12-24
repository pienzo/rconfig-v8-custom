# SPDX-License-Identifier: GPL-3.0-or-later
"""Closed in-stack CLI coordinator. No network listener, Docker or host tools."""
import contextlib
import os
import subprocess
import sys
import time

from portable.budget import Budget, publisher_lock
from portable.sender_binding import BINDINGS, root_directory
from publisher.controller import (APP_DIR, automation_policy, authorized_grant,
                                  next_delivery, publish_and_admit)
from publisher.publish import (MAX_RECORD, Refused, bounded_read, decode,
                               directory, exists, require, root_fd, valid_grant,
                               window)

ROOT = "/var/lib/rconfig-f02"
INTAKE = "/run/rconfig-f02/published"
OPERATIONS = frozenset(("authorize-grant", "next-managed-delivery", "admit-publication"))
ERRORS = (Refused, OSError, ValueError, KeyError, TypeError, RecursionError,
          subprocess.SubprocessError)


class LocalReader:
    """Only these three existing command contracts, run as application UID."""

    def __init__(self, root, target=INTAKE):
        self.root = root
        self.target = target

    def __call__(self, operation, data):
        require(operation in OPERATIONS and type(data) is bytes
                and 0 < len(data) <= MAX_RECORD + 1 and data.endswith(b"\n")
                and data.count(b"\n") == 1)
        with contextlib.ExitStack() as stack:
            root = root_fd(stack, self.root)
            published = directory(stack, root, "published", owner=0)
            reader = root_directory(stack, self.target)
            a, b = os.fstat(published), os.fstat(reader)
            require((a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)
                    and os.fstatvfs(reader).f_flag & os.ST_RDONLY)
        result = subprocess.run(
            ["/usr/local/bin/php", "artisan", "rconfig:f02-" + operation],
            cwd=APP_DIR, input=data, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=35,
            user=1000, group=33, extra_groups=[],
            env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
                 "HOME": "/nonexistent"})
        require(result.returncode == 0 and len(result.stdout) <= MAX_RECORD + 1)
        return result.stdout


def require_approval(enabled, device):
    # Missing/revoked approval is a policy refusal, including a concurrent
    # removal while the marker is opened or read. Do not mask other IO errors.
    try:
        require(bounded_read(enabled, str(device), MAX_RECORD, 0, 0o400)
                == b"enabled-v1\n")
    except FileNotFoundError:
        raise Refused() from None


def tick(path, binding_path, reader, device):
    require(os.geteuid() == 0 and type(device) is int and device > 0)
    with contextlib.ExitStack() as stack:
        root = root_fd(stack, path)
        require(bounded_read(root, "portable-ready-v1", MAX_RECORD, 0, 0o400)
                == b"portable-layout-validated\n")
        enabled = directory(stack, root, "portable-enabled", owner=0, private=True)
        lock = stack.enter_context(publisher_lock(root))
        require_approval(enabled, device)
        bindings = root_directory(stack, binding_path)
        budget = Budget(stack, root, bindings)
        entry = automation_policy(root, device)
        require(device in budget.devices)
        selected = next_delivery(reader, device, entry["rule"])
        if selected is None:
            return "idle"
        if selected["admitted"]:
            return "awaiting receipt"
        run = selected["run"]
        filename = entry["filename"].replace("{run}", str(run))
        authorized_grant(path, reader, run, device, filename,
                         expected_rule=entry["rule"],
                         capacity_check=lambda extra, **kw: budget.check(device, run, "grant", extra, **kw))
        current = next_delivery(reader, device, entry["rule"])
        if current is None or current["run"] != run:
            return "selection changed"
        if current["admitted"]:
            return "awaiting receipt"
        grant = decode(bounded_read(budget.grants, str(run) + ".json", MAX_RECORD, 0, 0o440))
        valid_grant(grant, run)
        window(grant)
        incoming = budget.dirs[device][0]
        if (not exists(budget.claims, grant["nonce"] + ".json")
                and (not exists(incoming, "backup.ready.json") or not exists(incoming, filename))):
            return "awaiting delivery"
        publish_and_admit(path, reader, run, python_executable=sys.executable,
                          pass_fds=(lock,),
                          capacity_check=lambda extra, **kw: budget.check(device, run, "publish", extra, **kw))
        return "admitted (not backup SUCCESS)"


def enrolled(path):
    with contextlib.ExitStack() as stack:
        root = root_fd(stack, path)
        policy = decode(bounded_read(root, "automation.json", 131072, 0, 0o600))
        require(type(policy.get("devices")) is list and 0 < len(policy["devices"]) <= 1000)
        devices = []
        enabled = directory(stack, root, "portable-enabled", owner=0, private=True)
        for entry in policy["devices"]:
            device = entry["device"]
            automation_policy(root, device)
            if exists(enabled, str(device)):
                devices.append(device)
        return devices


def main():
    # Fixed paths, no user-controlled command/path arguments. Deployment
    # provisioning and Compose activation are separate gates.
    require(os.geteuid() == 0 and len(sys.argv) == 1)
    reader = LocalReader(ROOT)
    while True:
        try:
            for device in enrolled(ROOT):
                try:
                    result = tick(ROOT, BINDINGS, reader, device)
                    if result != "idle":
                        print("F02 portable tick: " + result, flush=True)
                except ERRORS:
                    print("F02 portable tick refused.", file=sys.stderr, flush=True)
        except ERRORS:
            print("F02 portable policy refused.", file=sys.stderr, flush=True)
        time.sleep(10)


if __name__ == "__main__":
    try:
        main()
    except ERRORS:
        sys.exit(1)
