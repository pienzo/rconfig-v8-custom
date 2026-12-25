# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline portable Managed volume provisioner. No host configuration.

The init process is separate from the services which use the volumes. A
failed attempt is fenced; recover from an operator-approved backup instead
of regenerating cryptographic identities or overwriting existing state.
"""
import base64
import contextlib
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import pwd
import grp
import re
import secrets
import stat
import subprocess
import sys

from portable.budget import Cap, add, free_guard, parse_budget, publisher_lock
from portable.inbox import Limits
from portable.sender_binding import root_directory
from publisher.publish import MAX_RECORD, Refused, basename, decode, fingerprint, require

ROOT = Path("/var/lib/rconfig-f02")
RUNTIME = Path("/run/rconfig-f02")
PUBLISHER = 60000
MAX_INPUT = 1024 * 1024
MAX_DEVICES = 1000
INGRESS_APPROVAL = "network-ingress-v1"
INGRESS_APPROVAL_VAR = "RCONFIG_PORTABLE_MANAGED_INGRESS_APPROVAL"
INGRESS_BIND_VAR = "RCONFIG_SFTP_BIND_IP"
INGRESS_PORT_VAR = "RCONFIG_SFTP_PORT"


def ingress_selection(env):
    # No implicit LAN exposure from a port number or Compose's default
    # address. The same contract is enforced on the operator CLI and by
    # the SFTP service before starting sshd.
    if INGRESS_APPROVAL_VAR not in env and INGRESS_BIND_VAR not in env:
        return None
    require(env.get(INGRESS_APPROVAL_VAR) == INGRESS_APPROVAL)
    literal, port = env.get(INGRESS_BIND_VAR, ""), env.get(INGRESS_PORT_VAR, "")
    address = ipaddress.IPv4Address(literal)
    require(str(address) == literal and 0 < address.packed[0] < 224
            and not address.is_loopback
            and re.fullmatch(r"[1-9][0-9]{0,4}", port) is not None
            and int(port) <= 65535)
    return literal, port


def serialized(data):
    return (json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n").encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def public_key(value):
    # Exact canonical, option-free OpenSSH Ed25519 public key. Comments,
    # authorized_keys options, and embedded newlines are not enrollment data.
    require(type(value) is str and re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]{68}", value))
    raw = base64.b64decode(value.split()[1], validate=True)
    require(len(raw) == 51 and raw[:19] == b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"
            and base64.b64encode(raw).decode() == value.split()[1])
    return value


def parse(raw):
    require(type(raw) is bytes and 0 < len(raw) <= MAX_INPUT)
    policy = decode(raw)
    require(set(policy) == {"version", "budget", "devices"}
            and type(policy["version"]) is int and policy["version"] == 1
            and type(policy["devices"]) is list and 0 < len(policy["devices"]) <= MAX_DEVICES)
    caps, reserve_bytes, reserve_inodes = parse_budget(serialized(policy["budget"]))
    total = add(caps["publication"], caps["metadata"])
    # Room for fixed layout and at least one grant + claim per device.
    require(caps["metadata"].files >= 12 + 9 * len(policy["devices"])
            and caps["metadata"].bytes >= MAX_RECORD * (3 * len(policy["devices"]) + 4))
    ids, rules, keys = set(), set(), set()
    for entry in policy["devices"]:
        require(type(entry) is dict and set(entry) == {"device", "rule", "filename", "public_key", "limits"})
        for key in ("device", "rule"):
            require(type(entry[key]) is int and 0 < entry[key] <= 4294967294)
        template = entry["filename"]
        require(type(template) is str and template.count("{run}") == 1
                and re.fullmatch(r"[A-Za-z0-9._-]*\{run\}[A-Za-z0-9._-]*", template)
                and basename(template.replace("{run}", "9223372036854775807")))
        key = public_key(entry["public_key"])
        require(entry["device"] not in ids and entry["rule"] not in rules and key not in keys)
        ids.add(entry["device"])
        rules.add(entry["rule"])
        keys.add(key)
        limits = Limits(**entry["limits"])
        limits.validate()
        require(limits.reserve_bytes >= reserve_bytes and limits.reserve_inodes >= reserve_inodes
                and limits.max_files >= 2
                and limits.max_file_bytes + min(MAX_RECORD, limits.max_file_bytes) <= limits.max_bytes)
        total = add(total, Cap(limits.max_bytes, limits.max_files))
    caps["total"].fits(total, Cap(0, 0))
    policy["devices"].sort(key=lambda entry: entry["device"])
    require(all(len(raw) <= (MAX_RECORD if name == "portable-budget.json" else 131072)
                for name, raw in records(policy).items()))
    require(all(len(binding(entry, uid)) <= MAX_RECORD for entry, uid in identities(policy)))
    return policy


def identities(policy):
    return [(e, 20000 + i) for i, e in enumerate(policy["devices"])]


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write(path, raw, mode, uid=0, gid=0):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(raw)
        out.flush()
        os.fchown(out.fileno(), uid, gid)
        os.fchmod(out.fileno(), mode)
        os.fsync(out.fileno())
    sync_dir(path.parent)


def mkdir(path, mode, uid=0, gid=0):
    path.mkdir(mode=0o700)
    os.chown(path, uid, gid)
    path.chmod(mode)
    sync_dir(path)
    sync_dir(path.parent)


def read(path, mode, uid=0, gid=0, limit=MAX_INPUT):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1
                and before.st_uid == uid and before.st_gid == gid
                and stat.S_IMODE(before.st_mode) == mode and before.st_size <= limit)
        raw = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        require(len(raw) == before.st_size and fingerprint(before) == fingerprint(after) == fingerprint(path.lstat()))
        return raw


def exact_dir(path, mode, uid=0, gid=0):
    st = path.lstat()
    require(stat.S_ISDIR(st.st_mode) and st.st_uid == uid and st.st_gid == gid
            and stat.S_IMODE(st.st_mode) == mode)


def records(policy):
    return {
        "device-bindings.json": serialized({"version": 1, "publisher_uid": PUBLISHER,
            "publisher_gid": PUBLISHER, "devices": [
                {"device": entry["device"], "uploader_uid": uid, "reader_gid": 33}
                for entry, uid in identities(policy)]}),
        "automation.json": serialized({"version": 1, "devices": [
            {key: entry[key] for key in ("device", "rule", "filename")}
            for entry in policy["devices"]]}),
        "portable-budget.json": serialized(policy["budget"]),
    }


def binding(entry, uid):
    return serialized({"version": 1, "device": entry["device"], "uid": uid,
                       "gid": uid, "limits": entry["limits"]})


def command(args, data=None):
    return subprocess.run(args, input=data, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=30).stdout


def key_file(path, uid, gid, mode):
    os.chown(path, uid, gid)
    path.chmod(mode)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    sync_dir(path.parent)
    return read(path, mode, uid, gid, MAX_RECORD)


def verify_runtime(runtime, policy):
    with contextlib.ExitStack() as stack:
        root_directory(stack, str(runtime))
    exact_dir(runtime, 0o755)
    exact_dir(runtime / "authorized_keys", 0o755)
    exact_dir(runtime / "portable-bindings", 0o755)
    require(set(os.listdir(runtime / "authorized_keys")) ==
            {f'f02-{e["device"]}' for e, _ in identities(policy)}
            and set(os.listdir(runtime / "portable-bindings")) ==
            {f"{uid}.json" for _, uid in identities(policy)})
    for entry, uid in identities(policy):
        require(read(runtime / "authorized_keys" / f'f02-{entry["device"]}', 0o444)
                == (entry["public_key"] + "\n").encode()
                and read(runtime / "portable-bindings" / f"{uid}.json", 0o440, 0, uid)
                == binding(entry, uid))
    require(read(runtime / "provisioning-v1", 0o400) == b"attempt-v1\n"
            and read(runtime / "enrollment.json", 0o400) == serialized(policy))
    seal = decode(read(runtime / "provisioned-v1", 0o400, limit=MAX_RECORD))
    require(set(seal) == {"version", "policy", "host", "host_public", "publisher", "publisher_public"}
            and type(seal["version"]) is int and seal["version"] == 1
            and seal["policy"] == digest(serialized(policy))
            and seal["host"] == digest(read(runtime / "host_ed25519", 0o600, limit=MAX_RECORD))
            and seal["host_public"] == digest(read(runtime / "host_ed25519.pub", 0o444, limit=MAX_RECORD))
            and seal["publisher_public"] == digest(read(runtime / "publisher.pub", 0o444, limit=MAX_RECORD)))
    return seal


def verify_layout(root, runtime, policy):
    with contextlib.ExitStack() as stack:
        root_directory(stack, str(root))
    exact_dir(root, 0o755)
    require(set(os.listdir(root)) == set(records(policy)) | {
        'publisher.pem', 'portable-publisher.lock', 'portable-ready-v1',
        'grants', 'claims', 'published', 'quarantine', 'portable-enabled'})
    exact_dir(root / 'quarantine', 0o755)
    exact_dir(root / 'published', 0o750, 0, 33)
    require(set(os.listdir(root / 'quarantine')) == {str(e['device']) for e in policy['devices']}
            and set(os.listdir(root / 'published')) == {n for e in policy['devices']
                for n in (str(e['device']), '.private-' + str(e['device']))})
    seal = verify_runtime(runtime, policy)
    require(read(runtime / "provisioning-v1", 0o400) == b"attempt-v1\n"
            and read(root / "portable-ready-v1", 0o400) == b"portable-layout-validated\n"
            and read(root / "portable-publisher.lock", 0o444) == b""
            and seal["publisher"] == digest(read(root / "publisher.pem", 0o600, PUBLISHER, PUBLISHER, MAX_RECORD)))
    for name, raw in records(policy).items():
        require(read(root / name, 0o600) == raw)
    exact_dir(root / "grants", 0o750, 0, PUBLISHER)
    exact_dir(root / "claims", 0o700, PUBLISHER, PUBLISHER)
    exact_dir(root / "published", 0o750, 0, 33)
    exact_dir(root / "quarantine", 0o755)
    exact_dir(root / "portable-enabled", 0o700)
    for entry, uid in identities(policy):
        dev = str(entry["device"])
        jail = root / "quarantine" / dev
        exact_dir(jail, 0o755)
        require(set(os.listdir(jail)) == {'incoming', 'grants', 'session.lock'})
        exact_dir(jail / "incoming", 0o750, uid, uid)
        exact_dir(jail / "grants", 0o750, 0, uid)
        require(read(jail / "session.lock", 0o444) == b"")
        exact_dir(root / "published" / dev, 0o750, PUBLISHER, 33)
        exact_dir(root / "published" / (".private-" + dev), 0o700, PUBLISHER, PUBLISHER)


def provision(root, runtime, policy):
    # Paths must be distinct, existing, root-sealed mount roots. No host
    # discovery, chmod/chown of a preexisting data directory or auto repair.
    require(root != runtime and root not in runtime.parents and runtime not in root.parents)
    with contextlib.ExitStack() as stack:
        rootfd = root_directory(stack, str(root))
        runtimefd = root_directory(stack, str(runtime))
        require((os.fstat(rootfd).st_dev, os.fstat(rootfd).st_ino) !=
                (os.fstat(runtimefd).st_dev, os.fstat(runtimefd).st_ino))
        exact_dir(root, 0o755)
        exact_dir(runtime, 0o755)
        if os.listdir(runtimefd) or os.listdir(rootfd):
            verify_layout(root, runtime, policy)
            return
        _, reserve_bytes, reserve_inodes = parse_budget(serialized(policy["budget"]))
        free_guard(rootfd, Cap(MAX_INPUT, 16 + 6 * len(policy["devices"])), reserve_bytes, reserve_inodes)
        free_guard(runtimefd, Cap(MAX_INPUT, 16 + 2 * len(policy["devices"])), reserve_bytes, reserve_inodes)
        write(runtime / "provisioning-v1", b"attempt-v1\n", 0o400)
        write(runtime / "enrollment.json", serialized(policy), 0o400)
        for name, mode, uid, gid in (
            ("grants", 0o750, 0, PUBLISHER), ("claims", 0o700, PUBLISHER, PUBLISHER),
            ("published", 0o750, 0, 33), ("quarantine", 0o755, 0, 0),
            ("portable-enabled", 0o700, 0, 0),
        ):
            mkdir(root / name, mode, uid, gid)
        mkdir(runtime / "authorized_keys", 0o755)
        mkdir(runtime / "portable-bindings", 0o755)
        for entry, uid in identities(policy):
            dev = str(entry["device"])
            jail = root / "quarantine" / dev
            mkdir(jail, 0o755)
            mkdir(jail / "incoming", 0o750, uid, uid)
            mkdir(jail / "grants", 0o750, 0, uid)
            write(jail / "session.lock", b"", 0o444)
            mkdir(root / "published" / dev, 0o750, PUBLISHER, 33)
            mkdir(root / "published" / (".private-" + dev), 0o700, PUBLISHER, PUBLISHER)
            write(runtime / "authorized_keys" / ("f02-" + dev), (entry["public_key"] + "\n").encode(), 0o444)
            write(runtime / "portable-bindings" / f"{uid}.json", binding(entry, uid), 0o440, 0, uid)
        for name, raw in records(policy).items():
            write(root / name, raw, 0o600)
        write(root / "portable-publisher.lock", b"", 0o444)
        command(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(runtime / "host_ed25519")])
        host = key_file(runtime / "host_ed25519", 0, 0, 0o600)
        hostpub = key_file(runtime / "host_ed25519.pub", 0, 0, 0o444)
        command(["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(root / "publisher.pem")])
        publisher = key_file(root / "publisher.pem", PUBLISHER, PUBLISHER, 0o600)
        pub = command(["openssl", "pkey", "-in", str(root / "publisher.pem"), "-pubout"])
        write(runtime / "publisher.pub", pub, 0o444)
        write(root / "portable-ready-v1", b"portable-layout-validated\n", 0o400)
        write(runtime / "provisioned-v1", serialized({"version": 1, "policy": digest(serialized(policy)),
            "host": digest(host), "host_public": digest(hostpub), "publisher": digest(publisher),
            "publisher_public": digest(pub)}), 0o400)
        verify_layout(root, runtime, policy)


def account(name, uid, login):
    # Container-local /etc only; refuse any preexisting conflicting identity.
    try:
        user = pwd.getpwnam(name)
    except KeyError:
        require(not any(p.pw_uid == uid or p.pw_gid == uid for p in pwd.getpwall())
                and not any(g.gr_name == name or g.gr_gid == uid for g in grp.getgrall()))
        command(["groupadd", "-g", str(uid), name])
        args = ["useradd", "-M", "-d", "/nonexistent", "-u", str(uid), "-g", str(uid),
                "-s", "/bin/sh" if login else "/usr/sbin/nologin"]
        if login:
            # Unknown high-entropy password, never accepted by sshd. Avoid
            # locked-account rejection with UsePAM=no.
            hashed = command(["openssl", "passwd", "-6", "-stdin"],
                             (secrets.token_hex(32) + "\n").encode()).decode().strip()
            args += ["-p", hashed]
        command(args + [name])
        user = pwd.getpwnam(name)
    group = grp.getgrgid(uid)
    require(user.pw_uid == user.pw_gid == uid and group.gr_name == name
            and user.pw_dir == "/nonexistent"
            and user.pw_shell == ("/bin/sh" if login else "/usr/sbin/nologin")
            and set(os.getgrouplist(name, uid)) == {uid}
            and set(group.gr_mem) <= {name}
            and all(p.pw_name == name or (p.pw_uid != uid and p.pw_gid != uid) for p in pwd.getpwall()))


def accounts(policy, *, publisher=True):
    for entry, uid in identities(policy):
        account("f02-" + str(entry["device"]), uid, True)
    if publisher:
        account("f02-publisher", PUBLISHER, False)


def stored_policy(runtime):
    with contextlib.ExitStack() as stack:
        root_directory(stack, str(runtime))
    return parse(read(runtime / "enrollment.json", 0o400))


def approval(root, runtime, device, enable):
    policy = stored_policy(runtime)
    verify_layout(root, runtime, policy)
    require(device in {entry["device"] for entry in policy["devices"]})
    marker = root / "portable-enabled" / str(device)
    with contextlib.ExitStack() as stack:
        fd = root_directory(stack, str(root))
        with publisher_lock(fd):
            if enable:
                if marker.exists():
                    require(read(marker, 0o400) == b"enabled-v1\n")
                else:
                    write(marker, b"enabled-v1\n", 0o400)
            elif marker.exists() or marker.is_symlink():
                require(read(marker, 0o400) == b"enabled-v1\n")
                marker.unlink()
                sync_dir(marker.parent)


def main():
    require(os.geteuid() == 0 and Path("/.dockerenv").is_file()
            and len(sys.argv) in (2, 3))
    os.umask(0o077)
    operation = sys.argv[1]
    if operation in {"init", "verify", "accounts"}:
        require(len(sys.argv) == 2)
        policy = parse(sys.stdin.buffer.read(MAX_INPUT + 1))
        if operation == "init":
            provision(ROOT, RUNTIME, policy)
        elif operation == "verify":
            verify_layout(ROOT, RUNTIME, policy)
        else:
            verify_runtime(RUNTIME, policy)
            accounts(policy)
        print("F02 portable provision: " + operation + " passed (not activated).")
        return
    require(os.environ.get("RCONFIG_PORTABLE_MANAGED_APPROVAL") == "managed-loopback-v1")
    if operation == "sftp":
        require(len(sys.argv) == 2)
        ingress_selection(os.environ)
        policy = stored_policy(RUNTIME)
        verify_runtime(RUNTIME, policy)
        accounts(policy, publisher=False)
        command(["/usr/sbin/sshd", "-t", "-f", "/etc/ssh/f02_sshd_config"])
        os.execv("/usr/sbin/sshd", ["/usr/sbin/sshd", "-D", "-e", "-f", "/etc/ssh/f02_sshd_config"])
    require(operation in {"enable-device", "disable-device"} and len(sys.argv) == 3
            and re.fullmatch(r"[1-9][0-9]{0,9}", sys.argv[2]))
    approval(ROOT, RUNTIME, int(sys.argv[2]), operation == "enable-device")
    print("F02 portable device approval updated (not backup SUCCESS).")


if __name__ == "__main__":
    try:
        main()
    except (Refused, OSError, ValueError, KeyError, TypeError, RecursionError, subprocess.SubprocessError):
        print("F02 portable provision refused.", file=sys.stderr)
        sys.exit(1)
