# SPDX-License-Identifier: GPL-3.0-or-later
"""Bounded synchronous SFTP v3 subsystem for an authenticated OpenSSH session.

Twisted owns SFTP packet decoding, dispatch and encoding. The small blocking
framing boundary reads exactly one bounded request and buffers at most one
bounded response. No networking, generic shell, native sftp-server or raw
filesystem operation is exposed to the remote client.
"""
import errno
import functools
import os
import signal
import stat
import struct
import sys

from twisted.conch.interfaces import ISFTPFile, ISFTPServer
from twisted.conch.ssh import filetransfer as sftp
from twisted.logger import globalLogBeginner
from zope.interface import implementer

from portable.inbox import MAX_CHUNK
from portable.session import MAX_HANDLES
from publisher.publish import Refused, require

MAX_FRAME = MAX_CHUNK + 8192
MAX_DIRS = 2
SESSION_SECONDS = 3600


def guarded(method):
    """Do not propagate paths, local exceptions, contents or tokens to clients."""
    @functools.wraps(method)
    def call(*args, **kwargs):
        try:
            return method(*args, **kwargs)
        except (Refused, UnicodeError):
            raise sftp.SFTPError(sftp.FX_PERMISSION_DENIED, "request refused") from None
        except FileNotFoundError:
            raise sftp.SFTPError(sftp.FX_NO_SUCH_FILE, "not found") from None
        except OSError as exc:
            code = sftp.FX_PERMISSION_DENIED if exc.errno in (errno.EACCES, errno.EPERM) else sftp.FX_FAILURE
            raise sftp.SFTPError(code, "request failed") from None
    return call


def path(raw):
    require(type(raw) is bytes and len(raw) <= 512)
    name = raw.decode("utf-8", errors="strict")
    # Only harmless terminal directory aliases needed by common clients.
    if name in ("/incoming/", "/incoming/.", "/grants/", "/grants/."):
        return name.rstrip("/.")
    return name


def attributes(entry):
    # SFTP v3 timestamps are unsigned 32-bit. No host UID/GID exposure.
    mtime = max(0, min(entry.mtime, (1 << 32) - 1))
    return {"size": entry.size, "permissions": entry.mode,
            "atime": mtime, "mtime": mtime}


def open_flags(flags, attrs):
    mask = (sftp.FXF_READ | sftp.FXF_WRITE | sftp.FXF_CREAT |
            sftp.FXF_TRUNC | sftp.FXF_EXCL)
    require(type(flags) is int and flags >= 0 and not flags & ~mask)
    readable, writable = bool(flags & sftp.FXF_READ), bool(flags & sftp.FXF_WRITE)
    require(readable or writable)
    result = os.O_RDWR if readable and writable else (os.O_WRONLY if writable else os.O_RDONLY)
    for remote, local in ((sftp.FXF_CREAT, os.O_CREAT),
                          (sftp.FXF_TRUNC, os.O_TRUNC),
                          (sftp.FXF_EXCL, os.O_EXCL)):
        if flags & remote:
            result |= local
    # OpenSSH commonly supplies the source permission at create. The backend
    # always creates 0640, never adopts that permission or any other metadata.
    require(type(attrs) is dict and set(attrs) <= {"permissions"})
    if attrs:
        require(writable and flags & sftp.FXF_CREAT
                and type(attrs["permissions"]) is int
                and not attrs["permissions"] & 0o7000)
    return result


@implementer(ISFTPFile)
class File:
    def __init__(self, adapter, token):
        self.adapter = adapter
        self.token = token

    @guarded
    def readChunk(self, offset, length):
        data = self.adapter.session.read(self.token, offset, length)
        if not data:
            raise EOFError()
        return data

    @guarded
    def writeChunk(self, offset, data):
        self.adapter.session.write(self.token, offset, data)

    @guarded
    def getAttrs(self):
        return attributes(self.adapter.session.fstat(self.token))

    def setAttrs(self, attrs):
        raise sftp.SFTPError(sftp.FX_OP_UNSUPPORTED, "handle attributes unsupported")

    @guarded
    def close(self):
        # A failed close remains counted in the adapter until disconnect:
        # Twisted retains its handle until CLOSE succeeds. No false retry OK.
        self.adapter.session.close(self.token)
        self.adapter.files.remove(self)


