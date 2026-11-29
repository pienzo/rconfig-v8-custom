#!/bin/bash
# Disposable hosted fixture: actual SFTP over loopback, no published port.
set -euo pipefail
test "${F02_PRESENCE_DISPOSABLE:-}" = 1
test "$(id -u)" = 0
uid="$1"
gid="$2"
[[ "$uid" =~ ^[0-9]+$ && "$gid" =~ ^[0-9]+$ ]]
test "$uid" -ge 1000
test "$gid" -ge 1000
test "$(stat -c '%u:%g:%a' /sandbox/incoming)" = "$uid:$gid:700"
for d in device-1 device-2; do
    test "$(stat -c '%u:%g:%a' "/sandbox/incoming/$d")" = "$uid:$gid:700"
    test -z "$(ls -A "/sandbox/incoming/$d")"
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
printf '%s\n' \
    'put /sandbox/keys/payload /incoming/device-1/backup_upload.part' \
    'rename /incoming/device-1/backup_upload.part /incoming/device-1/backup_final.cfg' \
    'put /sandbox/keys/payload /incoming/device-2/backup_upload.part' | sftp_batch
cmp /sandbox/keys/payload /sandbox/incoming/device-1/backup_final.cfg
cmp /sandbox/keys/payload /sandbox/incoming/device-2/backup_upload.part
test ! -e /sandbox/incoming/device-1/backup_upload.part
test ! -e /sandbox/incoming/device-2/backup_final.cfg
printf '%s\n' 'F02_LOCAL_PRESENCE_REAL_SFTP_UPLOAD_OK (SYNTHETIC_ONLY)'
