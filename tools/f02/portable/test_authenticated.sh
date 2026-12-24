#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Disposable CI container ONLY: creates synthetic in-container users/keys.
set -euo pipefail
test -f /.dockerenv
test "$(id -u)" = 0
test ! -e /run/rconfig-f02
test ! -e /var/lib/rconfig-f02
cd /opt/f02
PYTHONPATH=/opt/f02 python3 -B -m unittest discover -s portable -p 'test_*.py' -v

umask 077
work=$(mktemp -d)
pid=
cleanup() {
    if [ -n "$pid" ]; then kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; fi
    rm -rf -- "$work"
}
trap cleanup EXIT
install -d -m 0755 /run/rconfig-f02 /var/lib/rconfig-f02 /run/sshd
for device in 1 2; do
    ssh-keygen -q -t ed25519 -N '' -f "$work/key-$device"
done
python3 - "$work" <<'PYTHON'
import json
from pathlib import Path
import sys
work = Path(sys.argv[1])
policy = {"version": 1, "budget": {
    "version": 1, "total": {"bytes": 131072, "files": 1000},
    "publication": {"bytes": 512, "files": 1},
    "metadata": {"bytes": 65536, "files": 100},
    "reserve_bytes": 67108864, "reserve_inodes": 128}, "devices": [
        {"device": d, "rule": d, "filename": "backup-{run}.cfg",
         "public_key": " ".join((work / f"key-{d}.pub").read_text().split()[:2]),
         "limits": {"max_bytes": 2048, "max_files": 8, "max_file_bytes": 512,
                    "reserve_bytes": 67108864, "reserve_inodes": 128}} for d in (1, 2)]}
(work / "enrollment.json").write_text(json.dumps(policy))
PYTHON
provision() { PYTHONPATH=/opt/f02 python3 -B -m portable.provision "$1" < "$work/enrollment.json"; }
# Simulate an interrupted attempt on the empty volumes. A second init
# must neither proceed nor silently remove the fence.
printf 'attempt-v1\n' > /run/rconfig-f02/provisioning-v1
chmod 0400 /run/rconfig-f02/provisioning-v1
if provision init; then exit 1; fi
test -z "$(ls -A /var/lib/rconfig-f02)"
test "$(cat /run/rconfig-f02/provisioning-v1)" = attempt-v1
# Disposable fixture only: reset the simulated fence to test fresh install.
rm /run/rconfig-f02/provisioning-v1
provision init
test -z "$(ls -A /var/lib/rconfig-f02/portable-enabled)"
provision accounts
provision accounts
# Repeating init must not replace identities, keys or files.
sha256sum /run/rconfig-f02/host_ed25519 /var/lib/rconfig-f02/publisher.pem > "$work/keys.sha"
provision init
sha256sum --status -c "$work/keys.sha"
# Tampered protected state and altered enrollment fail closed without repair.
chmod 0444 /run/rconfig-f02/portable-bindings/20000.json
if provision init; then exit 1; fi
test "$(stat -c %a /run/rconfig-f02/portable-bindings/20000.json)" = 444
chmod 0440 /run/rconfig-f02/portable-bindings/20000.json
python3 - "$work" <<'PYTHON'
import json
from pathlib import Path
import sys
work = Path(sys.argv[1])
policy = json.loads((work / "enrollment.json").read_text())
policy["devices"][0]["rule"] += 100
(work / "changed.json").write_text(json.dumps(policy))
PYTHON
if PYTHONPATH=/opt/f02 python3 -B -m portable.provision init < "$work/changed.json"; then exit 1; fi
sha256sum --status -c "$work/keys.sha"
provision verify
echo F02_PORTABLE_PROVISION_AND_RECREATE=PASS
printf '[127.0.0.1]:2222 %s\n' "$(cat /run/rconfig-f02/host_ed25519.pub)" > "$work/known_hosts"
for device in 1 2; do
    uid=$((19999 + device))
    jail="/var/lib/rconfig-f02/quarantine/$device"
    printf '{"device":%s,"synthetic":true}\n' "$device" > "$work/grant-$device.json"
    install -o root -g "$uid" -m 0440 "$work/grant-$device.json" "$jail/grants/$device.json"
