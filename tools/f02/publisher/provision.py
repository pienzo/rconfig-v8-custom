#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline, fresh-layout provisioning for the Debian 12/13 managed SFTP candidate profile.

Root operator only, after approval of accounts, keys and network. No useradd,
key generation, service start, firewall change, replacement or cleanup.
"""
import base64
import contextlib
import ipaddress
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys

from controller import ENV, identities, protected_install
from issue_grant import load_bindings
from publish import Refused, bounded_read, directory, require, root_fd, write_all

WRAPPER = b"""#!/bin/sh
set -eu
# Serialize all sessions for this sender, including grant reads.
# The parent retains the lock until the SFTP child has exited.
exec 9</session.lock
/usr/bin/flock -x 9
status=0
/usr/lib/openssh/sftp-server -d /incoming -u 0027 || status=$?
exit "$status"
"""
BINARIES = ("/bin/sh", "/usr/bin/flock", "/usr/lib/openssh/sftp-server")
NEW_PATHS = ("grants", "claims", "quarantine", "published", "authorized", "sshd.conf", "provisioned-v1")


def trusted_source(path):
    resolved = Path(path).resolve(strict=True)
    for parent in resolved.parents:
        st = parent.stat()
        require(st.st_uid == 0 and stat.S_ISDIR(st.st_mode) and not st.st_mode & 0o022)
    st = resolved.stat()
    require(st.st_uid == 0 and stat.S_ISREG(st.st_mode) and not st.st_mode & 0o022
            and not st.st_mode & (stat.S_ISUID | stat.S_ISGID))
    return resolved


def run(args, timeout=15):
    result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                            timeout=timeout, env=ENV, cwd="/")
    require(result.returncode == 0 and len(result.stdout) <= 65536)
    return result.stdout


def runtime_files():
    files = set(BINARIES)
    ldd = str(trusted_source("/usr/bin/ldd"))
    for binary in BINARIES:
        trusted_source(binary)
        listing = run([ldd, binary]).decode("ascii")
        for line in listing.splitlines():
            line = line.strip()
            if line.startswith("linux-vdso.so."):
                continue
            match = re.fullmatch(r"(?:\S+ => )?(/[A-Za-z0-9_./+-]+) \(0x[0-9a-fA-F]+\)", line)
            require(match is not None)
            dependency = match[1]
            require(dependency.startswith(("/lib/", "/lib64/", "/usr/lib/", "/usr/lib64/"))
                    and os.path.normpath(dependency) == dependency)
            trusted_source(dependency)
            files.add(dependency)
    # Copy dereferenced trusted package files to their original loader paths.
    return {name: trusted_source(name) for name in sorted(files)}


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def make_dir(path, uid=0, gid=0, mode=0o755):
    path.mkdir(mode=0o700)
    os.chown(path, uid, gid)
    path.chmod(mode)
    sync_dir(path)
    sync_dir(path.parent)


def write_new(path, data, uid=0, gid=0, mode=0o644):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        write_all(fd, data)
        os.fchown(fd, uid, gid)
        os.fchmod(fd, mode)
        os.fsync(fd)
    finally:
        os.close(fd)
    sync_dir(path.parent)


def sender_key(data):
    # Accept a bare Ed25519 public key, no authorized_keys options or comments.
    match = re.fullmatch(rb"ssh-ed25519 ([A-Za-z0-9+/]+={0,2})\n?", data)
    require(match is not None)
    wire = base64.b64decode(match[1], validate=True)
    require(len(wire) == 51 and wire.startswith(b"\0\0\0\x0bssh-ed25519\0\0\0\x20")
            and base64.b64encode(wire) == match[1])
    return b"ssh-ed25519 " + match[1] + b"\n"


def require_supported_os(os_release):
    # Explicit allowlist, not a generic Linux or Debian-derived profile.
    lines = os_release.splitlines()
    require([line for line in lines if line.startswith("ID=")] == ["ID=debian"]
            and [line for line in lines if line.startswith("VERSION_ID=")] in
            [['VERSION_ID="12"'], ['VERSION_ID="13"']])


def provision(path, listen, port, *, check_only=False):
    require(os.geteuid() == 0 and re.fullmatch(r"/[A-Za-z0-9_./-]+", path)
            and os.path.normpath(path) == path and path != "/")
    address = ipaddress.ip_address(listen)
    require(not address.is_unspecified and not address.is_multicast and "%" not in listen
            and type(port) is int and 1024 <= port <= 65535)
    os.umask(0o077)
    require_supported_os(Path("/etc/os-release").read_text())
    root_path = Path(path)
    with contextlib.ExitStack() as stack:
        root = root_fd(stack, path)
        st = os.fstat(root)
        require(st.st_uid == 0 and st.st_gid == 0 and stat.S_IMODE(st.st_mode) == 0o755)
        require(all(not os.path.lexists(root_path / name) for name in NEW_PATHS))
        config, devices = load_bindings(root)
        groups = identities(config, devices)
        # Both keys are pre-provisioned by the authorized operator.
        bounded_read(root, "host_ed25519", 4096, 0, 0o600)
        host_public = run(["/usr/bin/ssh-keygen", "-y", "-P", "", "-f", path + "/host_ed25519"])
        # ssh-keygen -y may append the host key's comment.
        sender_key(b" ".join(host_public.split()[:2]))
        bounded_read(root, "publisher.pem", 4096, config["publisher_uid"], 0o600)
        public = run(["/usr/bin/openssl", "pkey", "-in", path + "/publisher.pem", "-pubout", "-outform", "DER"])
        require(len(public) == 44 and public.startswith(bytes.fromhex("302a300506032b6570032100")))
        keys = directory(stack, root, "sender-keys", owner=0)
        senders = []
        seen = set()
        for device, entry in sorted(devices.items()):
            account = pwd.getpwuid(entry["uploader_uid"])
            require(re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", account.pw_name)
                    and account.pw_shell == "/bin/sh")
            key = sender_key(bounded_read(keys, str(device) + ".pub", 4096, 0))
            require(key not in seen)
            seen.add(key)
            senders.append((device, account, groups[device], key))
        files = runtime_files()
        # sshd -t needs its OS-provided runtime directory; never create it here.
        runtime = Path("/run/sshd")
        st = runtime.lstat()
        require(stat.S_ISDIR(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022)

        if check_only:
            return

        publisher = config["publisher_uid"]
        publisher_gid = config["publisher_gid"]
        make_dir(root_path / "grants", 0, publisher_gid, 0o750)
        make_dir(root_path / "claims", publisher, publisher_gid, 0o700)
        make_dir(root_path / "quarantine")
        make_dir(root_path / "published", 0, 33, 0o750)
        make_dir(root_path / "authorized")
        matches = []
        for device, account, group, key in senders:
            jail = root_path / "quarantine" / str(device)
            make_dir(jail)
            make_dir(jail / "incoming", account.pw_uid, group, 0o750)
            make_dir(jail / "grants", 0, group, 0o750)
            make_dir(root_path / "published" / str(device), publisher, 33, 0o750)
            make_dir(root_path / "published" / (".private-" + str(device)), publisher, publisher_gid, 0o700)
            write_new(jail / "session.lock", b"", mode=0o444)
            write_new(jail / "session-lock.sh", WRAPPER, mode=0o555)
            for name, source in files.items():
                dest = jail / name.lstrip("/")
                for parent in reversed(dest.parents):
                    if parent != jail and jail in parent.parents and not parent.exists():
                        make_dir(parent)
                write_new(dest, source.read_bytes(), mode=0o555)
            make_dir(jail / "etc")
            write_new(jail / "etc/passwd",
                      f"{account.pw_name}:x:{account.pw_uid}:{group}::/incoming:/bin/sh\n".encode(), mode=0o444)
            write_new(jail / "etc/group", f"{account.pw_name}:x:{group}:\n".encode(), mode=0o444)
            write_new(jail / "etc/nsswitch.conf", b"passwd: files\ngroup: files\n", mode=0o444)
            make_dir(jail / "dev")
            os.mknod(jail / "dev/null", stat.S_IFCHR | 0o666, os.makedev(1, 3))
            (jail / "dev/null").chmod(0o666)
            sync_dir(jail / "dev")
            requests = run(["/usr/sbin/chroot", f"--userspec={account.pw_uid}:{group}",
                            f"--groups={group}", str(jail), "/usr/lib/openssh/sftp-server", "-Q", "requests"])
            require(b"open" in requests.splitlines() and b"close" in requests.splitlines())
            write_new(root_path / "authorized" / account.pw_name, key)
            matches.append(f"Match User {account.pw_name}\n    ChrootDirectory {jail}\n")

        conf = f"""Port {port}
