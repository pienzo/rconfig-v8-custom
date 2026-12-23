#!/usr/bin/env python3
"""Explicit fresh Managed production config and reader pin; no service start."""
import argparse
import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys

import provision

BASE = provision.BASE
DATA = Path("/var/lib/rconfig-f02")
TOOLS = Path("/usr/local/lib/rconfig-f02")
INTAKE = "/run/rconfig-f02/published"
APPROVAL = "managed_runtime_approval"
FLAGS = (
    "RCONFIG_F02_RUNTIME_ENABLED", "RCONFIG_F02_QUEUE_ENABLED",
    "RCONFIG_F02_RECEIPT_ACCEPTANCE_ENABLED", "RCONFIG_F02_FINALIZATION_APPROVED",
    "RCONFIG_F02_TRUSTED_DELIVERY_REQUIRED",
)
MARKER = "managed-production-v1\n"
ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/nonexistent"}


class ManagedRefusal(Exception):
    """Fixed diagnostic stage only; exception details can contain private data."""


@contextlib.contextmanager
def stage(label):
    try:
        yield
    except ManagedRefusal:
        raise
    except Exception:
        raise ManagedRefusal(label) from None


def require(ok):
    if not ok:
        raise provision.Refused("managed profile contract mismatch")


def protected(path, directory=False):
    require(path.is_absolute() and path.resolve(strict=True) == path)
    info = path.stat()
    require(info.st_uid == 0 and not info.st_mode & 0o022
            and (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)))
    for parent in path.parents:
        info = parent.stat()
        require(info.st_uid == 0 and stat.S_ISDIR(info.st_mode) and not info.st_mode & 0o022)


def key(value):
    require(re.fullmatch(r"base64:[A-Za-z0-9+/]{43}=", value) is not None)
    raw = base64.b64decode(value[7:], validate=True)
    require(len(raw) == 32 and base64.b64encode(raw).decode("ascii") == value[7:])
    return value


def dormant_settings(text):
    values = dict(line.split("=", 1) for line in text.splitlines())
    origin = provision.validate_origin(values["APP_URL"])
    timezone = provision.validate_timezone(values["TIMEZONE"])
    app_key = key(values["APP_KEY"])[7:]
    db = values["DB_PASSWORD"]
    redis = values["REDIS_PASSWORD"]
    require(re.fullmatch(r"[a-f0-9]{64}", db) and re.fullmatch(r"[a-f0-9]{64}", redis))
    require(text == provision.dotenv_text(origin, timezone, app_key, db, redis))
    return values


def managed_text(dormant, public, hmac):
    dormant_settings(dormant)
    key(public)
    key(hmac)
    replacements = {
        "RCONFIG_EXTERNAL_BACKUP_INTAKE_ROOT": INTAKE,
        "RCONFIG_F02_PUBLISHER_PUBLIC_KEY": public,
        "RCONFIG_F02_RECEIPT_HMAC_KEY": hmac,
        **{flag: "true" for flag in FLAGS},
    }
    return "".join(f"{line.split('=', 1)[0]}={replacements[line.split('=', 1)[0]]}\n"
                   if line.split("=", 1)[0] in replacements else line + "\n"
                   for line in dormant.splitlines())


def approval_text(text):
    return MARKER + hashlib.sha256(text.encode("ascii")).hexdigest() + "\n"


def read_config(path, limit, mode, gid, publish):
    protected(path)
    require(path.stat().st_gid == gid)
    with contextlib.ExitStack() as stack:
        parent = publish.root_fd(stack, str(path.parent))
        return publish.bounded_read(parent, path.name, limit, 0, mode).decode("ascii")