done
/usr/sbin/sshd -t -f /etc/ssh/f02_sshd_config
/usr/sbin/sshd -D -e -f /etc/ssh/f02_sshd_config > "$work/sshd.log" 2>&1 &
pid=$!
common=(-o StrictHostKeyChecking=yes -o "UserKnownHostsFile=$work/known_hosts" \
        -o GlobalKnownHostsFile=/dev/null -o IdentitiesOnly=yes -o BatchMode=yes \
        -o ConnectTimeout=3 -o LogLevel=ERROR)
client() {
    local device=$1 key=$2
    shift 2
    timeout 15 sftp -q -P 2222 "${common[@]}" -i "$work/key-$key" -b - \
        "f02-$device@127.0.0.1" "$@"
}
refuse() {
    local rc=0
    "$@" || rc=$?
    if [ "$rc" != 1 ] && [ "$rc" != 255 ]; then
        echo "Expected explicit rejection, got status $rc" >&2
        exit 1
    fi
}
cd "$work"
# Bound readiness retry. No service is reachable outside the container.
ready=0
for attempt in $(seq 1 30); do
    if printf 'pwd\nbye\n' | client 1 1 > "$work/ready.log" 2>&1; then ready=1; break; fi
    kill -0 "$pid"
    sleep 1
done
if [ "$ready" != 1 ]; then cat "$work/ready.log" "$work/sshd.log"; exit 1; fi
printf 'synthetic backup\n' > fixture.cfg
printf '{}\n' > manifest.json
for d in 1 2; do
    printf 'pwd\nls /\nget /grants/%s.json fetched-%s.json\nput fixture.cfg /incoming/backup.cfg\nchmod 640 /incoming/backup.cfg\nput manifest.json /incoming/backup.ready.json\nbye\n' "$d" "$d" | client "$d" "$d"
    cmp "fetched-$d.json" "grant-$d.json"
    cmp fixture.cfg "/var/lib/rconfig-f02/quarantine/$d/incoming/backup.cfg"
    test "$(stat -c '%u:%g:%a' "/var/lib/rconfig-f02/quarantine/$d/incoming/backup.cfg")" = "$((19999+d)):$((19999+d)):640"
done
printf 'bye\n' | refuse client 1 2
printf 'bye\n' | refuse client 2 1
printf 'get /grants/2.json foreign\nbye\n' | refuse client 1 1
printf 'get /grants/1.json foreign\nbye\n' | refuse client 2 2
printf 'put fixture.cfg /grants/1.json\nbye\n' | refuse client 1 1
printf 'get /etc/passwd stolen\nbye\n' | refuse client 1 1
printf 'chmod 777 /incoming/backup.cfg\nbye\n' | refuse client 1 1
refuse timeout 15 ssh -T -p 2222 "${common[@]}" -i "$work/key-1" f02-1@127.0.0.1 id
# Publisher lock held for device 1: sender 1 must fail, 2 remains independent.
(
    flock -n 9
    printf 'pwd\nbye\n' | refuse client 1 1
    printf 'pwd\nbye\n' | client 2 2
) 9</var/lib/rconfig-f02/quarantine/1/session.lock
printf 'pwd\nbye\n' | client 1 1
# Binding path is selected by OS identity. Revocation fails closed.
chmod 0444 /run/rconfig-f02/portable-bindings/20000.json
printf 'pwd\nbye\n' | refuse client 1 1
chmod 0440 /run/rconfig-f02/portable-bindings/20000.json
printf 'pwd\nbye\n' | client 1 1
cmp grant-1.json /var/lib/rconfig-f02/quarantine/1/grants/1.json
cmp grant-2.json /var/lib/rconfig-f02/quarantine/2/grants/2.json
test ! -e stolen
test ! -e foreign
echo 'F02_PORTABLE_AUTHENTICATED_SFTP=PASS'
# The same authenticated client now drives real grant/publication/claim
# creation against a synthetic CLI contract. No real database or SUCCESS.
PYTHONPATH=/opt/f02 python3 -B -m portable.check_coordinator
