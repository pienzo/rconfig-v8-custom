#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Fresh production Managed SFTP layout only; no enrollment or activation."""
import contextlib
import os
from pathlib import Path
import re
import subprocess
import sys

import controller
import provision
from issue_grant import load_bindings
from publish import MAX_RECORD, Refused, bounded_read, require, root_fd

DATA_ROOT = Path("/var/lib/rconfig-f02")
INSTALL_DIR = Path("/usr/local/lib/rconfig-f02")
MARKER = b"offline-managed-host-v1\n"
FORBIDDEN = ("controller.json", "automation.json", "timer-enabled", "sshd.pid",
             "commissioned-v1")


def preflight(path, listen, port):
    require(os.geteuid() == 0)
    require(all(not os.path.lexists(path / name) for name in FORBIDDEN))
    # The existing provisioner performs the same key, identity, ancestry,
    # fresh layout and trusted SSH runtime checks as its apply path.
    provision.provision(str(path), listen, port, check_only=True)
    with contextlib.ExitStack() as stack:
        root = root_fd(stack, str(path))
        config, devices = load_bindings(root)
        reserve, usage = controller.volume_guard(root)
        publisher, limits = controller.quota_policy(root, devices)
        # Budget the aggregate configured hard limits plus reserve. This
        # deliberately refuses oversubscribed quotas; runtime admission still
        # checks real free space and usage before each delivery.
        require(publisher["hard_bytes"] + sum(v["hard_bytes"] for v in limits.values())
                + reserve["minimum_free_bytes"] <= usage.f_blocks * usage.f_frsize)
        for device in sorted(devices):
            controller.quota_guard(root, config, devices, device, 0, 0)
    return sorted(devices)


def commission(path, listen, port, *, check_only):
    devices = preflight(path, listen, port)
    if check_only:
        return
    provision.provision(str(path), listen, port)
    for device in devices:
        controller.storage_guard(str(path), device)
    # This proves the offline layout and installed kernel quota checks only.
    # No controller pin, timer approval, listener or application gate is made.
    provision.write_new(path / "commissioned-v1", MARKER, mode=0o400)


def main():
    try:
        require(os.geteuid() == 0 and len(sys.argv) == 4
                and sys.argv[1] in ("--check", "--apply-offline")
                and re.fullmatch(r"[1-9][0-9]{3,4}", sys.argv[3]))
        os.umask(0o077)
        require(Path(__file__).absolute() == INSTALL_DIR / "commission.py"
                and provision.trusted_source(__file__) == Path(__file__).absolute())
        controller.protected_install()
        provision.trusted_source(INSTALL_DIR / "provision.py")
        with contextlib.ExitStack() as stack:
            installed = root_fd(stack, str(INSTALL_DIR))
            require(bounded_read(installed, "installed-v1", MAX_RECORD, 0, 0o400)
                    == b"managed-host-tools-v1\n")
        check_only = sys.argv[1] == "--check"
        commission(DATA_ROOT, sys.argv[2], int(sys.argv[3]), check_only=check_only)
        print("F02 host commissioning preflight passed (no changes)." if check_only else
              "F02 offline managed host commissioned; no listener or timer started.")
        return 0
    except (OSError, ValueError, UnicodeError, RecursionError, Refused, KeyError,
            TypeError, AttributeError, subprocess.SubprocessError):
        print("F02 host commissioning refused; inspect any partial layout privately.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
