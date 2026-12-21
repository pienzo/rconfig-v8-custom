#!/usr/bin/env python3
"""Fresh production-candidate configuration only; never starts Docker or migrates."""

import argparse
import base64
import ipaddress
import os
from pathlib import Path
import re
import secrets
import stat
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

BASE = Path("/etc/rconfig-v8-custom")
DISABLED_FLAGS = (
    "RCONFIG_F02_RUNTIME_ENABLED", "RCONFIG_F02_QUEUE_ENABLED",
    "RCONFIG_F02_RECEIPT_ACCEPTANCE_ENABLED", "RCONFIG_F02_FINALIZATION_APPROVED",
    "RCONFIG_F02_TRUSTED_DELIVERY_REQUIRED", "RCONFIG_F02_CATCHUP_ENABLED",
    "RCONFIG_CUSTOM_BACKUP_NOTIFICATIONS_ENABLED",
    "RCONFIG_NATIVE_BACKUP_NOTIFICATIONS_ENABLED",
    "RCONFIG_LOCAL_PRESENCE_NOTIFICATIONS_ENABLED", "RCONFIG_TELEGRAM_ENABLED",
    "RCONFIG_BACKUP_EMAIL_ENABLED", "RCONFIG_WHATSAPP_ENABLED",
    "RCONFIG_WHATSAPP_POLICY_APPROVED", "RCONFIG_WHATSAPP_PRESENCE_POLICY_APPROVED",
)


class Refused(Exception):
    pass


def validate_origin(value):
    # First profile: HTTPS origin with an ASCII DNS name (or IPv4 literal),
    # optional port, no path, userinfo, query, fragment or dotenv metacharacters.
    match = re.fullmatch(r"https://([a-z0-9.-]{1,253})(?::([1-9][0-9]{0,4}))?", value)
    if not match:
        raise Refused("expected an HTTPS origin without a path")
    host, port = match.groups()
    if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
           for label in host.split(".")):
        raise Refused("invalid DNS hostname")
    if re.fullmatch(r"[0-9.]+", host):
        try:
            ipaddress.IPv4Address(host)
        except ipaddress.AddressValueError:
            raise Refused("invalid IPv4 literal") from None
    if port is not None and int(port) > 65535:
        raise Refused("invalid HTTPS port")
    return value


