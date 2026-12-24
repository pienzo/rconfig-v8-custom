# SPDX-License-Identifier: GPL-3.0-or-later
"""Root-sealed per-UID policy selection for the isolated SFTP container."""
import contextlib
import os
import stat

from portable.inbox import Limits, MAX_INTEGER
from portable.session import sender_session
from publisher.publish import (MAX_RECORD, OPEN_DIR, OPEN_FILE, decode,
                               fingerprint, require, snapshot)

BINDINGS = "/run/rconfig-f02/portable-bindings"
QUARANTINE = "/var/lib/rconfig-f02/quarantine"


def root_directory(stack, path):
    require(path.startswith("/") and path != "/" and os.path.normpath(path) == path)
    fd = os.open("/", OPEN_DIR)
    stack.callback(os.close, fd)
    for part in [""] + path.split("/")[1:]:
        if part:
            fd = os.open(part, OPEN_DIR, dir_fd=fd)
            stack.callback(os.close, fd)
        st = os.fstat(fd)
        require(st.st_uid == 0 and not st.st_mode & 0o022)
    return fd


def parse_policy(raw, uid, gid):
    require(type(raw) is bytes and 0 < len(raw) <= MAX_RECORD)
    policy = decode(raw)
    require(set(policy) == {"version", "device", "uid", "gid", "limits"})
    require(type(policy["version"]) is int and policy["version"] == 1
            and type(policy["device"]) is int and 0 < policy["device"] <= MAX_INTEGER
            and type(policy["uid"]) is int and policy["uid"] == uid
            and type(policy["gid"]) is int and policy["gid"] == gid
            and 0 < uid < 4294967295 and 0 < gid < 4294967295)
    values = policy["limits"]
    require(type(values) is dict and set(values) == {
        "max_bytes", "max_files", "max_file_bytes", "reserve_bytes", "reserve_inodes"})
    limits = Limits(**values)
    limits.validate()
    return policy["device"], limits


def load_policy(directory, uid, gid):
    name = str(uid) + ".json"
    fd = os.open(name, OPEN_FILE, dir_fd=directory)
    try:
        before = snapshot(fd, directory, name)
        require(before.st_uid == 0 and before.st_gid == gid
                and stat.S_IMODE(before.st_mode) == 0o440
                and 0 < before.st_size <= MAX_RECORD)
        raw = os.read(fd, MAX_RECORD + 1)
        require(len(raw) == before.st_size
                and fingerprint(snapshot(fd, directory, name)) == fingerprint(before))
        return parse_policy(raw, uid, gid)
    finally:
        os.close(fd)


@contextlib.contextmanager
def bound_session():
    uid, gid = os.geteuid(), os.getegid()
    require(uid == os.getuid() and gid == os.getgid()
            and uid > 0 and gid > 0 and set(os.getgroups()) <= {gid})
    with contextlib.ExitStack() as stack:
        directory = root_directory(stack, BINDINGS)
        device, limits = load_policy(directory, uid, gid)
        jail = root_directory(stack, QUARANTINE + "/" + str(device))
        with sender_session(jail, limits) as session:
            yield session
