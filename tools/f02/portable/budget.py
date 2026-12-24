# SPDX-License-Identifier: GPL-3.0-or-later
"""Portable logical storage accounting, not kernel quota enforcement.

All publisher/grant writers must hold the same process-shared lock. Sender
growth is separately capped by the authenticated adapter's sealed policy.
Never delete files/claims to make room. Unrelated filesystem writers and
physical allocation overhead are outside this accounting contract.
"""
import contextlib
from dataclasses import dataclass
import fcntl
import os
import re
import stat

from portable.inbox import MAX_INTEGER, MANIFEST, valid_name
from portable.sender_binding import load_policy
from publisher.controller import identities
from publisher.issue_grant import load_bindings
from publisher.publish import (MAX_FILE, MAX_RECORD, OPEN_DIR, OPEN_FILE,
                               basename, bounded_read, decode, directory,
                               exists, fingerprint, own_fd, require, snapshot,
                               valid_grant)


@dataclass(frozen=True)
class Cap:
    bytes: int
    files: int

    def validate(self):
        require(type(self.bytes) is int and 0 < self.bytes <= MAX_INTEGER
                and type(self.files) is int and 0 < self.files <= 100000)

    def fits(self, used, growth):
        require(used.bytes + growth.bytes <= self.bytes
                and used.files + growth.files <= self.files)


def parse_budget(raw):
    policy = decode(raw)
    require(set(policy) == {"version", "total", "publication", "metadata",
                            "reserve_bytes", "reserve_inodes"}
            and type(policy["version"]) is int and policy["version"] == 1)
    caps = {}
    for key in ("total", "publication", "metadata"):
        value = policy[key]
        require(type(value) is dict and set(value) == {"bytes", "files"})
        caps[key] = Cap(**value)
        caps[key].validate()
    for key, floor in (("reserve_bytes", 64 * 1024 * 1024), ("reserve_inodes", 128)):
        require(type(policy[key]) is int and floor <= policy[key] <= MAX_INTEGER)
    return caps, policy["reserve_bytes"], policy["reserve_inodes"]


def add(a, b):
    return Cap(a.bytes + b.bytes, a.files + b.files)


def record_inventory(fd, cap, validate, used=Cap(0, 0)):
    """Bound enumeration, reject unexpected objects, count incomplete writes."""
    dev = os.fstat(fd).st_dev
    with contextlib.ExitStack() as stack:
        fresh = own_fd(stack, os.open(".", OPEN_DIR, dir_fd=fd))
        with os.scandir(fresh) as entries:
            for entry in entries:
                st = entry.stat(follow_symlinks=False)
                require(stat.S_ISREG(st.st_mode) and st.st_dev == dev
                        and st.st_nlink == 1 and st.st_size >= 0)
                validate(entry.name, st)
                used = add(used, Cap(st.st_size, 1))
                cap.fits(used, Cap(0, 0))
    return used


def check_entries(fd, expected):
    # Bound enumeration even if the directory has unexpected contents.
    seen = set()
    with contextlib.ExitStack() as stack:
        fresh = own_fd(stack, os.open(".", OPEN_DIR, dir_fd=fd))
        with os.scandir(fresh) as entries:
            for entry in entries:
                require(entry.name in expected and entry.name not in seen)
                seen.add(entry.name)
    require(seen == expected)


