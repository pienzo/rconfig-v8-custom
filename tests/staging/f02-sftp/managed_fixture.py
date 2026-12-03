"""Hosted, network-none fixture; not a deployed controller.

The fixed, key-authenticated SFTP principal is f02upload (UID 2001).
The host controls the actual SQL scope; the sender cannot supply it.
stdout carries a public key then a PRIVATE proof, captured, never logged.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path("/managed")
SCRIPTS = Path("/publisher")
PUBLISHER = 2005
UPLOADER = 2001
BYTES = b"SYNTHETIC-F02-FINAL-CONTENT\n"


def check(ok):
    if not ok:
        raise RuntimeError("Managed fixture refused")


def run(args, **kwargs):
    result = subprocess.run(args, capture_output=True, timeout=20, **kwargs)
    check(result.returncode == 0)
    return result.stdout


def make_dir(path, uid, gid, mode):
    path.mkdir()
    os.chown(path, uid, gid)
    path.chmod(mode)


def main():
    check(os.geteuid() == 0 and Path("/.dockerenv").is_file()
          and os.environ.get("GITHUB_ACTIONS") == "true"
          and os.environ.get("F02_SFTP_DISPOSABLE") == "1"
          and os.environ.get("F02_SFTP_MANAGED") == "1")
    device = int(os.environ["F02_SFTP_DEVICE"])
    reader = int(os.environ["F02_SFTP_READER_GID"])
    check(reader not in (0, PUBLISHER, UPLOADER))
    check(ROOT.stat().st_uid == 0 and not ROOT.stat().st_mode & 0o022)
    make_dir(ROOT / "grants", 0, PUBLISHER, 0o750)
    make_dir(ROOT / "claims", PUBLISHER, PUBLISHER, 0o700)
    final = ROOT / "published" / str(device)
    os.chown(final, PUBLISHER, reader)
    make_dir(ROOT / "published" / (".private-" + str(device)), PUBLISHER, PUBLISHER, 0o700)
    (ROOT / "quarantine" / str(device) / "incoming").chmod(0o750)
    key = ROOT / "publisher.pem"
    run(["/usr/bin/openssl", "genpkey", "-algorithm", "ED25519", "-out", str(key)])
    public = run(["/usr/bin/openssl", "pkey", "-in", str(key), "-pubout", "-outform", "DER"])
    check(len(public) == 44 and public.startswith(bytes.fromhex("302a300506032b6570032100")))
    os.chown(key, PUBLISHER, PUBLISHER)
    key.chmod(0o600)
    mapping = ROOT / "device-bindings.json"
    mapping.write_text(json.dumps({"version": 1, "publisher_uid": PUBLISHER,
                                   "publisher_gid": PUBLISHER, "devices": [
                                       {"device": device, "uploader_uid": UPLOADER, "reader_gid": reader}
                                   ]}), encoding="utf-8")
    mapping.chmod(0o600)
    print("F02_MANAGED_PUBLIC_KEY=base64:" + base64.b64encode(public[-32:]).decode(), flush=True)
    scope_raw = sys.stdin.buffer.read(4098)
    check(0 < len(scope_raw) <= 4097 and scope_raw.endswith(b"\n"))
    scope = json.loads(scope_raw)
    check(scope["device"] == device and scope["filename"] == "backup.cfg")
    issuer = [sys.executable, str(SCRIPTS / "issue_grant.py"), str(ROOT)]
    wrong = subprocess.run(issuer + [str(reader)], input=scope_raw, capture_output=True, timeout=10)
    check(wrong.returncode == 1 and not wrong.stdout)
    grant = run(issuer + [str(UPLOADER)], input=scope_raw)
    check(grant == run(issuer + [str(UPLOADER)], input=scope_raw))
    response = json.loads(grant)
    check(response["run"] == scope["run"] and response["device"] == device)
    manifest = {"version": 1, "device": device, "nonce": response["nonce"],
                "filename": "backup.cfg", "size": len(BYTES), "sha256": hashlib.sha256(BYTES).hexdigest()}
    Path("/sandbox/managed-backup").write_bytes(BYTES)
    Path("/sandbox/managed-manifest").write_text(json.dumps(manifest), encoding="utf-8")
    commands = (b"put /sandbox/managed-backup /incoming/backup.part\n"
                b"chmod 640 /incoming/backup.part\n"
                b"rename /incoming/backup.part /incoming/backup.cfg\n"
                b"put /sandbox/managed-manifest /incoming/backup.ready.json\n"
                b"chmod 640 /incoming/backup.ready.json\n")
    run(["/usr/bin/sftp", "-q", "-b", "-", "-P", "2222", "-i", "/sandbox/keys/client",
         "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
         "-o", "UserKnownHostsFile=/sandbox/keys/known_hosts", "-o", "GlobalKnownHostsFile=/dev/null",
         "-o", "ConnectTimeout=3", "f02upload@127.0.0.1"], input=commands)
    args = [sys.executable, str(SCRIPTS / "publish.py"), str(ROOT), str(scope["run"])]
    options = {"user": PUBLISHER, "group": PUBLISHER, "extra_groups": [UPLOADER, reader]}
    proof = run(args, **options)
    check(0 < len(proof) <= 4097 and proof.endswith(b"\n") and proof.count(b"\n") == 1)
    check(run(args, **options) == proof)
    sys.stdout.buffer.write(b"F02_MANAGED_PROOF=" + proof)
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("Managed SFTP fixture refused.", file=sys.stderr)
        sys.exit(1)
