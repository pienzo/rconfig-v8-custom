#!/bin/bash
# Disposable hosted fixture: actual SFTP over loopback, no published port.
set -euo pipefail
test "${F02_PRESENCE_DISPOSABLE:-}" = 1
test "$(id -u)" = 0
uid="$1"
gid="$2"
mode="${3:-complete}"
[[ "$mode" = complete || "$mode" = abort || "$mode" = rewrite || "$mode" = rewrite-again || "$mode" = live || "$mode" = eligibility ]]
[[ "$uid" =~ ^[0-9]+$ && "$gid" =~ ^[0-9]+$ ]]
test "$uid" -ge 1000
test "$gid" -ge 1000
test "$(stat -c '%u:%g:%a' /sandbox/incoming)" = "$uid:$gid:700"
devices=(device-1 device-2)
if test "$mode" = eligibility; then devices+=(device-3 device-4 device-5); fi
for d in "${devices[@]}"; do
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
if test "$mode" = eligibility; then
    printf '12345678' > /sandbox/keys/eligible
    : > /sandbox/keys/empty
    printf '1234567' > /sandbox/keys/short
    cp /sandbox/keys/eligible /sandbox/keys/stale
    cp /sandbox/keys/eligible /sandbox/keys/future
    touch -m -d @946684800 /sandbox/keys/stale
    touch -m -d @1893456000 /sandbox/keys/future
    printf '%s\n' \
        'put /sandbox/keys/eligible /incoming/device-1/backup_final.cfg' \
        'put /sandbox/keys/empty /incoming/device-2/backup_final.cfg' \
        'put /sandbox/keys/short /incoming/device-3/backup_final.cfg' \
        'put -p /sandbox/keys/stale /incoming/device-4/backup_final.cfg' \
        'put -p /sandbox/keys/future /incoming/device-5/backup_final.cfg' | sftp_batch
    sources=(eligible empty short stale future)
    for i in 1 2 3 4 5; do
        cmp "/sandbox/keys/${sources[i-1]}" "/sandbox/incoming/device-$i/backup_final.cfg"
    done
    test "$(stat -c %Y /sandbox/incoming/device-4/backup_final.cfg)" = 946684800
    test "$(stat -c %Y /sandbox/incoming/device-5/backup_final.cfg)" = 1893456000
    printf '%s\n' 'F02_LOCAL_PRESENCE_SFTP_ELIGIBILITY_UPLOAD_OK (SYNTHETIC_ONLY)'
    exit 0
fi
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
if test "$mode" = abort || test "$mode" = live; then
    # Live mode holds one actual SFTP handle across the worker observations.
    if test "$mode" = live; then
        printf '%s\n' 'put /sandbox/keys/payload /incoming/device-2/backup_upload.part' | sftp_batch
    fi
    F02_PRESENCE_MODE="$mode" python3 - <<'PY'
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
live = os.environ["F02_PRESENCE_MODE"] == "live"
paths = ["/incoming/device-1/backup_final.cfg"]
if not live:
    paths.append("/incoming/device-2/backup_upload.part")


def wait_control(name, client):
    deadline = time.monotonic() + 210
    control = Path("/sandbox/incoming") / name
    while not control.is_file() or control.read_bytes() != b"go\n":
        require(client.poll() is None and time.monotonic() < deadline, "bounded live control")
        time.sleep(0.1)
    require(client.poll() is None, "same client alive at control")


for remote in paths:
    client = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        require(exchange(client, bytes([1]) + u32(3))[:5] == bytes([2]) + u32(3), "v3 negotiation")
        response = exchange(client, bytes([3]) + u32(1) + wire_string(remote.encode()) + u32(2 | 8 | 16) + u32(0))
        require(len(response) >= 9 and response[:5] == bytes([102]) + u32(1), "open handle")
        size = struct.unpack(">I", response[5:9])[0]
        require(0 < size <= 256 and len(response) == 9 + size, "handle bounds")
        handle = response[9:]
        content = full if live else prefix
        response = exchange(client, bytes([6]) + u32(2) + wire_string(handle) + struct.pack(">Q", 0) + wire_string(content))
        require(response[:9] == bytes([101]) + u32(2) + u32(0), "acknowledged write")
        require(Path("/sandbox" + remote).read_bytes() == content, "retained bytes")
        require(client.poll() is None, "client active after write")
        if live:
            print("F02_LOCAL_PRESENCE_SFTP_OPEN_READY_OK (SYNTHETIC_ONLY)", flush=True)
            wait_control("live-append", client)
            suffix = b"updated\n"
            response = exchange(client, bytes([6]) + u32(3) + wire_string(handle) + struct.pack(">Q", len(full)) + wire_string(suffix))
            require(response[:9] == bytes([101]) + u32(3) + u32(0), "same handle append acknowledged")
            content = full + suffix
            require(Path("/sandbox" + remote).read_bytes() == content, "appended bytes")
            print("F02_LOCAL_PRESENCE_SFTP_OPEN_APPEND_OK (SYNTHETIC_ONLY)", flush=True)
            wait_control("live-close", client)
            response = exchange(client, bytes([8]) + u32(4) + wire_string(handle))
            require(response[:5] == bytes([105]) + u32(4), "same handle FSTAT before close")
            response = exchange(client, bytes([4]) + u32(5) + wire_string(handle))
            require(response[:9] == bytes([101]) + u32(5) + u32(0), "same handle CLOSE acknowledged")
            client.stdin.close()
            require(client.wait(timeout=10) == 0, "client exits after close")
        else:
            client.kill()
            require(client.wait(timeout=10) == -9, "client killed before close")
    finally:
        if client.poll() is None:
            client.kill()
            client.wait(timeout=10)
        client.stdin.close()
        client.stdout.close()
    require(Path("/sandbox" + remote).read_bytes() == content, "bytes retained after session")
PY
    printf 'pwd\n' | sftp_batch >/dev/null
    test ! -e /sandbox/incoming/device-1/backup_upload.part
    test ! -e /sandbox/incoming/device-2/backup_final.cfg
    if test "$mode" = live; then
        printf '%s\n' 'F02_LOCAL_PRESENCE_SFTP_OPEN_CLOSE_ACK_OK (SYNTHETIC_ONLY)'
    else
        printf '%s\n' 'F02_LOCAL_PRESENCE_SFTP_ABORT_BEFORE_CLOSE_OK (SYNTHETIC_ONLY)'
    fi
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
