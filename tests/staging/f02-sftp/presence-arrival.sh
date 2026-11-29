#!/bin/bash
# Disposable hosted fixture: actual SFTP over loopback, no published port.
set -euo pipefail
test "${F02_PRESENCE_DISPOSABLE:-}" = 1
test "$(id -u)" = 0
uid="$1"
gid="$2"
mode="${3:-complete}"
[[ "$mode" = complete || "$mode" = abort || "$mode" = rewrite || "$mode" = rewrite-again ]]
[[ "$uid" =~ ^[0-9]+$ && "$gid" =~ ^[0-9]+$ ]]
test "$uid" -ge 1000
test "$gid" -ge 1000
test "$(stat -c '%u:%g:%a' /sandbox/incoming)" = "$uid:$gid:700"
for d in device-1 device-2; do
    test "$(stat -c '%u:%g:%a' "/sandbox/incoming/$d")" = "$uid:$gid:700"
    if test "$mode" != rewrite && test "$mode" != rewrite-again; then
        test -z "$(ls -A "/sandbox/incoming/$d")"
    fi
done
test "$(stat -c '%u:%g' /sandbox)" = 0:0
chmod 0755 /sandbox
groupadd -o -g "$gid" presenceupload
useradd -M -o -u "$uid" -g presenceupload -d /incoming -s /usr/sbin/nologin -p '*' presenceupload
install -d -m 0700 /sandbox/keys
install -d -m 0755 /sandbox/authorized /run/sshd
ssh-keygen -q -t ed25519 -N '' -f /sandbox/keys/host
ssh-keygen -q -t ed25519 -N '' -f /sandbox/keys/client
install -m 0644 /sandbox/keys/client.pub /sandbox/authorized/presenceupload
printf '[127.0.0.1]:2222 %s\n' "$(cat /sandbox/keys/host.pub)" > /sandbox/keys/known_hosts
cat > /sandbox/sshd.conf <<'CONF'
Port 2222
ListenAddress 127.0.0.1
HostKey /sandbox/keys/host
PidFile /sandbox/sshd.pid
AuthorizedKeysFile /sandbox/authorized/%u
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
AuthenticationMethods publickey
PermitRootLogin no
UsePAM no
AllowUsers presenceupload
ChrootDirectory /sandbox
ForceCommand internal-sftp -d /incoming
DisableForwarding yes
PermitTTY no
PermitUserRC no
PermitUserEnvironment no
Subsystem sftp internal-sftp
LogLevel ERROR
CONF
/usr/sbin/sshd -t -f /sandbox/sshd.conf
/usr/sbin/sshd -D -e -f /sandbox/sshd.conf &
server=$!
trap 'kill "$server" 2>/dev/null || true; wait "$server" 2>/dev/null || true' EXIT
sftp_batch() {
    sftp -q -b - -P 2222 -i /sandbox/keys/client \
        -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=3 \
        -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/sandbox/keys/known_hosts \
        presenceupload@127.0.0.1
}
ready=0
for attempt in $(seq 1 15); do
    if printf 'pwd\n' | sftp_batch >/dev/null 2>&1; then ready=1; break; fi
    sleep 1
done
test "$ready" = 1
printf 'synthetic presence fixture\n' > /sandbox/keys/payload
if test "$mode" = rewrite || test "$mode" = rewrite-again; then
    cmp /sandbox/keys/payload /sandbox/incoming/device-2/backup_upload.part
    if test "$mode" = rewrite-again; then
        printf 'updated\n' >> /sandbox/keys/payload
    fi
    cmp /sandbox/keys/payload /sandbox/incoming/device-1/backup_final.cfg
    test ! -e /sandbox/incoming/device-1/backup_upload.part
    test ! -e /sandbox/incoming/device-2/backup_final.cfg
    if test "$mode" = rewrite-again; then
        printf 'again\n' >> /sandbox/keys/payload
        marker='F02_LOCAL_PRESENCE_SFTP_SECOND_REWRITE_OK (SYNTHETIC_ONLY)'
    else
        printf 'updated\n' >> /sandbox/keys/payload
        marker='F02_LOCAL_PRESENCE_SFTP_REWRITE_OK (SYNTHETIC_ONLY)'
    fi
    printf '%s\n' 'put /sandbox/keys/payload /incoming/device-1/backup_final.cfg' | sftp_batch
    cmp /sandbox/keys/payload /sandbox/incoming/device-1/backup_final.cfg
    printf '%s\n' "$marker"
    exit 0