ListenAddress {address}
HostKey {path}/host_ed25519
PidFile {path}/sshd.pid
AuthorizedKeysFile {path}/authorized/%u
AllowUsers {' '.join(account.pw_name for _, account, _, _ in senders)}
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
AuthenticationMethods publickey
PubkeyAcceptedAlgorithms ssh-ed25519
HostKeyAlgorithms ssh-ed25519
UsePAM no
StrictModes yes
DisableForwarding yes
PermitTTY no
PermitTunnel no
PermitUserRC no
PermitUserEnvironment no
MaxSessions 1
MaxAuthTries 3
ForceCommand /session-lock.sh
Subsystem sftp internal-sftp
LogLevel ERROR
""" + "\n".join(matches)
        write_new(root_path / "sshd.conf", conf.encode(), mode=0o600)
        run(["/usr/sbin/sshd", "-t", "-f", path + "/sshd.conf"])
        write_new(root_path / "provisioned-v1", b"offline-layout-validated\n", mode=0o400)


def main():
    try:
        require(os.geteuid() == 0 and len(sys.argv) == 5 and sys.argv[1] in ("--check-offline", "--apply-offline")
                and re.fullmatch(r"[1-9][0-9]{3,4}", sys.argv[4]))
        protected_install()
        trusted_source(__file__)
        check_only = sys.argv[1] == "--check-offline"
        provision(sys.argv[2], sys.argv[3], int(sys.argv[4]), check_only=check_only)
        print("F02 offline SFTP preflight passed (no layout written)." if check_only else
              "F02 offline SFTP layout prepared; listener NOT started.")
        return 0
    except (OSError, ValueError, UnicodeError, RecursionError, Refused, KeyError,
            TypeError, AttributeError, subprocess.SubprocessError):
        print("F02 offline provisioning refused; inspect partial layout privately.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
