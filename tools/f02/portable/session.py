# SPDX-License-Identifier: GPL-3.0-or-later
"""Confined sender-session contract for a mature SFTP protocol adapter.

No socket, authentication implementation, shell or raw sender-visible file
descriptor. The eventual transport must authenticate first, run as the
dedicated sender UID/GID, and supply its verified protected jail descriptor.
"""
import contextlib
from dataclasses import dataclass
import os
import re
import secrets
import stat
import threading

from portable.inbox import (MAX_CHUNK, MAX_FILES, MAX_INTEGER,
                            locked_inbox, regular, valid_name)
from publisher.publish import (MAX_RECORD, OPEN_DIR, OPEN_FILE,
                               fingerprint, require, snapshot)

MAX_HANDLES = 16
_GRANT = re.compile(r"[1-9][0-9]{0,18}\.json", re.ASCII)


def grant_name(name):
    return bool(_GRANT.fullmatch(name)) and int(name[:-5]) <= MAX_INTEGER


def virtual_path(path):
    """Fixed virtual cwd /incoming; never delegate path parsing to the OS."""
    require(type(path) is str and len(path) <= 512)
    if path == ".":
        return "/incoming", ""
    if path == "/":
        return "/", ""
    if not path.startswith("/"):
        path = "/incoming/" + path
    if path in ("/incoming", "/grants"):
        return path, ""
    parts = path.split("/")
    require(len(parts) == 3 and parts[0] == "")
    area, name = "/" + parts[1], parts[2]
    require((area == "/incoming" and valid_name(name))
            or (area == "/grants" and grant_name(name)))
    return area, name


@dataclass(frozen=True)
class Entry:
    name: str
    mode: int
    size: int
    mtime: int


@dataclass
class _Handle:
    area: str
    name: str
    fd: int
    readable: bool
    writable: bool
    failed: bool = False


@contextlib.contextmanager
def sender_session(jail_fd, limits):
    """Production boundary: non-root sender and root-owned jail descriptor.

    The transport, not remote input, must select the descriptor and limits
    from the protected device binding and verify every jail ancestor.
    Entire session holds the publisher's exclusive device lock.
    """
    st = os.fstat(jail_fd)
    require(os.geteuid() > 0 and st.st_uid == 0
            and os.getegid() > 0 and not st.st_mode & 0o022)
    with _session(jail_fd, limits) as session:
        yield session


@contextlib.contextmanager
def _session(jail_fd, limits):
    """Internal session factory; also used with an unprivileged test jail."""
    jail = os.fstat(jail_fd)
    with contextlib.ExitStack() as stack:
        inbox = stack.enter_context(locked_inbox(jail_fd, limits))
        grants = os.open("grants", OPEN_DIR, dir_fd=jail_fd)
        stack.callback(os.close, grants)
        st = os.fstat(grants)
        require(st.st_uid == jail.st_uid and st.st_dev == jail.st_dev
                and st.st_gid == os.getegid()
                and stat.S_IMODE(st.st_mode) == 0o750)
        session = Session(inbox, grants, jail.st_uid, jail.st_dev)
        try:
            yield session
        finally:
            session._finish()


