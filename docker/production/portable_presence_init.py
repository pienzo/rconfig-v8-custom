#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Seal the isolated named approval volume, never touch the source tree."""
import os
from pathlib import Path
import stat
import sys

from portable_init import checked_path, require
from provision import Refused, sync_directory, write_exclusive

ROOT = Path("/run/rconfig-presence")
MARKER = "presence_runtime_approval"
VALUE = "local-presence-production-v1\n"


def derive(root):
    st = root.lstat()
    require(stat.S_ISDIR(st.st_mode) and st.st_uid == 0 and st.st_gid == 0
            and not st.st_mode & 0o022 and root.resolve(strict=True) == root)
    entries = {p.name for p in root.iterdir()}
    if entries:
        checked_path(root, 0o755, 0, directory=True)
        require(entries == {MARKER})
        checked_path(root / MARKER, 0o444, 0)
        require((root / MARKER).read_bytes() == VALUE.encode("ascii"))
        return "EXISTING"
    os.chmod(root, 0o755)
    sync_directory(root)
    write_exclusive(root / MARKER, VALUE, 0o444, (0, 0))
    sync_directory(root)
    return "CREATED"


def validate_mount():
    count = 0
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = line.split()
        if fields[4] == str(ROOT):
            require("rw" in fields[5].split(","))
            count += 1
        elif fields[4].startswith(str(ROOT) + "/"):
            raise Refused("unexpected nested presence approval mount")
    require(count == 1)


def main():
    try:
        require(os.geteuid() == 0 and Path("/.dockerenv").is_file()
                and os.environ.get("RCONFIG_PORTABLE_PRESENCE_APPROVAL") == "presence-loopback-v1")
        os.umask(0o077)
        validate_mount()
        print("PORTABLE_PRESENCE_APPROVAL=" + derive(ROOT))
        return 0
    except (Refused, OSError, ValueError):
        print("PORTABLE_PRESENCE_APPROVAL=REFUSED; preserve configuration", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