def free_guard(fd, growth, reserve_bytes, reserve_inodes):
    usage = os.fstatvfs(fd)
    unit = usage.f_frsize
    require(unit > 0 and usage.f_bavail >= 0 and usage.f_files > 0
            and usage.f_favail >= 0 and not usage.f_flag & os.ST_RDONLY)
    # Include block rounding and per-file metadata overhead. This is only
    # a headroom check: another workload may still consume free space.
    allocation = ((growth.bytes + unit - 1) // unit + 2 * growth.files) * unit
    require(usage.f_bavail * unit >= reserve_bytes + allocation
            and usage.f_favail >= reserve_inodes + growth.files)


@contextlib.contextmanager
def publisher_lock(root):
    fd = os.open("portable-publisher.lock", OPEN_FILE, dir_fd=root)
    try:
        st = snapshot(fd, root, "portable-publisher.lock")
        require(st.st_uid == st.st_gid == 0 and st.st_dev == os.fstat(root).st_dev
                and stat.S_IMODE(st.st_mode) == 0o444 and st.st_size == 0)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(fingerprint(snapshot(fd, root, "portable-publisher.lock")) == fingerprint(st))
        # Never explicitly unlock: the child publisher inherits this same
        # open-file description and retains exclusivity if its parent dies.
        yield fd
    finally:
        os.close(fd)


class Budget:
    """Hold only inside publisher_lock; rescan before each growth phase."""

    def __init__(self, stack, root, policies):
        self.root = root
        self.caps, self.reserve_bytes, self.reserve_inodes = parse_budget(
            bounded_read(root, "portable-budget.json", MAX_RECORD, 0, 0o600))
        self.config, self.devices = load_bindings(root)
        self.groups = identities(self.config, self.devices)
        self.publisher = self.config["publisher_uid"]
        self.publisher_gid = self.config["publisher_gid"]
        self.grants = directory(stack, root, "grants", owner=0)
        require(os.fstat(self.grants).st_gid == self.publisher_gid
                and stat.S_IMODE(os.fstat(self.grants).st_mode) == 0o750)
        self.claims = directory(stack, root, "claims", owner=self.publisher, private=True)
        quarantine = directory(stack, root, "quarantine", owner=0)
        published = directory(stack, root, "published", owner=0)
        check_entries(quarantine, {str(d) for d in self.devices})
        check_entries(published, {name for d in self.devices
                                  for name in (str(d), ".private-" + str(d))})
        check_entries(policies, {str(v["uploader_uid"]) + ".json" for v in self.devices.values()})
        filesystem = os.fstat(root).st_dev
        # Count fixed protected state and directory/lock inodes as metadata,
        # not as an unbounded exemption. Provisioning must be offline.
        fixed_files = {
            "publisher.pem": (self.publisher, 0o600, MAX_RECORD),
            "automation.json": (0, 0o600, 131072),
            "device-bindings.json": (0, 0o600, 131072),
            "portable-budget.json": (0, 0o600, MAX_RECORD),
            "portable-ready-v1": (0, 0o400, MAX_RECORD),
            "portable-publisher.lock": (0, 0o444, 0),
        }
        check_entries(root, set(fixed_files) | {"grants", "claims", "quarantine",
                                              "published", "portable-enabled"})
        self.fixed = Cap(0, 6)  # root + five protected directories
        for name, (owner, mode, maximum) in fixed_files.items():
            st = os.stat(name, dir_fd=root, follow_symlinks=False)
            require(stat.S_ISREG(st.st_mode) and st.st_uid == owner
                    and stat.S_IMODE(st.st_mode) == mode and st.st_nlink == 1
                    and st.st_dev == filesystem and 0 <= st.st_size <= maximum)
            self.fixed = add(self.fixed, Cap(st.st_size, 1))
        enabled = directory(stack, root, "portable-enabled", owner=0, private=True)
        require(os.fstat(enabled).st_dev == filesystem)

        def marker(name, st):
            require(name in {str(d) for d in self.devices} and st.st_uid == 0
                    and stat.S_IMODE(st.st_mode) == 0o400 and st.st_size == 11)

        self.fixed = record_inventory(enabled, self.caps["metadata"], marker, self.fixed)
        self.dirs = {}
        self.limits = {}
        total = add(self.caps["publication"], self.caps["metadata"])
        for device, binding in self.devices.items():
            uid, gid = binding["uploader_uid"], self.groups[device]
            selected, limits = load_policy(policies, uid, gid)
            require(selected == device and limits.reserve_bytes >= self.reserve_bytes
                    and limits.reserve_inodes >= self.reserve_inodes)
            self.limits[device] = limits
            total = add(total, Cap(limits.max_bytes, limits.max_files))
            jail = directory(stack, quarantine, str(device), owner=0)
            check_entries(jail, {"incoming", "grants", "session.lock"})
            incoming = directory(stack, jail, "incoming", owner=uid)
            delivery = directory(stack, jail, "grants", owner=0)
            final = directory(stack, published, str(device), owner=self.publisher)
            private = directory(stack, published, ".private-" + str(device),
                                owner=self.publisher, private=True)
            for fd, group in ((incoming, gid), (delivery, gid), (final, 33)):
                st = os.fstat(fd)
                require(st.st_gid == group and stat.S_IMODE(st.st_mode) == 0o750)
            require(all(os.fstat(fd).st_dev == filesystem for fd in
                        (self.grants, self.claims, quarantine, published, jail,
                         incoming, delivery, final, private)))
            lock_st = os.stat("session.lock", dir_fd=jail, follow_symlinks=False)
            require(stat.S_ISREG(lock_st.st_mode) and lock_st.st_uid == lock_st.st_gid == 0
                    and lock_st.st_dev == filesystem and lock_st.st_nlink == 1
                    and stat.S_IMODE(lock_st.st_mode) == 0o444 and lock_st.st_size == 0)
            self.fixed = add(self.fixed, Cap(0, 6))  # five directories + lock
            self.dirs[device] = (incoming, delivery, final, private)
        self.caps["total"].fits(total, Cap(0, 0))

    def inventory(self):
        def grant_file(name, st, group, prefix):
            require(st.st_uid == 0 and st.st_size <= MAX_RECORD)
            if re.fullmatch(r"[1-9][0-9]{0,18}\.json", name):
                require(st.st_gid == group and stat.S_IMODE(st.st_mode) == 0o440
                        and st.st_size > 0)
            else:
                require(re.fullmatch(prefix + r"[1-9][0-9]{0,18}", name)
                        and stat.S_IMODE(st.st_mode) in (0o600, 0o440))

        def claim_file(name, st):
            require(re.fullmatch(r"[a-f0-9]{32}\.json", name)
                    and st.st_uid == self.publisher and st.st_size <= MAX_RECORD
                    and stat.S_IMODE(st.st_mode) == 0o600)

        def publication_file(name, st, pending):
            require(st.st_uid == self.publisher and st.st_size <= MAX_FILE)
            if pending:
                require(re.fullmatch(r"\.pending-[a-f0-9]{32}", name)
                        and stat.S_IMODE(st.st_mode) in (0o600, 0o440))
            else:
                require(basename(name) and st.st_gid == 33 and st.st_size > 0
                        and stat.S_IMODE(st.st_mode) == 0o440)

        metadata = record_inventory(self.grants, self.caps["metadata"],
            lambda n, s: grant_file(n, s, self.publisher_gid, r"\.issue-"), self.fixed)
        metadata = record_inventory(self.claims, self.caps["metadata"], claim_file, metadata)
        publication = Cap(0, 0)
        uploads = {}
        for device, (incoming, delivery, final, private) in self.dirs.items():
            uid, gid = self.devices[device]["uploader_uid"], self.groups[device]
            limit = self.limits[device]

            def upload_file(name, st):
                require(valid_name(name) and st.st_uid == uid and st.st_gid == gid
                        and stat.S_IMODE(st.st_mode) == 0o640
                        and st.st_size <= (min(MAX_RECORD, limit.max_file_bytes)
                                           if name == MANIFEST else limit.max_file_bytes))

            uploads[device] = record_inventory(incoming, Cap(limit.max_bytes, limit.max_files),
                                               upload_file)
            metadata = record_inventory(delivery, self.caps["metadata"],
                lambda n, s: grant_file(n, s, gid, r"\.deliver-"), metadata)
            publication = record_inventory(final, self.caps["publication"],
                lambda n, s: publication_file(n, s, False), publication)
            publication = record_inventory(private, self.caps["publication"],
                lambda n, s: publication_file(n, s, True), publication)
        return uploads, publication, metadata

    def check(self, device, run, phase, extra=0, upload=0, publication=0):
        """Check prospective growth; an existing claim reserves no second copy."""
        uploads, used_pub, used_meta = self.inventory()
        limit = self.limits[device]
        name = str(run) + ".json"
        incoming, delivery, final, private = self.dirs[device]
        new_upload = Cap(0, 0)
        if phase == "grant":
            # Room for both grant records, including recovery of missing delivery.
            records = int(not exists(self.grants, name)) + int(not exists(delivery, name))
            meta_growth = Cap(records * MAX_RECORD, records)
            require(upload <= limit.max_file_bytes)
            if upload:
                new_upload = Cap(upload + min(MAX_RECORD, limit.max_file_bytes), 2)
            pub_growth = Cap(publication, int(publication > 0))
        else:
            require(phase == "publish")
            grant = decode(bounded_read(self.grants, name, MAX_RECORD, 0, 0o440))
            valid_grant(grant, run)
            require(grant["device"] == device and grant["max_bytes"] <= limit.max_file_bytes)
            claimed = exists(self.claims, grant["nonce"] + ".json")
            meta_growth = Cap(0, 0) if claimed else Cap(MAX_RECORD, 1)
            pub_growth = Cap(0, 0) if claimed else Cap(publication, 1)
        Cap(limit.max_bytes, limit.max_files).fits(uploads[device], new_upload)
        self.caps["metadata"].fits(used_meta, meta_growth)
        self.caps["publication"].fits(used_pub, pub_growth)
        free_guard(self.root, add(add(new_upload, meta_growth), pub_growth),
                   self.reserve_bytes, self.reserve_inodes)