def prepare_inputs(publish, issuer):
    with stage("production configuration permissions"):
        for path in (BASE, BASE / "config", BASE / "secrets"):
            protected(path, directory=True)
            require(stat.S_IMODE(path.stat().st_mode) == 0o700 and path.stat().st_gid == 0)
    with stage("dormant configuration"):
        require(read_config(BASE / "provisioned-v1", 128, 0o400, 0, publish) == "production-config-v1\n")
        dormant = read_config(BASE / "config/.env", 8192, 0o640, 33, publish)
        dormant_settings(dormant)
    with stage("offline commissioning markers"):
        require(read_config(DATA / "commissioned-v1", 128, 0o400, 0, publish) == "offline-managed-host-v1\n")
        require(read_config(DATA / "provisioned-v1", 128, 0o400, 0, publish) == "offline-layout-validated\n")
    with contextlib.ExitStack() as stack:
        with stage("device bindings"):
            root = publish.root_fd(stack, str(DATA))
            bindings, devices = issuer.load_bindings(root)
            require(all(entry["reader_gid"] == 33 for entry in devices.values()))
        with stage("publisher key permissions"):
            private = publish.bounded_read(root, "publisher.pem", 4096, bindings["publisher_uid"], 0o600)
        with stage("published directory permissions"):
            publication = publish.directory(stack, root, "published", owner=0)
            require(os.fstat(publication).st_gid == 33 and stat.S_IMODE(os.fstat(publication).st_mode) == 0o750)
    # Pass protected private bytes only through stdin; never display either key.
    with stage("Ed25519 public key derivation"):
        result = subprocess.run(["/usr/bin/openssl", "pkey", "-pubout", "-outform", "DER"],
                                input=private, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=10, check=True, env=ENV, cwd="/")
        del private
        require(len(result.stdout) == 44 and result.stdout[:12] == bytes.fromhex("302a300506032b6570032100"))
        public = "base64:" + base64.b64encode(result.stdout[12:]).decode("ascii")
    return dormant, public


def prepare_config(publish, issuer, *, check_only):
    dormant, public = prepare_inputs(publish, issuer)
    config = BASE / "config/.env.managed"
    approval = BASE / "secrets" / APPROVAL
    for path in (config, approval, DATA / "controller.json", DATA / "timer-enabled", DATA / "automation.json"):
        provision.ensure_absent(path)
    if check_only:
        return
    hmac = "base64:" + base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    text = managed_text(dormant, public, hmac)
    provision.write_exclusive(config, text, 0o640, (0, 33))
    provision.sync_directory(config.parent)
    provision.write_exclusive(approval, approval_text(text), 0o444, (0, 0))
    provision.sync_directory(approval.parent)