class Directory:
    def __init__(self, adapter, entries):
        self.adapter = adapter
        self.entries = iter(entries)

    def __iter__(self):
        return self

    def __next__(self):
        entry = next(self.entries)
        name = entry.name.encode("utf-8")
        longname = (f"{stat.filemode(entry.mode)} 1 - - {entry.size} ").encode() + name
        return name, longname, attributes(entry)

    def close(self):
        self.adapter.dirs.remove(self)
        self.entries = iter(())


@implementer(ISFTPServer)
class Adapter:
    def __init__(self, session):
        self.session = session
        self.files = set()
        self.dirs = set()

    @guarded
    def gotVersion(self, version, extensions):
        require(version >= 3)
        return {}  # No optional extension or alternate mutation advertised.

    @guarded
    def realPath(self, name):
        return self.session.realpath(path(name)).encode("utf-8")

    @guarded
    def getAttrs(self, name, followLinks):
        return attributes(self.session.stat(path(name)))

    @guarded
    def openFile(self, name, flags, attrs):
        require(len(self.files) < MAX_HANDLES)
        token = self.session.open(path(name), open_flags(flags, attrs))
        result = File(self, token)
        self.files.add(result)
        return result

    @guarded
    def openDirectory(self, name):
        require(len(self.dirs) < MAX_DIRS)
        result = Directory(self, self.session.list(path(name)))
        self.dirs.add(result)
        return result

    @guarded
    def setAttrs(self, name, attrs):
        require(type(attrs) is dict and set(attrs) == {"permissions"})
        self.session.chmod(path(name), attrs["permissions"])

    @guarded
    def removeFile(self, name):
        self.session.remove(path(name))

    @guarded
    def renameFile(self, old, new):
        self.session.rename(path(old), path(new))

    def unsupported(self, *args):
        raise sftp.SFTPError(sftp.FX_OP_UNSUPPORTED, "operation unsupported")

    makeDirectory = removeDirectory = readLink = makeLink = extendedRequest = unsupported


def take(stream, length, *, eof=False):
    data = bytearray()
    while len(data) < length:
        chunk = stream.read(length - len(data))
        if not chunk:
            if eof and not data:
                return None
            raise Refused()
        data.extend(chunk)
    return bytes(data)


class OneReply:
    """Twisted transport facade: a single synchronous response, no async queue."""
    def __init__(self):
        self.response = None
        self.failed = False

    def write(self, data):
        if self.response is not None or not isinstance(data, bytes) or len(data) > MAX_FRAME + 4:
            self.failed = True
            raise Refused()
        self.response = data

    def reset(self):
        self.response = None
        self.failed = False


def serve(session, reader, writer):
    """Blocking stdio, one request at a time; the caller owns session cleanup."""
    protocol = sftp.FileTransferServer(avatar=Adapter(session))
    transport = OneReply()
    protocol.makeConnection(transport)
    first = True
    while True:
        header = take(reader, 4, eof=True)
        if header is None:
            return
        length, = struct.unpack("!I", header)
        require(5 <= length <= MAX_FRAME)
        packet = take(reader, length)
        require((packet[0] == sftp.FXP_INIT) == first)
        transport.reset()
        # Twisted performs the protocol dispatch; all adapter methods above
        # are synchronous. If malformed input causes no reply, terminate.
        protocol.dataReceived(header + packet)
        require(not transport.failed and transport.response is not None)
        first = False
        writer.write(transport.response)
        writer.flush()


def main():
    from portable.sender_binding import bound_session

    # A forced shell command or subsystem request can never choose a program,
    # identity, policy, path or limits. Only this fixed SFTP endpoint is served.
    if os.environ.get("SSH_ORIGINAL_COMMAND") != "/opt/f02/subsystem":
        return 1
    # Twisted diagnostics may contain protocol input. Never emit them into
    # the SSH channel/journal. Return only constant status messages.
    globalLogBeginner.beginLoggingTo([lambda event: None], redirectStandardIO=False)
    os.umask(0o077)
    signal.alarm(SESSION_SECONDS)
    try:
        with bound_session() as session:
            serve(session, sys.stdin.buffer, sys.stdout.buffer)
        return 0
    except Exception:
        print("F02 portable SFTP session refused", file=sys.stderr)
        return 1
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    sys.exit(main())