def validate_timezone(value):
    if not re.fullmatch(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*", value):
        raise Refused("invalid IANA timezone")
    try:
        ZoneInfo(value)
    except (ValueError, ZoneInfoNotFoundError):
        raise Refused("unknown IANA timezone") from None
    return value


def dotenv_text(origin, timezone, app_key, db_password, redis_password):
    settings = [
        ('APP_NAME', '"rConfig V8 Custom"'), ("APP_ENV", "production"),
        ("APP_KEY", f"base64:{app_key}"), ("APP_DEBUG", "false"),
        ("APP_URL", origin), ("APP_FORCE_HTTPS", "true"), ("TIMEZONE", timezone),
        ("APP_DIR_PATH", "/var/www/html/rconfig"),
        ("LOG_CHANNEL", "daily"), ("LOG_LEVEL", "warning"), ("MAIL_MAILER", "log"),
        ("DB_CONNECTION", "mysql"), ("DB_HOST", "db"), ("DB_PORT", "3306"),
        ("DB_DATABASE", "rconfig"), ("DB_USERNAME", "rconfig_app"),
        ("DB_PASSWORD", db_password), ("BROADCAST_DRIVER", "log"),
        ("CACHE_DRIVER", "redis"), ("CACHE_PREFIX", "rconfig_custom"),
        ("QUEUE_CONNECTION", "redis"), ("SESSION_DRIVER", "redis"),
        ("SESSION_LIFETIME", "120"), ("SESSION_SECURE_COOKIE", "true"),
        ("REDIS_HOST", "redis"), ("REDIS_PORT", "6379"),
        ("REDIS_PASSWORD", redis_password), ("REDIS_DB", "0"), ("REDIS_CACHE_DB", "1"),
        ("HORIZON_PREFIX", "rconfig_custom_horizon:"),
        ("HORIZON_MIN_PROCESS", "1"), ("HORIZON_MAX_PROCESS", "1"),
        ("HORIZON_DEFAULT_MAX_PROCESS", "1"),
        ("HEALTHCHECK_PING_ENABLED", "false"), ("HEALTHCHECK_OFFLINE_MODE", "true"),
        ("HEALTHCHECK_AIR_GAPPED", "true"), ("SECURITY_CHECK_SCHEDULE", "false"),
        ("RCONFIG_CONFIG_FILE_MODE", "0440"), ("RCONFIG_CONFIG_DIR_MODE", "0750"),
        ("RCONFIG_EXTERNAL_BACKUP_INTAKE_ROOT", ""),
        ("RCONFIG_F02_PUBLISHER_PUBLIC_KEY", ""), ("RCONFIG_F02_RECEIPT_HMAC_KEY", ""),
        ("RCONFIG_F02_CATCHUP_EPOCH", ""),
    ] + [(key, "false") for key in DISABLED_FLAGS]
    return "".join(f"{key}={value}\n" for key, value in settings)


def generate_files(origin, timezone):
    origin = validate_origin(origin)
    timezone = validate_timezone(timezone)
    app_key = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    root_password = secrets.token_hex(32)
    db_password = secrets.token_hex(32)
    redis_password = secrets.token_hex(32)
    admin_password = secrets.token_hex(32)
    dotenv = dotenv_text(origin, timezone, app_key, db_password, redis_password)
    redis_conf = (
        "bind 0.0.0.0\nprotected-mode yes\nport 6379\ndir /data\n"
        "appendonly yes\nappendfsync always\nmaxmemory-policy noeviction\n"
        f"requirepass {redis_password}\n"
    )
    # Each tuple is (contents, final mode, container-readable GID).
    # All containing directories remain root:root 0700 on the host.
    return {
        "config/.env": (dotenv, 0o640, 33),
        "secrets/mariadb_root_password": (root_password + "\n", 0o600, 0),
        "secrets/mariadb_app_password": (db_password + "\n", 0o600, 0),
        "secrets/redis.conf": (redis_conf, 0o600, 0),
        "secrets/admin_password": (admin_password + "\n", 0o640, 33),
    }


def ensure_absent(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise Refused("configuration destination already exists; preserve and review")


def write_exclusive(path, contents, mode, owner=None):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="ascii", newline="\n") as stream:
        stream.write(contents)
        stream.flush()
        if owner is not None:
            os.fchown(stream.fileno(), *owner)
        os.fchmod(stream.fileno(), mode)
        os.fsync(stream.fileno())


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def preflight():
    if os.geteuid() != 0:
        raise Refused("run as root")
    parent = BASE.parent
    info = parent.lstat()
    if parent.resolve(strict=True) != parent or not stat.S_ISDIR(info.st_mode):
        raise Refused("noncanonical configuration parent")
    if info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
        raise Refused("unprotected configuration parent")
    ensure_absent(BASE)


def create(origin, timezone):
    files = generate_files(origin, timezone)
    preflight()
    os.umask(0o077)
    # mkdir is atomic and refuses an existing path, including a symlink.
    # An interrupted build leaves the private directory for manual recovery.
    for directory in (BASE, BASE / "config", BASE / "secrets"):
        directory.mkdir(mode=0o700)
        os.chown(directory, 0, 0)
        directory.chmod(0o700)
    for name, (contents, mode, gid) in files.items():
        write_exclusive(BASE / name, contents, mode, (0, gid))
    for directory in (BASE / "config", BASE / "secrets"):
        sync_directory(directory)
    write_exclusive(BASE / "provisioned-v1", "production-config-v1\n", 0o400, (0, 0))
    sync_directory(BASE)
    sync_directory(BASE.parent)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true")
    action.add_argument("--create", action="store_true")
    parser.add_argument("--app-url", required=True, metavar="HTTPS_ORIGIN")
    parser.add_argument("--timezone", default="UTC")
    args = parser.parse_args()
    try:
        validate_origin(args.app_url)
        validate_timezone(args.timezone)
        preflight()
        if args.create:
            create(args.app_url, args.timezone)
            print("PRODUCTION_CONFIG_CREATED (NO SERVICES STARTED)")
        else:
            print("PRODUCTION_CONFIG_PREFLIGHT (NO FILES WRITTEN)")
    except Refused as exc:
        parser.exit(1, f"production configuration refused: {exc}\n")
    except (OSError, ValueError):
        parser.exit(1, "production configuration failed; preserve any partial private state\n")


if __name__ == "__main__":
    main()
