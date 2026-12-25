#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-only preflight of optional existing directories before a fresh Compose install."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

import portable_commission as pc


def check(stack):
    pc.demand(bool(stack.storage), "select at least one writable storage directory")
    stack.storage_guard()
    for path in stack.storage.values():
        pc.fresh_storage(path)
    for kind in ("container", "volume", "network"):
        result = stack.command(["docker", kind, "ls", "-aq" if kind == "container" else "-q", "--filter",
                                "label=com.docker.compose.project=" + stack.project], "fresh project preflight")
        pc.demand(not result.strip(), "existing project; no automatic volume relocation")
    managed = "managed_data" in stack.storage
    configured = stack.config(managed)
    stack.images(configured)
    stack.volumes(configured, set())
    stack.networks(configured, set())
    pc.demand(not any(stack.command(["docker", "volume", "ls", "-q", "--filter", "name=^" + v["name"] + "$"],
                                    "fresh volume name check").strip() for v in configured["volumes"].values()),
              "existing volume name; no automatic volume relocation")
    for logical, path in stack.storage.items():
        usage = os.statvfs(path)
        # Shared-filesystem values are not additive or guaranteed quotas.
        print(f"{logical}: available_bytes={usage.f_bavail * usage.f_frsize} available_inodes={usage.f_favail}")
    print("PORTABLE_STORAGE_PREFLIGHT=PASS (no changes)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--app-storage", type=Path)
    parser.add_argument("--managed-storage", type=Path)
    parser.add_argument("--check", action="store_true", help="read-only (default)")
    args = parser.parse_args()
    try:
        paths = pc.storage_paths(args.app_storage, args.managed_storage)
        check(pc.Stack(args.project, pc.environment(bool(args.managed_storage), storage=paths)))
        return 0
    except pc.Refused as exc:
        print("PORTABLE_STORAGE=REFUSED: " + str(exc), file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, subprocess.SubprocessError):
        print("PORTABLE_STORAGE=REFUSED: invalid input or incomplete preflight", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