fi
if test "$mode" = abort; then
    # SFTP v3 OPEN + WRITE acknowledged, then kill the owned SSH client
    # without ever sending CLOSE. No fabricated file write on the host.
    python3 - <<'PY'
import os
import select
import struct
import subprocess
import time
from pathlib import Path


def require(condition, label):
    if not condition:
        raise RuntimeError("SFTP abort fixture: " + label)


def u32(value):
    return struct.pack(">I", value)


def wire_string(value):
    return u32(len(value)) + value


def read_exact(fd, length):
    result = bytearray()
    deadline = time.monotonic() + 10
    while len(result) < length:
        remaining = deadline - time.monotonic()
        require(remaining > 0 and bool(select.select([fd], [], [], remaining)[0]), "response timeout")
        chunk = os.read(fd, length - len(result))
        require(bool(chunk), "unexpected EOF")
        result.extend(chunk)
    return bytes(result)


def exchange(client, payload):
    client.stdin.write(u32(len(payload)) + payload)
    client.stdin.flush()
    fd = client.stdout.fileno()
    length = struct.unpack(">I", read_exact(fd, 4))[0]
    require(0 < length <= 65536, "bounded packet")
    return read_exact(fd, length)


full = Path("/sandbox/keys/payload").read_bytes()
prefix = full[:8]
require(prefix == b"syntheti" and len(full) > len(prefix), "incomplete payload")
args = [
    "ssh", "-T", "-s", "-p", "2222", "-i", "/sandbox/keys/client",
    "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
    "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=/sandbox/keys/known_hosts",
    "-o", "GlobalKnownHostsFile=/dev/null", "-o", "ConnectTimeout=3",
    "presenceupload@127.0.0.1", "sftp",
]
for remote in ("/incoming/device-1/backup_final.cfg", "/incoming/device-2/backup_upload.part"):
    client = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        require(exchange(client, bytes([1]) + u32(3))[:5] == bytes([2]) + u32(3), "v3 negotiation")
        response = exchange(client, bytes([3]) + u32(1) + wire_string(remote.encode()) + u32(2 | 8 | 16) + u32(0))
        require(len(response) >= 9 and response[:5] == bytes([102]) + u32(1), "open handle")
        size = struct.unpack(">I", response[5:9])[0]
        require(0 < size <= 256 and len(response) == 9 + size, "handle bounds")
        response = exchange(client, bytes([6]) + u32(2) + wire_string(response[9:]) + struct.pack(">Q", 0) + wire_string(prefix))
        require(response[:9] == bytes([101]) + u32(2) + u32(0), "acknowledged write")
        require(Path("/sandbox" + remote).read_bytes() == prefix, "retained prefix")
        require(client.poll() is None, "client active before interruption")
        client.kill()
        require(client.wait(timeout=10) == -9, "client killed before close")
    finally:
        if client.poll() is None:
            client.kill()
            client.wait(timeout=10)
        client.stdin.close()
        client.stdout.close()
    require(Path("/sandbox" + remote).read_bytes() == prefix, "partial retained after interruption")
PY
    printf 'pwd\n' | sftp_batch >/dev/null
    test ! -e /sandbox/incoming/device-1/backup_upload.part
    test ! -e /sandbox/incoming/device-2/backup_final.cfg
    printf '%s\n' 'F02_LOCAL_PRESENCE_SFTP_ABORT_BEFORE_CLOSE_OK (SYNTHETIC_ONLY)'
    exit 0
fi
printf '%s\n' \
    'put /sandbox/keys/payload /incoming/device-1/backup_upload.part' \
    'rename /incoming/device-1/backup_upload.part /incoming/device-1/backup_final.cfg' \
    'put /sandbox/keys/payload /incoming/device-2/backup_upload.part' | sftp_batch
cmp /sandbox/keys/payload /sandbox/incoming/device-1/backup_final.cfg
cmp /sandbox/keys/payload /sandbox/incoming/device-2/backup_upload.part
test ! -e /sandbox/incoming/device-1/backup_upload.part
test ! -e /sandbox/incoming/device-2/backup_final.cfg
printf '%s\n' 'F02_LOCAL_PRESENCE_REAL_SFTP_UPLOAD_OK (SYNTHETIC_ONLY)'
