#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Install reviewed tools to a fresh, dormant Debian host profile. No services started."""
import os
from pathlib import Path
import stat
import subprocess
import sys

from provision import make_dir, require_supported_os, sync_dir, trusted_source, write_new
from publish import Refused, require

INSTALL_DIR = Path("/usr/local/lib/rconfig-f02")
UNIT_DIR = Path("/etc/systemd/system")
MODULES = ("provision.py", "controller.py", "issue_grant.py", "publish.py",
           "commission.py", "quota_probe.c")
UNITS = ("rconfig-f02-tick@.service", "rconfig-f02-tick@.timer")
MARKER = b"managed-host-tools-v1\n"
ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/nonexistent"}


def protected_directory(path):
    require(path.is_absolute() and path.resolve(strict=True) == path)
    for entry in (path, *path.parents):
        st = entry.stat()
        require(st.st_uid == 0 and stat.S_ISDIR(st.st_mode) and not st.st_mode & 0o022)


def reviewed_file(path):
    require(trusted_source(path) == path)
    return path.read_bytes()


def install(source, destination, units, *, check_only):
    require(os.geteuid() == 0)
    require_supported_os(Path("/etc/os-release").read_text())
    protected_directory(source)
    protected_directory(destination.parent)
    protected_directory(units)
    require(not os.path.lexists(destination)
            and all(not os.path.lexists(units / name) for name in UNITS))
    contents = {name: reviewed_file(source / name) for name in MODULES}
    templates = {name: reviewed_file(source / "systemd" / name) for name in UNITS}
    for executable in ("/usr/bin/cc", "/usr/bin/python3", "/usr/bin/openssl",
                       "/usr/bin/ssh-keygen", "/usr/sbin/sshd", "/usr/bin/ldd",
                       "/usr/sbin/chroot", "/usr/bin/flock"):
        trusted_source(executable)
        require(os.access(executable, os.X_OK))
    if check_only:
        return

    # No replacement, rollback deletion or automatic repair on interruption.
    # Until the completion marker exists, commissioning must refuse.
    make_dir(destination)
    for name, content in contents.items():
        write_new(destination / name, content)
    binary = destination / "f02-quota-probe"
    subprocess.run(["/usr/bin/cc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                    str(destination / "quota_probe.c"), "-o", str(binary)],
                   check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=60, env=ENV, cwd="/")
    require(trusted_source(binary) == binary)
    fd = os.open(binary, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        require(stat.S_ISREG(os.fstat(fd).st_mode))
        os.fchmod(fd, 0o755)
        os.fsync(fd)
    finally:
        os.close(fd)
    sync_dir(destination)
    for name, content in templates.items():
        write_new(units / name, content)
    write_new(destination / "installed-v1", MARKER, mode=0o400)


def main():
    try:
        require(os.geteuid() == 0 and len(sys.argv) == 2
                and sys.argv[1] in ("--check", "--apply-offline"))
        os.umask(0o077)
        source = Path(__file__).absolute().parent
        require(trusted_source(__file__) == Path(__file__).absolute())
        check_only = sys.argv[1] == "--check"
        install(source, INSTALL_DIR, UNIT_DIR, check_only=check_only)
        print("F02 host install preflight passed (no changes)." if check_only else
              "F02 host tools installed; no services reloaded, started or enabled.")
        return 0
    except (OSError, ValueError, UnicodeError, Refused, subprocess.SubprocessError):
        print("F02 host install refused; inspect any partial installation privately.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
