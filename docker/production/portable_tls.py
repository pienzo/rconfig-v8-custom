# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline verification of operator-approved TLS material for a fresh install."""
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from urllib.parse import urlsplit

from provision import Refused, validate_origin

APPROVAL = "trusted-tls-v1"
TARGET = "/run/rconfig-init/tls-input"
VARS = ("RCONFIG_PORTABLE_TLS_SOURCE", "RCONFIG_PORTABLE_TLS_ORIGIN", "RCONFIG_HTTPS_BIND_IP")
PEM_CERT = rb"-----BEGIN CERTIFICATE-----\r?\n[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE-----"


def require(ok):
    if not ok:
        raise Refused("trusted TLS input refused")


def endpoint(origin, bind, port):
    validate_origin(origin)
    address = ipaddress.IPv4Address(bind)
    require(0 < address.packed[0] < 224 and str(address) == bind)
    require(str(urlsplit(origin).port or 443) == port)
    return origin


def certificates(data):
    parts = re.findall(PEM_CERT, data)
    require(bool(parts) and len(parts) <= 64 and not re.sub(PEM_CERT, b"", data).strip())
    return [p + b"\n" for p in parts]


def openssl(*args):
    return subprocess.run(["/usr/bin/openssl", *args], check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=15).stdout


def verify(chain, key, ca, origin):
    """Check exact supplied bytes without ambient trust roots or network I/O."""
    validate_origin(origin)
    require(0 < len(chain) <= 16384 and 0 < len(key) <= 16384 and 0 < len(ca) <= 524288)
    require(re.fullmatch(rb"-----BEGIN (PRIVATE KEY|RSA PRIVATE KEY|EC PRIVATE KEY)-----\r?\n"
                         rb"[A-Za-z0-9+/=\r\n]+-----END \1-----\s*", key) is not None)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        leaf, *intermediates = certificates(chain)
        anchors = certificates(ca)
        leaf_path, key_path, ca_path = (root / n for n in ("leaf", "key", "ca"))
        leaf_path.write_bytes(leaf)
        key_path.write_bytes(key)
        ca_path.write_bytes(b"".join(anchors))
        leaf_der = openssl("x509", "-in", str(leaf_path), "-outform", "DER")
        require(b"CA:TRUE" not in openssl("x509", "-in", str(leaf_path), "-noout", "-ext", "basicConstraints"))
        for index, anchor in enumerate(anchors):
            path = root / f"ca-{index}"
            path.write_bytes(anchor)
            require(b"CA:TRUE" in openssl("x509", "-in", str(path), "-noout", "-ext", "basicConstraints"))
            require(openssl("x509", "-in", str(path), "-outform", "DER") != leaf_der)
        host = urlsplit(origin).hostname
        try:
            ipaddress.IPv4Address(host)
        except ipaddress.AddressValueError:
            option, san_type = "-verify_hostname", b"DNS:"
        else:
            option, san_type = "-verify_ip", b"IP Address:"
        require(san_type in openssl("x509", "-in", str(leaf_path), "-noout", "-ext", "subjectAltName"))
        openssl("pkey", "-in", str(key_path), "-passin", "pass:", "-check", "-noout")
        require(openssl("pkey", "-in", str(key_path), "-passin", "pass:", "-pubout") ==
                openssl("x509", "-in", str(leaf_path), "-noout", "-pubkey"))
        args = ["verify", "-purpose", "sslserver", option, host, "-CAfile", str(ca_path),
                "-no-CApath", "-no-CAstore"]
        if intermediates:
            path = root / "intermediates"
            path.write_bytes(b"".join(intermediates))
            args += ["-untrusted", str(path)]
        openssl(*args, str(leaf_path))


def read_private(directory, name, mode, limit):
    path = directory / name
    # Open only regular nonlinked input, including a bounded read of the actual
    # opened inode. Nonblock prevents a malicious FIFO from hanging preflight.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == info.st_gid == 0
                and stat.S_IMODE(info.st_mode) == mode and info.st_nlink == 1
                and 0 < info.st_size <= limit)
        contents = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        current = path.lstat()
        require((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) ==
                (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                and (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino)
                and len(contents) == info.st_size)
    return contents


def bundle(directory, origin, bind, port):
    endpoint(origin, bind, port)
    info = directory.lstat()
    require(directory.resolve(strict=True) == directory and stat.S_ISDIR(info.st_mode)
            and info.st_uid == info.st_gid == 0 and stat.S_IMODE(info.st_mode) == 0o700)
    require({p.name for p in directory.iterdir()} == {"fullchain.pem", "privkey.pem", "ca.pem"})
    chain = read_private(directory, "fullchain.pem", 0o444, 16384)
    key = read_private(directory, "privkey.pem", 0o400, 16384)
    ca = read_private(directory, "ca.pem", 0o444, 524288)
    verify(chain, key, ca, origin)
    # Copy only the authenticated serving material, never install a CA globally.
    meta = {"bind": bind, "chain": hashlib.sha256(chain).hexdigest(),
            "key": hashlib.sha256(key).hexdigest(), "ca": hashlib.sha256(ca).hexdigest()}
    return {"chain": chain.decode("ascii"), "key": key.decode("ascii"), "seal": meta}
