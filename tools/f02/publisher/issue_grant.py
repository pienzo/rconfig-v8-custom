#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Trusted root-only local grant store. Not a setuid helper or network service.

Invoke only from an approved controller that authenticates the sender and
obtains the scope directly from rconfig:f02-authorize-grant. stdin is that
private scope, not an uploader request. stdout is a private sender response.
"""
import contextlib
import fcntl
import json
import os
import re
import secrets
import stat
import sys

if __package__:
    from .publish import (MAX_FILE, MAX_RECORD, Refused, basename, bounded_read,
                         decode, directory, exists, own_fd, rename_exclusive,
                         require, root_fd, valid_grant, window, write_all)
else:
    from publish import (MAX_FILE, MAX_RECORD, Refused, basename, bounded_read,
                         decode, directory, exists, own_fd, rename_exclusive,
                         require, root_fd, valid_grant, window, write_all)


def validate_scope(scope):
    require(set(scope) == {"version", "run", "rule", "device", "start", "deadline",
                           "filename", "max_bytes"})
    require(all(type(scope[k]) is int and 0 < scope[k] <= 9223372036854775807
                for k in ("version", "run", "rule", "device", "start", "deadline", "max_bytes")))
    require(scope["version"] == 1 and scope["start"] < scope["deadline"] <= 253402300799
            and scope["max_bytes"] <= MAX_FILE and basename(scope["filename"]))


def load_bindings(root, grants=None):
    config = decode(bounded_read(root, "device-bindings.json", 131072, 0, 0o600))
    require(set(config) == {"version", "publisher_uid", "publisher_gid", "devices"}
            and type(config["version"]) is int and config["version"] == 1)
    for k in ("publisher_uid", "publisher_gid"):
        require(type(config[k]) is int and 0 < config[k] <= 4294967294)
    if grants is not None:
        require(os.fstat(grants).st_gid == config["publisher_gid"]
                and stat.S_IMODE(os.fstat(grants).st_mode) == 0o750)
    require(type(config["devices"]) is list and 0 < len(config["devices"]) <= 1000)
    devices = {}
    uids = set()
    for entry in config["devices"]:
        require(type(entry) is dict and set(entry) == {"device", "uploader_uid", "reader_gid"})
        require(all(type(entry[k]) is int and 0 < entry[k] <= 4294967294 for k in entry))
        require(entry["device"] not in devices and entry["uploader_uid"] not in uids
                and entry["uploader_uid"] != config["publisher_uid"])
        devices[entry["device"]] = entry
        uids.add(entry["uploader_uid"])
    return config, devices


def binding(root, scope, authenticated_uid, grants):
    _, devices = load_bindings(root, grants)
    selected = devices.get(scope["device"])
    require(selected is not None and selected["uploader_uid"] == authenticated_uid)
    return selected


def issue(path, authenticated_uid, scope):
    require(os.geteuid() == 0 and type(authenticated_uid) is int and 0 < authenticated_uid <= 4294967294)
    validate_scope(scope)
    window(scope)
    os.umask(0o077)
    with contextlib.ExitStack() as stack:
        # root_fd under euid 0 requires root ownership of every ancestor.
        root = root_fd(stack, path)
        grants = directory(stack, root, "grants", owner=0)
        fcntl.flock(grants, fcntl.LOCK_EX | fcntl.LOCK_NB)
        selected = binding(root, scope, authenticated_uid, grants)
        expected = dict(scope, uploader_uid=selected["uploader_uid"], reader_gid=selected["reader_gid"])
        name = str(scope["run"]) + ".json"
        pending = ".issue-" + str(scope["run"])
        # A crash leaving a partial private grant is never auto-reissued.
        require(not exists(grants, pending))
        if exists(grants, name):
            grant = decode(bounded_read(grants, name, MAX_RECORD, 0, 0o440))
            valid_grant(grant, scope["run"])
            require({k: v for k, v in grant.items() if k != "nonce"} == expected)
        else:
            grant = dict(expected, nonce=secrets.token_hex(16))
            valid_grant(grant, scope["run"])
            raw = json.dumps(grant, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            require(len(raw) <= MAX_RECORD)
            window(scope)
            with contextlib.ExitStack() as temp_stack:
                fd = own_fd(temp_stack, os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                                                | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=grants))
                write_all(fd, raw)
                os.fchown(fd, 0, os.fstat(grants).st_gid)
                os.fchmod(fd, 0o440)
                os.fsync(fd)
            os.fsync(grants)
            window(scope)
            rename_exclusive(grants, pending, grants, name)
        os.fsync(grants)
        window(scope)
        # Deliver only sender-facing values. Never expose OS identity mapping.
        return {k: grant[k] for k in ("version", "run", "device", "start", "deadline", "filename", "nonce", "max_bytes")}


def main():
    try:
        require(os.geteuid() == 0 and len(sys.argv) == 3 and re.fullmatch(r"[1-9][0-9]{0,9}", sys.argv[2]))
        raw = sys.stdin.buffer.read(MAX_RECORD + 2)
        require(0 < len(raw) <= MAX_RECORD + 1 and raw.endswith(b"\n"))
        response = issue(sys.argv[1], int(sys.argv[2]), decode(raw[:-1]))
        sys.stdout.buffer.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")
        sys.stdout.buffer.flush()
        return 0
    except (OSError, ValueError, UnicodeError, RecursionError, Refused, AttributeError):
        print("F02 grant issuance refused.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
