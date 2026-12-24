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
install -d -m 0755 /run/rconfig-f02/authorized_keys /run/rconfig-f02/portable-bindings \
    /var/lib/rconfig-f02/quarantine /run/sshd
chmod 0755 /run/rconfig-f02 /var/lib/rconfig-f02
ssh-keygen -q -t ed25519 -N '' -f /run/rconfig-f02/host_ed25519
printf '[127.0.0.1]:2222 %s\n' "$(cat /run/rconfig-f02/host_ed25519.pub)" > "$work/known_hosts"
for device in 1 2; do
    uid=$((12000 + device))
    user="f02-${device}"
    # Locked system account passwords can prevent public-key login with
    # UsePAM=no. Use an unknown random hash; password auth is disabled.
    groupadd -g "$uid" "$user"
    useradd -M -d /nonexistent -s /bin/sh -u "$uid" -g "$uid" \
        -p "$(openssl passwd -6 "$(openssl rand -hex 32)")" "$user"
    test "$(id -g "$user")" = "$uid"
    jail="/var/lib/rconfig-f02/quarantine/$device"
    install -d -m 0755 "$jail"
    install -d -o "$uid" -g "$uid" -m 0750 "$jail/incoming"
    install -d -o root -g "$uid" -m 0750 "$jail/grants"
    install -o root -g root -m 0444 /dev/null "$jail/session.lock"
    printf '{"device":%s,"synthetic":true}\n' "$device" > "$work/grant-$device.json"
    install -o root -g "$uid" -m 0440 "$work/grant-$device.json" "$jail/grants/$device.json"
    printf '{"version":1,"device":%s,"uid":%s,"gid":%s,"limits":{"max_bytes":256,"max_files":4,"max_file_bytes":128,"reserve_bytes":67108864,"reserve_inodes":128}}\n' \
        "$device" "$uid" "$uid" > "$work/policy.json"
    install -o root -g "$uid" -m 0440 "$work/policy.json" "/run/rconfig-f02/portable-bindings/$uid.json"
    ssh-keygen -q -t ed25519 -N '' -f "$work/key-$device"
    install -o root -g root -m 0444 "$work/key-$device.pub" "/run/rconfig-f02/authorized_keys/$user"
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
    test "$(stat -c '%u:%g:%a' "/var/lib/rconfig-f02/quarantine/$d/incoming/backup.cfg")" = "$((12000+d)):$((12000+d)):640"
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
chmod 0444 /run/rconfig-f02/portable-bindings/12001.json
printf 'pwd\nbye\n' | refuse client 1 1
chmod 0440 /run/rconfig-f02/portable-bindings/12001.json
printf 'pwd\nbye\n' | client 1 1
cmp grant-1.json /var/lib/rconfig-f02/quarantine/1/grants/1.json
cmp grant-2.json /var/lib/rconfig-f02/quarantine/2/grants/2.json
test ! -e stolen
test ! -e foreign
echo 'F02_PORTABLE_AUTHENTICATED_SFTP=PASS'
# The same authenticated client now drives real grant/publication/claim
# creation against a synthetic CLI contract. No real database or SUCCESS.
PYTHONPATH=/opt/f02 python3 -B -m portable.check_coordinator