def pin_reader(publish, issuer, controller, container, image, *, check_only):
    dormant, public = prepare_inputs(publish, issuer)
    with stage("managed config and approval"):
        text = read_config(BASE / "config/.env.managed", 8192, 0o640, 33, publish)
        values = dict(line.split("=", 1) for line in text.splitlines())
        require(text == managed_text(dormant, public, values["RCONFIG_F02_RECEIPT_HMAC_KEY"]))
        require(read_config(BASE / "secrets" / APPROVAL, 128, 0o444, 0, publish) == approval_text(text))
        for path in (DATA / "controller.json", DATA / "timer-enabled"):
            provision.ensure_absent(path)
    with stage("pinned Docker identity and mount contract"):
        config = {"version": 1, "container_id": container, "image_id": image, "intake_destination": INTAKE}
        reader = controller.DockerReader(str(DATA), config)
        mounts = reader.validate()
        destinations = {m.get("Destination"): m for m in mounts}
        storage = controller.APP_DIR + "/storage"
        required = {storage, controller.APP_DIR + "/.env", "/run/secrets/" + APPROVAL, INTAKE}
        presence = {
            "/run/secrets/presence_runtime_approval": BASE / "secrets/presence_runtime_approval",
            "/run/rconfig-local-presence": Path("/var/lib/rconfig-local-presence"),
        }
        if set(presence) & set(destinations):
            require(set(presence) <= set(destinations))
            for target, source in presence.items():
                protected(source, directory=target == "/run/rconfig-local-presence")
                mount = destinations[target]
                require(mount.get("Type") == "bind" and mount.get("Source") == str(source)
                        and mount.get("RW") is False)
            required |= set(presence)
        notifications = {f"/run/secrets/{name}": BASE / "secrets" / name
                         for name in ("notification_runtime_config", "notification_runtime_approval")}
        if set(notifications) & set(destinations):
            require(set(notifications) <= set(destinations))
            for target, source in notifications.items():
                protected(source)
                mount = destinations[target]
                require(mount.get("Type") == "bind" and mount.get("Source") == str(source)
                        and mount.get("RW") is False)
            required |= set(notifications)
        require(len(destinations) == len(mounts) and required <= set(destinations)
                and set(destinations) <= required | {"/tmp", controller.APP_DIR + "/bootstrap/cache"})
        volume = destinations[storage]
        require(volume.get("Type") == "volume" and volume.get("Name") == "rconfig-v8-custom_storage"
                and volume.get("RW") is True)
        for target in set(destinations) - required:
            require(destinations[target].get("Type") == "tmpfs")
        for source, target in ((BASE / "config/.env.managed", controller.APP_DIR + "/.env"),
                               (BASE / "secrets" / APPROVAL, "/run/secrets/" + APPROVAL)):
            matching = [m for m in mounts if m.get("Destination") == target]
            require(len(matching) == 1 and matching[0].get("Type") == "bind"
                    and matching[0].get("Source") == str(source) and matching[0].get("RW") is False)
    with stage("reader role metadata"):
        metadata = controller.command(controller.DOCKER + ["inspect", "--type", "container", "--format",
            '{{index .Config.Labels "com.docker.compose.project"}} {{index .Config.Labels "com.docker.compose.service"}} {{.Config.User}} {{.State.Health.Status}} {{json .Config.Cmd}} {{json .Config.Entrypoint}}',
            container], timeout=10).decode("ascii").strip()
        require(metadata == 'rconfig-v8-custom horizon 1000:33 healthy ["horizon"] ["/bin/sh","/var/www/html/rconfig/docker/production/role-entrypoint.sh"]')
    with stage("reader application preflight"):
        result = controller.command(controller.DOCKER + ["exec", "--user", controller.APP_USER,
            "--workdir", controller.APP_DIR, container, "/bin/sh",
            controller.APP_DIR + "/docker/production/role-entrypoint.sh", "horizon", "--check"], timeout=35)
        require(result == b"PRODUCTION_ROLE_PREFLIGHT=PASS (horizon)\n")
    if check_only:
        return
    provision.write_exclusive(DATA / "controller.json", json.dumps(config, separators=(",", ":")) + "\n", 0o600, (0, 0))
    provision.sync_directory(DATA)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    for name in ("check-config", "prepare-config", "check-reader", "pin-reader"):
        action.add_argument("--" + name, action="store_true")
    parser.add_argument("--container-id")
    parser.add_argument("--image-id")
    args = parser.parse_args()
    try:
        with stage("root operator identity"):
            require(os.geteuid() == 0)
            os.umask(0o077)
        with stage("trusted production scripts"):
            for file in (Path(__file__).absolute(), Path(provision.__file__).absolute()):
                protected(file)
        with stage("trusted publisher tools files"):
            for file in (TOOLS / "controller.py", TOOLS / "publish.py", TOOLS / "issue_grant.py",
                         TOOLS / "installed-v1"):
                protected(file)
        with stage("trusted OpenSSL binary"):
            protected(Path("/usr/bin/openssl"))
        with stage("trusted publisher imports"):
            sys.path.insert(0, str(TOOLS))
            import publish
            import issue_grant
            import controller
            controller.protected_install()
        with stage("installed publisher marker"):
            require(read_config(TOOLS / "installed-v1", 128, 0o400, 0, publish) == "managed-host-tools-v1\n")
        if args.check_config or args.prepare_config:
            require(args.container_id is None and args.image_id is None)
            with stage("managed configuration destination"):
                prepare_config(publish, issue_grant, check_only=args.check_config)
            print("PRODUCTION_MANAGED_CONFIG_PREFLIGHT=PASS" if args.check_config else "PRODUCTION_MANAGED_CONFIG_PREPARED=PASS")
        else:
            require(args.container_id is not None and args.image_id is not None)
            with stage("reader identity and enrollment"):
                pin_reader(publish, issue_grant, controller, args.container_id, args.image_id,
                           check_only=args.check_reader)
            print("PRODUCTION_MANAGED_READER_PREFLIGHT=PASS" if args.check_reader else "PRODUCTION_MANAGED_READER_PINNED=PASS")
    except ManagedRefusal as exc:
        # Only the constant stage labels supplied above may reach the caller.
        parser.exit(1, f"production managed operation refused stage={exc}; inspect any partial private state\n")
    except Exception:
        # Never include paths, subprocess output, credentials or raw dotenv in diagnostics.
        parser.exit(1, "production managed operation refused; inspect any partial private state\n")


if __name__ == "__main__":
    main()
