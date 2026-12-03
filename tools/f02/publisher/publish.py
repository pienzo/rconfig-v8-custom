#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Linux managed delivery publisher. Run as a dedicated non-root identity.

stdout is a private signed envelope, NOT a log or a SUCCESS notification.
The caller must pipe it to the local reader bridge and check both exit codes.
No uploader can invoke this program or write its grants, claims or output.
"""
import base64
import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time

MAX_FILE = 1073741824
MAX_RECORD = 4096
DOMAIN = b"rconfig-f02-publication-v1\0"
OPEN_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
OPEN_FILE = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC


class Refused(Exception):
    pass


def require(ok):
    if not ok:
        raise Refused()


def own_fd(stack, fd):
    stack.callback(os.close, fd)
    return fd


def trusted(st):
    return st.st_uid in (0, os.geteuid()) and not st.st_mode & 0o022


def directory(stack, parent, name, owner=None, private=False):
    fd = own_fd(stack, os.open(name, OPEN_DIR, dir_fd=parent))
    st = os.fstat(fd)
    require(trusted(st) if owner is None else st.st_uid == owner and not st.st_mode & 0o022)
    require(not private or stat.S_IMODE(st.st_mode) == 0o700)
    return fd


def root_fd(stack, path):
    # All ancestors must be protected, not merely the last component.
    require(path.startswith("/") and path != "/" and os.path.normpath(path) == path)
    fd = own_fd(stack, os.open("/", OPEN_DIR))
    require(trusted(os.fstat(fd)))
    for part in path.split("/")[1:]:
        fd = directory(stack, fd, part)
    return fd


def fingerprint(st):
    return (st.st_dev, st.st_ino, st.st_uid, st.st_gid, st.st_mode,
            st.st_nlink, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def snapshot(fd, parent, name):
    st = os.fstat(fd)
    require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
    require(fingerprint(st) == fingerprint(os.stat(name, dir_fd=parent, follow_symlinks=False)))
    return st


def bounded_read(parent, name, limit, owner, mode=None):
    with contextlib.ExitStack() as stack:
        fd = own_fd(stack, os.open(name, OPEN_FILE, dir_fd=parent))
        before = snapshot(fd, parent, name)
        require(before.st_uid == owner and 0 < before.st_size <= limit)
        if mode is not None:
            require(stat.S_IMODE(before.st_mode) == mode)
        data = bytearray()
        while True:
            chunk = os.read(fd, min(65536, limit + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            require(len(data) <= limit)
        require(len(data) == before.st_size and fingerprint(snapshot(fd, parent, name)) == fingerprint(before))
        return bytes(data)


def strict_pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result)
        result[key] = value
    return result


def decode(raw):
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_pairs)
    require(type(value) is dict)
    return value


def basename(name):
    return (type(name) is str and name not in ("", ".", "..", "backup.ready.json")
            and len(name.encode("utf-8")) <= 255 and "/" not in name and "\\" not in name
            and not any(ord(ch) < 32 or ord(ch) == 127 for ch in name))


def valid_grant(grant, run):
    require(set(grant) == {"version", "run", "rule", "device", "start", "deadline",
                           "nonce", "filename", "uploader_uid", "reader_gid", "max_bytes"})
    for key in ("version", "run", "rule", "device", "start", "deadline",
                "uploader_uid", "reader_gid", "max_bytes"):
        require(type(grant[key]) is int and 0 < grant[key] <= 9223372036854775807)
    require(grant["version"] == 1 and grant["run"] == run
            and grant["start"] < grant["deadline"] <= 253402300799
            and grant["uploader_uid"] != os.geteuid()
            and grant["uploader_uid"] <= 4294967294 and grant["reader_gid"] <= 4294967294
            and grant["max_bytes"] <= MAX_FILE
            and type(grant["nonce"]) is str and re.fullmatch(r"[a-f0-9]{32}", grant["nonce"])
            and basename(grant["filename"]))


def window(grant):
    require(grant["start"] <= int(time.time()) < grant["deadline"])


def valid_manifest(value, grant):
    require(set(value) == {"version", "device", "nonce", "filename", "size", "sha256"})
    require(type(value["version"]) is int and value["version"] == 1
            and type(value["device"]) is int and value["device"] == grant["device"]
            and value["nonce"] == grant["nonce"] and value["filename"] == grant["filename"]
            and type(value["size"]) is int and 0 < value["size"] <= grant["max_bytes"]
            and type(value["sha256"]) is str and re.fullmatch(r"[a-f0-9]{64}", value["sha256"]))


def write_all(fd, data):
    view = memoryview(data)
    while view:
        count = os.write(fd, view)
        require(count > 0)
        view = view[count:]


def stream_copy(fd, maximum, output=None):
    total = 0
    digest = hashlib.sha256()
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        total += len(chunk)
        require(total <= maximum)
        digest.update(chunk)
        if output is not None:
            write_all(output, chunk)
    return total, digest.hexdigest()


def exists(parent, name):
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def rename_exclusive(src, pending, dst, name):
    # Linux renameat2(RENAME_NOREPLACE); never degrade to overwriting rename.
    libc = ctypes.CDLL(None, use_errno=True)
    rename = libc.renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    require(rename(src, os.fsencode(pending), dst, os.fsencode(name), 1) == 0)


def inspect_copy(parent, name, grant, record, pending=False):
    with contextlib.ExitStack() as stack:
        fd = own_fd(stack, os.open(name, OPEN_FILE, dir_fd=parent))
        before = snapshot(fd, parent, name)
        require(before.st_uid == os.geteuid() and before.st_gid == grant["reader_gid"]
                and stat.S_IMODE(before.st_mode) == 0o440
                and (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_size)
                == (record["dev"], record["ino"], record["mtime_ns"], record["size"]))
        if pending:
            require(before.st_ctime_ns == record["ctime_ns"])
        require(stream_copy(fd, grant["max_bytes"]) == (record["size"], record["sha256"]))
        require(fingerprint(snapshot(fd, parent, name)) == fingerprint(before))
        return before


def prepare(source, private, claims, pending, claim_name, grant, final):
    # No orphan from an uncommitted crash is automatically trusted.
    require(not exists(private, pending) and not exists(final, grant["filename"]))
    value = decode(bounded_read(source, "backup.ready.json", MAX_RECORD, grant["uploader_uid"]))
    valid_manifest(value, grant)
    created = False
    claimed = False
    try:
        with contextlib.ExitStack() as stack:
            fd = own_fd(stack, os.open(grant["filename"], OPEN_FILE, dir_fd=source))
            before = snapshot(fd, source, grant["filename"])
            require(before.st_uid == grant["uploader_uid"] and before.st_size == value["size"])
            out = own_fd(stack, os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                        0o600, dir_fd=private))
            created = True
            require(stream_copy(fd, value["size"], out) == (value["size"], value["sha256"]))
            require(fingerprint(snapshot(fd, source, grant["filename"])) == fingerprint(before))
            os.fchown(out, -1, grant["reader_gid"])
            os.fchmod(out, 0o440)
            os.fsync(out)
            st = snapshot(out, private, pending)
            record = {"grant": grant, "size": value["size"], "sha256": value["sha256"],
                      "dev": st.st_dev, "ino": st.st_ino, "mtime_ns": st.st_mtime_ns,
                      "ctime_ns": st.st_ctime_ns}
        os.fsync(private)
        window(grant)
        # Once the exclusive claim is created, preserve the inode even if
        # writing/fsync fails. A partial claim requires explicit reconciliation.
        with contextlib.ExitStack() as stack:
            fd = own_fd(stack, os.open(claim_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                       0o600, dir_fd=claims))
            claimed = True
            write_all(fd, json.dumps(record, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
            os.fsync(fd)
        os.fsync(claims)
        return record
    finally:
        if created and not claimed:
            os.unlink(pending, dir_fd=private)
            os.fsync(private)


def validate_record(record, grant):
    require(set(record) == {"grant", "size", "sha256", "dev", "ino", "mtime_ns", "ctime_ns"}
            and record["grant"] == grant)
    require(type(record["sha256"]) is str and re.fullmatch(r"[a-f0-9]{64}", record["sha256"]))
    require(all(type(record[k]) is int and record[k] >= 0
                for k in ("size", "dev", "ino", "mtime_ns", "ctime_ns"))
            and 0 < record["size"] <= grant["max_bytes"] and record["ino"] > 0)


def sign(root, payload):
    # Open a protected PEM key; no secret in argv/env/output. OpenSSL
    # Ed25519 one-shot input must be seekable, so use an anonymous memfd.
    with contextlib.ExitStack() as stack:
        key = own_fd(stack, os.open("publisher.pem", OPEN_FILE, dir_fd=root))
        st = snapshot(key, root, "publisher.pem")
        require(st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) == 0o600 and 0 < st.st_size <= 4096)
        data = own_fd(stack, os.memfd_create("f02-proof", os.MFD_CLOEXEC))
        write_all(data, DOMAIN + payload)
        os.lseek(data, 0, os.SEEK_SET)
        key_path = "/proc/self/fd/" + str(key)
        public = subprocess.run(["/usr/bin/openssl", "pkey", "-in", key_path, "-pubout", "-outform", "DER"],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=5, pass_fds=(key,))
        require(public.returncode == 0 and len(public.stdout) == 44
                and public.stdout.startswith(bytes.fromhex("302a300506032b6570032100")))
        os.lseek(key, 0, os.SEEK_SET)
        result = subprocess.run(["/usr/bin/openssl", "pkeyutl", "-sign", "-rawin", "-inkey", key_path,
                                 "-in", "/proc/self/fd/" + str(data)],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=5, pass_fds=(key, data))
        require(result.returncode == 0 and len(result.stdout) == 64
                and fingerprint(snapshot(key, root, "publisher.pem")) == fingerprint(st))
        return base64.b64encode(payload) + b"." + base64.b64encode(result.stdout)


def publish(path, run):
    require(os.geteuid() != 0 and type(run) is int and 0 < run <= 9223372036854775807)
    # Restrict files created by the publisher even with a permissive caller.
    os.umask(0o077)
    with contextlib.ExitStack() as stack:
        root = root_fd(stack, path)
        grants = directory(stack, root, "grants", owner=0)
        grant = decode(bounded_read(grants, str(run) + ".json", MAX_RECORD, 0, 0o440))
        valid_grant(grant, run)
        window(grant)
        claims = directory(stack, root, "claims", owner=os.geteuid(), private=True)
        quarantine = directory(stack, root, "quarantine")
        jail = directory(stack, quarantine, str(grant["device"]))
        lock = own_fd(stack, os.open("session.lock", OPEN_FILE, dir_fd=jail))
        lock_st = snapshot(lock, jail, "session.lock")
        require(trusted(lock_st) and lock_st.st_uid == 0)
        # The managed upload service must hold a shared lock on this inode
        # from before opening any upload until the last writer has exited.
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(fingerprint(snapshot(lock, jail, "session.lock")) == fingerprint(lock_st))
        published = directory(stack, root, "published")
        final = directory(stack, published, str(grant["device"]), owner=os.geteuid())
        private = directory(stack, published, ".private-" + str(grant["device"]),
                            owner=os.geteuid(), private=True)
        require(os.fstat(final).st_dev == os.fstat(private).st_dev
                and os.fstat(final).st_gid == grant["reader_gid"]
                and stat.S_IMODE(os.fstat(final).st_mode) == 0o750)
        pending = ".pending-" + grant["nonce"]
        claim_name = grant["nonce"] + ".json"
        name = grant["filename"]
        if exists(claims, claim_name):
            record = decode(bounded_read(claims, claim_name, MAX_RECORD, os.geteuid(), 0o600))
        else:
            source = directory(stack, jail, "incoming", owner=grant["uploader_uid"])
            record = prepare(source, private, claims, pending, claim_name, grant, final)
        validate_record(record, grant)
        # Exactly one location. Recover the same inode, never copy again.
        is_pending = exists(private, pending)
        is_final = exists(final, name)
        require(is_pending != is_final)
        if is_pending:
            inspect_copy(private, pending, grant, record, pending=True)
            window(grant)
            rename_exclusive(private, pending, final, name)
        # Re-fsync both directories even on a retry after publication.
        os.fsync(final)
        os.fsync(private)
        st = inspect_copy(final, name, grant, record)
        window(grant)
        payload = json.dumps([1, run, grant["rule"], grant["device"], grant["start"],
                              grant["deadline"], grant["nonce"], name, record["sha256"],
                              st.st_size, st.st_dev, st.st_ino, st.st_mtime_ns // 1000000000,
                              st.st_ctime_ns // 1000000000, st.st_mtime_ns % 1000000000,
                              st.st_ctime_ns % 1000000000],
                             separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        envelope = sign(root, payload)
        require(len(envelope) <= MAX_RECORD)
        window(grant)
        return envelope


def main():
    try:
        require(len(sys.argv) == 3 and re.fullmatch(r"[1-9][0-9]{0,18}", sys.argv[2]))
        envelope = publish(sys.argv[1], int(sys.argv[2]))
        sys.stdout.buffer.write(envelope + b"\n")
        sys.stdout.buffer.flush()
        return 0
    except (OSError, ValueError, UnicodeError, RecursionError, Refused, AttributeError,
            subprocess.SubprocessError):
        print("F02 publication refused.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
