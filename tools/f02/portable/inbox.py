#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Portable, bounded flat incoming-directory operations (not an SFTP server).

Only an authenticated, confined adapter may open the trusted per-device jail
descriptor and supply the sealed limits. All sender writes must pass through
this API. Do not expose a parallel shell, ordinary sftp-server or writable
mount to a sender. No change to legacy host-managed paths or receipt authority.
"""
import contextlib
from dataclasses import dataclass
import fcntl
import os
import stat
import threading

from publisher.publish import (MAX_FILE, MAX_RECORD, OPEN_DIR, OPEN_FILE,
                               basename, fingerprint, rename_exclusive,
                               require, snapshot)

MAX_CHUNK = 256 * 1024
MAX_FILES = 10000
MAX_INTEGER = (1 << 63) - 1
MANIFEST = "backup.ready.json"


@dataclass(frozen=True)
class Limits:
    max_bytes: int
    max_files: int
    max_file_bytes: int
    reserve_bytes: int
    reserve_inodes: int

    def validate(self):
        require(all(type(value) is int and 0 < value <= MAX_INTEGER
                    for value in (self.max_bytes, self.max_files,
                                  self.max_file_bytes, self.reserve_bytes,
                                  self.reserve_inodes)))
        require(self.max_files <= MAX_FILES
                and self.max_file_bytes <= min(MAX_FILE, self.max_bytes)
                and self.reserve_bytes >= 64 * 1024 * 1024
                and self.reserve_inodes >= 128)


def valid_name(name):
    try:
        return type(name) is str and (name == MANIFEST or basename(name))
    except UnicodeError:
        return False


def regular(st, device, owner):
    require(stat.S_ISREG(st.st_mode) and st.st_dev == device
            and st.st_uid == owner and st.st_nlink == 1
            and not st.st_mode & 0o7022 and st.st_size >= 0)


@contextlib.contextmanager
def locked_inbox(jail_fd, limits):
    """Exclusive session lock shared with the existing publisher.

    The caller must provide an already verified root-owned jail in production
    and enforce the authenticated sender's dedicated OS identity. No user path
    or caller-supplied UID is accepted here. The lock must survive the entire
    authenticated session, including failures and final handle close.
    """
    require(type(limits) is Limits)
    limits.validate()
    jail = os.fstat(jail_fd)
    require(stat.S_ISDIR(jail.st_mode) and not jail.st_mode & 0o022)
    with contextlib.ExitStack() as stack:
        lock = os.open("session.lock", OPEN_FILE, dir_fd=jail_fd)
        stack.callback(os.close, lock)
        lock_st = snapshot(lock, jail_fd, "session.lock")
        regular(lock_st, jail.st_dev, jail.st_uid)
        require(stat.S_IMODE(lock_st.st_mode) == 0o444 and lock_st.st_size == 0)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(fingerprint(snapshot(lock, jail_fd, "session.lock"))
                == fingerprint(lock_st))
        inbound = os.open("incoming", OPEN_DIR, dir_fd=jail_fd)
        stack.callback(os.close, inbound)
        st = os.fstat(inbound)
        require(st.st_dev == jail.st_dev and st.st_uid == os.geteuid()
                and stat.S_IMODE(st.st_mode) == 0o750)
        inbox = _Inbox(inbound, limits)
        try:
            inbox.inventory()
            yield inbox
        finally:
            # Close admission before the lock (and directory) can be released.
            with inbox._guard:
                inbox._closed = True


class _Inbox:
    """One trusted session; serialize parallel requests within that session.

    Logical bytes and regular file count are enforced before every growth.
    statvfs reserves are a best-effort filesystem headroom safeguard, not a
    kernel quota or guarantee against unrelated host writers/CoW allocation.
    No database, file content logging, grant, proof or SUCCESS creation.
    """

    def __init__(self, inbound, limits):
        self._fd = inbound
        self._limits = limits
        self._guard = threading.RLock()
        self._closed = False
        self._device = os.fstat(inbound).st_dev
        self._owner = os.geteuid()

    def _limit(self, name):
        require(valid_name(name))
        return min(self._limits.max_file_bytes, MAX_RECORD) if name == MANIFEST else self._limits.max_file_bytes

    def _scan(self):
        require(not self._closed)
        result = {}
        total = 0
        # A fresh directory description avoids sharing an iterator's offset.
        fd = os.open(".", OPEN_DIR, dir_fd=self._fd)
        try:
            with os.scandir(fd) as entries:
                for entry in entries:
                    require(len(result) < self._limits.max_files)
                    st = entry.stat(follow_symlinks=False)
                    regular(st, self._device, self._owner)
                    require(st.st_size <= self._limit(entry.name))
                    total += st.st_size
                    require(total <= self._limits.max_bytes)
                    result[entry.name] = st
        finally:
            os.close(fd)
        return result, total

    def inventory(self):
        with self._guard:
            files, size = self._scan()
            return len(files), size

    def _free(self, write_bytes, new_files=0):
        usage = os.fstatvfs(self._fd)
        unit = usage.f_frsize
        require(unit > 0 and usage.f_bavail >= 0 and usage.f_files > 0
                and usage.f_favail >= 0 and not usage.f_flag & os.ST_RDONLY)
        # Conservatively include a block for metadata; even overwrites can
        # allocate on copy-on-write storage. Do not claim a physical quota.
        allocation = ((write_bytes + unit - 1) // unit + 1) * unit
        require(usage.f_bavail * unit >= self._limits.reserve_bytes + allocation
                and usage.f_favail >= self._limits.reserve_inodes + new_files)

    @contextlib.contextmanager
    def _existing(self, name, files, flags, expected=None):
        require(valid_name(name) and name in files)
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                     dir_fd=self._fd)
        try:
            st = snapshot(fd, self._fd, name)
            regular(st, self._device, self._owner)
            require(fingerprint(st) == fingerprint(files[name]))
            require(expected is None or (st.st_dev, st.st_ino) == expected)
            yield fd, st
        finally:
            os.close(fd)

    def entries(self):
        with self._guard:
            files, _ = self._scan()
            return dict(files)

    def pin(self, name):
        """Trusted session caller owns this read-only descriptor until close."""
        with self._guard:
            files, _ = self._scan()
            with self._existing(name, files, os.O_RDONLY) as (fd, st):
                require(stat.S_IMODE(st.st_mode) == 0o640)
                return os.dup(fd)

    def read(self, name, offset, length, expected=None):
        require(type(offset) is int and 0 <= offset <= MAX_INTEGER
                and type(length) is int and 0 <= length <= MAX_CHUNK)
        with self._guard:
            files, _ = self._scan()
            with self._existing(name, files, os.O_RDONLY, expected) as (fd, st):
                data = os.pread(fd, length, offset)
                require(fingerprint(snapshot(fd, self._fd, name)) == fingerprint(st))
                return data

    def create(self, name):
        with self._guard:
            self._limit(name)
            files, _ = self._scan()
            require(name not in files and len(files) < self._limits.max_files)
            self._free(0, 1)
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                         os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                         0o640, dir_fd=self._fd)
            try:
                os.fchmod(fd, 0o640)
                regular(snapshot(fd, self._fd, name), self._device, self._owner)
                os.fsync(fd)
                os.fsync(self._fd)
            finally:
                os.close(fd)

    def write(self, name, offset, data, expected=None):
        require(type(offset) is int and offset >= 0 and type(data) is bytes
                and 0 < len(data) <= MAX_CHUNK)
        with self._guard:
            ceiling = self._limit(name)
            files, total = self._scan()
            with self._existing(name, files, os.O_WRONLY, expected) as (fd, st):
                require(offset <= st.st_size)  # No sparse extension.
                new_size = max(st.st_size, offset + len(data))
                require(new_size <= ceiling
                        and total + new_size - st.st_size <= self._limits.max_bytes)
                self._free(len(data))
                view = memoryview(data)
                while view:
                    n = os.pwrite(fd, view, offset)
                    require(0 < n <= len(view))
                    offset += n
                    view = view[n:]
                require(snapshot(fd, self._fd, name).st_size == new_size)
                # A partially failed write is never reported as success.
                # A subsequent request/session recounts actual on-disk bytes.
                return len(data)

    def shrink(self, name, size, expected=None):
        require(type(size) is int and size >= 0)
        with self._guard:
            files, _ = self._scan()
            with self._existing(name, files, os.O_WRONLY, expected) as (fd, st):
                require(size <= st.st_size)
                os.ftruncate(fd, size)
                os.fsync(fd)

    def sync(self, name, expected=None):
        with self._guard:
            files, _ = self._scan()
            with self._existing(name, files, os.O_RDONLY, expected) as (fd, _):
                os.fsync(fd)

    def rename(self, old, new):
        with self._guard:
            cap = self._limit(new)
            files, _ = self._scan()
            require(valid_name(old) and old in files and new not in files
                    and files[old].st_size <= cap)
            # Never silently replace another file. Same directory, same FS.
            self._free(0)
            rename_exclusive(self._fd, old, self._fd, new)
            os.fsync(self._fd)

    def remove(self, name):
        with self._guard:
            files, _ = self._scan()
            require(valid_name(name) and name in files)
            # Explicit authenticated sender request only, never automatic
            # retention and never any file in the publisher's evidence area.
            os.unlink(name, dir_fd=self._fd)
            os.fsync(self._fd)
