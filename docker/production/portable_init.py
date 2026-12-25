#!/usr/bin/env python3
"""Root-sealed first-run configuration; never repairs or replaces a deployment."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

from provision import Refused, generate_files, sync_directory, validate_origin, validate_timezone, write_exclusive

import portable_tls

ROOT = Path("/run/rconfig-init")
DIRS = {"state": (0o700, 0), "config": (0o750, 33), "db": (0o700, 0),
        "redis": (0o700, 0), "admin": (0o750, 33), "tls": (0o700, 0)}
FILES = {
    "config/.env": ("config/.env", 0o640, 33),
    "db/mariadb_root_password": ("secrets/mariadb_root_password", 0o600, 0),
    "db/mariadb_app_password": ("secrets/mariadb_app_password", 0o600, 0),
    "redis/redis.conf": ("secrets/redis.conf", 0o600, 0),
    "admin/admin_password": ("secrets/admin_password", 0o640, 33),
    "tls/rconfig_https_chain": (None, 0o444, 0),
    "tls/rconfig_https_key": (None, 0o400, 0),
}


def require(ok):
    if not ok:
        raise Refused("portable initialization contract refused; preserve state")


def checked_path(path, mode, gid, directory=False):
    info = path.lstat()
    require((stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            and info.st_uid == 0 and info.st_gid == gid
            and stat.S_IMODE(info.st_mode) == mode
            and (directory or (info.st_nlink == 1 and 0 < info.st_size <= 16384)))
    require(path.resolve(strict=True) == path)


def signature(root):
    result = {}
    for folder, (mode, gid) in DIRS.items():
        checked_path(root / folder, mode, gid, True)
        if folder != "state":
            require({p.name for p in (root / folder).iterdir()}
                    == {Path(p).name for p in FILES if p.startswith(folder + "/")})
    for name, (_, mode, gid) in FILES.items():
        path = root / name
        checked_path(path, mode, gid)
        result[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def generate_tls(root):
    # Lab-only loopback certificate, independently generated for each install.
    with tempfile.TemporaryDirectory() as temp:
        cert, key = Path(temp) / "cert", Path(temp) / "key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-days", "365", "-subj", "/CN=127.0.0.1",
                        "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", str(key), "-out", str(cert)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for name, source in [("tls/rconfig_https_chain", cert), ("tls/rconfig_https_key", key)]:
            _, mode, gid = FILES[name]
            write_exclusive(root / name, source.read_text(encoding="ascii"), mode, (0, gid))


def inventory(path):
    result = {}
    def walk(directory):
        for item in directory.iterdir():
            info = item.lstat()
            require(len(result) < 1024 and (stat.S_ISDIR(info.st_mode) or
                    (stat.S_ISREG(info.st_mode) and info.st_size <= 1048576)))
            result[str(item.relative_to(path))] = (
                stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid,
                None if stat.S_ISDIR(info.st_mode) else hashlib.sha256(item.read_bytes()).hexdigest())
            if stat.S_ISDIR(info.st_mode):
                walk(item)
    require(path.is_dir() and not path.is_symlink())
    walk(path)
    return result


def initialize(root, origin, timezone, fresh_data, sealed_data=lambda: None, trusted=None):
    require(os.geteuid() == 0)
    validate_origin(origin)
    validate_timezone(timezone)
    # Every mountpoint is fixed, canonical, root-owned initially. Empty named
    # volume mode may vary with Docker; seal directories only on first run.
    for folder in DIRS:
        path = root / folder
        info = path.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and path.resolve() == path)
    state = root / "state"
    lock_path = state / "lock"
    # O_EXCL on first creation; existing lock only accepted with exact identity.
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    except FileExistsError:
        checked = lock_path.lstat()
        require(stat.S_ISREG(checked.st_mode) and checked.st_nlink == 1 and
                checked.st_uid == 0 and checked.st_gid == 0 and stat.S_IMODE(checked.st_mode) == 0o600)
        fd = os.open(lock_path, os.O_NOFOLLOW | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current, opened = lock_path.lstat(), os.fstat(fd)
        require((current.st_dev, current.st_ino) == (opened.st_dev, opened.st_ino)
                and opened.st_nlink == 1 and opened.st_size == 0)
        entries = {p.name for p in state.iterdir()}
        if entries == {"lock", "attempt", "sealed.json"}:
            checked_path(state / "attempt", 0o400, 0)
            checked_path(state / "sealed.json", 0o400, 0)
            require((state / "attempt").read_text() == "portable-init-v1\n")
            expected = {"version": 1, "origin": origin, "timezone": timezone, "files": signature(root)}
            if trusted is not None:
                expected["trusted_tls"] = trusted["seal"]
            require(json.loads((state / "sealed.json").read_text()) == expected)
            sealed_data()
            return "existing"
        require(entries == {"lock"})
        require(all(not any((root / folder).iterdir()) for folder in DIRS if folder != "state"))
        fresh_data()
        for folder, (mode, gid) in DIRS.items():
            os.chown(root / folder, 0, gid)
            os.chmod(root / folder, mode)
            sync_directory(root / folder)
        write_exclusive(state / "attempt", "portable-init-v1\n", 0o400, (0, 0))
        sync_directory(state)
        generated = generate_files(origin, timezone)
        for name, (source, mode, gid) in FILES.items():
            if source is not None:
                contents, expected_mode, expected_gid = generated[source]
                require((expected_mode, expected_gid) == (mode, gid))
                write_exclusive(root / name, contents, mode, (0, gid))
        if trusted is None:
            generate_tls(root)
        else:
            for name, content in (("tls/rconfig_https_chain", trusted["chain"]),
                                  ("tls/rconfig_https_key", trusted["key"])):
                _, mode, gid = FILES[name]
                write_exclusive(root / name, content, mode, (0, gid))
        for folder in DIRS:
            sync_directory(root / folder)
        sealed = {"version": 1, "origin": origin, "timezone": timezone, "files": signature(root)}
        if trusted is not None:
            sealed["trusted_tls"] = trusted["seal"]
        write_exclusive(state / "sealed.json", json.dumps(sealed, sort_keys=True) + "\n", 0o400, (0, 0))
        sync_directory(state)
        return "created"
    finally:
        os.close(fd)


def require_installed_data(root):
    # A sealed config is never a license to reseed after losing data volumes.
    # An interrupted initial bootstrap instead needs explicit recovery.
    require(any((root / "db-data").iterdir()) and any((root / "redis-data").iterdir()))
    storage = root / "storage"
    attempt = storage / ".production-bootstrap-attempt"
    require(attempt.is_dir() and not attempt.is_symlink() and attempt.resolve() == attempt)
    markers = [storage / ".production-bootstrap-complete", attempt / "completion-marker.ready"]
    stats = []
    for path in markers:
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 1000 and info.st_gid == 33
                and stat.S_IMODE(info.st_mode) == 0o640 and info.st_size == len("production-bootstrap-v1")
                and path.read_text(encoding="ascii") == "production-bootstrap-v1")
        stats.append((info.st_dev, info.st_ino))
    require(stats[0] == stats[1])


def validate_mounts(trusted=False):
    expected = {str(ROOT / name): "rw" for name in DIRS}
    expected.update({str(ROOT / name): "ro" for name in ("db-data", "redis-data", "storage")})
    if trusted:
        expected[portable_tls.TARGET] = "ro"
    found = {}
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = line.split()
        target, modes = fields[4], fields[5].split(",")
        if target in expected:
            require(target not in found and expected[target] in modes)
            found[target] = True
        elif target.startswith(str(ROOT) + "/"):
            raise Refused("unexpected nested portable mount")
    require(set(found) == set(expected))
    identities = {(Path(path).stat().st_dev, Path(path).stat().st_ino) for path in expected}
    require(len(identities) == len(expected))


def main():
    try:
        approval = os.environ.get("RCONFIG_PORTABLE_LAB_APPROVAL")
        require(approval in ("loopback-only-v1", portable_tls.APPROVAL))
        port = os.environ.get("RCONFIG_HTTPS_PORT", "18443")
        trusted = None
        validate_mounts(approval == portable_tls.APPROVAL)
        if approval == portable_tls.APPROVAL:
            origin = os.environ["RCONFIG_PORTABLE_TLS_ORIGIN"]
            trusted = portable_tls.bundle(Path(portable_tls.TARGET), origin, os.environ["RCONFIG_HTTPS_BIND_IP"], port)
        else:
            require(not any(k in os.environ for k in portable_tls.VARS))
            origin = validate_origin("https://127.0.0.1:" + port)
            require(int(port) >= 1024)
        def fresh_data():
            require(not any((ROOT / "db-data").iterdir()) and not any((ROOT / "redis-data").iterdir()))
            actual = inventory(ROOT / "storage")
            require(not actual or actual == inventory(Path("/usr/local/share/rconfig/storage-skeleton")))
        result = initialize(ROOT, origin, os.environ.get("RCONFIG_TIMEZONE", "UTC"), fresh_data,
                            lambda: require_installed_data(ROOT), trusted=trusted)
        print("PORTABLE_INIT=" + result.upper())
    except (Refused, OSError, ValueError, KeyError, subprocess.SubprocessError):
        print("PORTABLE_INIT=REFUSED; preserve configuration and review recovery", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