class Session:
    def __init__(self, inbox, grants, owner, device):
        self._inbox = inbox
        self._grants = grants
        self._owner = owner
        self._device = device
        self._guard = threading.RLock()
        self._handles = {}
        self._closed = False

    def _active(self):
        require(not self._closed)

    def _grant_stat(self, name, st):
        require(grant_name(name))
        regular(st, self._device, self._owner)
        require(st.st_gid == os.getegid()
                and stat.S_IMODE(st.st_mode) == 0o440
                and 0 < st.st_size <= MAX_RECORD)
        return st

    def _incoming_stat(self, st):
        require(stat.S_IMODE(st.st_mode) == 0o640
                and st.st_gid == os.getegid())
        return st

    def _entry(self, name, st):
        return Entry(name, st.st_mode, st.st_size, int(st.st_mtime))

    def _dir(self, area):
        return Entry(area.rsplit("/", 1)[-1] or "/",
                     stat.S_IFDIR | (0o750 if area == "/incoming" else 0o550),
                     0, 0)

    def realpath(self, path):
        with self._guard:
            self._active()
            area, name = virtual_path(path)
            return area + "/" + name if name else area

    def _stat(self, area, name):
        if not name:
            return self._dir(area)
        if area == "/incoming":
            files = self._inbox.entries()
            require(name in files)
            st = self._incoming_stat(files[name])
        else:
            st = self._grant_stat(name, os.stat(name, dir_fd=self._grants,
                                               follow_symlinks=False))
        return self._entry(name, st)

    def stat(self, path):
        with self._guard:
            self._active()
            return self._stat(*virtual_path(path))

    def list(self, path):
        with self._guard:
            self._active()
            area, name = virtual_path(path)
            require(not name)
            if area == "/":
                return [self._dir("/incoming"), self._dir("/grants")]
            if area == "/incoming":
                return [self._entry(n, self._incoming_stat(st))
                        for n, st in sorted(self._inbox.entries().items())]
            result = []
            fd = os.open(".", OPEN_DIR, dir_fd=self._grants)
            try:
                with os.scandir(fd) as entries:
                    for entry in entries:
                        require(len(result) < MAX_FILES)
                        result.append(self._entry(entry.name, self._grant_stat(
                            entry.name, entry.stat(follow_symlinks=False))))
            finally:
                os.close(fd)
            return sorted(result, key=lambda entry: entry.name)

    def _not_open(self, area, name):
        require(all((h.area, h.name) != (area, name)
                    for h in self._handles.values()))

    def open(self, path, flags):
        with self._guard:
            self._active()
            area, name = virtual_path(path)
            require(name and len(self._handles) < MAX_HANDLES)
            require(type(flags) is int and flags >= 0)
            allowed = os.O_ACCMODE | os.O_CREAT | os.O_EXCL | os.O_TRUNC
            access = flags & os.O_ACCMODE
            require(not flags & ~allowed and access in
                    (os.O_RDONLY, os.O_WRONLY, os.O_RDWR))
            readable = access != os.O_WRONLY
            writable = access != os.O_RDONLY
            require(writable or flags == os.O_RDONLY)
            require(not flags & os.O_EXCL or flags & os.O_CREAT)
            self._not_open(area, name)
            if area == "/grants":
                require(flags == os.O_RDONLY)
                fd = os.open(name, OPEN_FILE, dir_fd=self._grants)
                try:
                    self._grant_stat(name, snapshot(fd, self._grants, name))
                except BaseException:
                    os.close(fd)
                    raise
            else:
                files = self._inbox.entries()
                if name in files:
                    self._incoming_stat(files[name])
                    require(not flags & os.O_EXCL)
                else:
                    require(flags & os.O_CREAT)
                    self._inbox.create(name)
                fd = self._inbox.pin(name)
                try:
                    self._incoming_stat(os.fstat(fd))
                    if flags & os.O_TRUNC:
                        self._inbox.shrink(name, 0, self._identity(fd))
                except BaseException:
                    os.close(fd)
                    raise
            try:
                token = secrets.token_hex(16)
                require(token not in self._handles)
                self._handles[token] = _Handle(area, name, fd, readable, writable)
                return token
            except BaseException:
                os.close(fd)
                raise

    @staticmethod
    def _identity(fd):
        st = os.fstat(fd)
        return st.st_dev, st.st_ino

    def _handle(self, token):
        self._active()
        require(type(token) is str and token in self._handles)
        return self._handles[token]

    def _pinned(self, handle):
        st = os.fstat(handle.fd)
        if handle.area == "/grants":
            current = self._grant_stat(handle.name, snapshot(
                handle.fd, self._grants, handle.name))
        else:
            files = self._inbox.entries()
            require(handle.name in files)
            current = self._incoming_stat(files[handle.name])
        require(fingerprint(st) == fingerprint(current))
        return current

    def fstat(self, token):
        with self._guard:
            h = self._handle(token)
            return self._entry(h.name, self._pinned(h))

    def read(self, token, offset, length):
        require(type(offset) is int and 0 <= offset <= MAX_INTEGER
                and type(length) is int and 0 <= length <= MAX_CHUNK)
        with self._guard:
            h = self._handle(token)
            require(h.readable and not h.failed)
            before = self._pinned(h)
            if h.area == "/incoming":
                return self._inbox.read(h.name, offset, length,
                                        self._identity(h.fd))
            data = os.pread(h.fd, length, offset)
            require(fingerprint(self._pinned(h)) == fingerprint(before))
            return data

    def write(self, token, offset, data):
        with self._guard:
            h = self._handle(token)
            require(h.writable and h.area == "/incoming" and not h.failed)
            try:
                self._pinned(h)
                return self._inbox.write(h.name, offset, data,
                                         self._identity(h.fd))
            except Exception:
                # A failed write must never produce an apparently clean close.
                h.failed = True
                raise

    def close(self, token):
        with self._guard:
            h = self._handle(token)
            del self._handles[token]
            try:
                self._pinned(h)
                require(not h.failed)
                if h.writable:
                    self._inbox.sync(h.name, self._identity(h.fd))
            finally:
                os.close(h.fd)

    def chmod(self, path, mode):
        """Idempotent SFTP chmod 0640 only; no permission broadening."""
        with self._guard:
            self._active()
            area, name = virtual_path(path)
            require(area == "/incoming" and name
                    and type(mode) is int and mode == 0o640)
            self._stat(area, name)

    def rename(self, old, new):
        with self._guard:
            self._active()
            area, old_name = virtual_path(old)
            dest, new_name = virtual_path(new)
            require(area == dest == "/incoming" and old_name and new_name)
            self._not_open(area, old_name)
            self._not_open(dest, new_name)
            self._stat(area, old_name)
            self._inbox.rename(old_name, new_name)

    def remove(self, path):
        with self._guard:
            self._active()
            area, name = virtual_path(path)
            require(area == "/incoming" and name)
            self._not_open(area, name)
            self._stat(area, name)
            self._inbox.remove(name)

    def _finish(self):
        with self._guard:
            self._closed = True
            # Interrupted session has no successful CLOSE. Free all pins
            # before releasing the shared publication lock. Existing receipt
            # admission still independently requires a valid manifest/grant.
            for h in self._handles.values():
                os.close(h.fd)
            self._handles.clear()
