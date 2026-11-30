#!/bin/bash
# Disposable hosted fixture only: two jailed SSH identities and two bind mounts.
set -Eeuo pipefail
stage=preflight
trap 'printf "F02_SFTP_ISOLATION_FAILURE stage=%s line=%s\n" "$stage" "$LINENO" >&2' ERR
test "${F02_PRESENCE_DISPOSABLE:-}" = 1
test "$(id -u)" = 0
uid="$1"
gid="$2"
[[ "$uid" =~ ^[0-9]+$ && "$gid" =~ ^[0-9]+$ ]]
test "$uid" -ge 1000
test "$gid" -ge 1000
test "$uid" != 21001
test "$uid" != 21002
a=/sandbox/jails/presencea/incoming
b=/sandbox/jails/presenceb/incoming
for dir in "$a" "$b"; do
    mountpoint -q "$dir"
    test "$(stat -c '%u:%g:%a' "$dir")" = "$uid:$gid:700"
    test -z "$(ls -A "$dir")"
done
for dir in /sandbox /sandbox/jails /sandbox/jails/presencea /sandbox/jails/presenceb; do
    test "$(stat -c '%u:%g' "$dir")" = 0:0
    chmod 0755 "$dir"
done
server=
cleanup() {
    if test -n "$server"; then
        kill "$server" 2>/dev/null || true
        wait "$server" 2>/dev/null || true
    fi
    # GNU chmod preserves directory setgid with a four-digit numeric mode.
    chmod 00700 "$a" "$b"
}
trap cleanup EXIT
# Shared reader GID grants the synthetic host worker read access to files;
# each account can reach only its own mount through its distinct chroot.
stage=identities
groupadd -o -g "$gid" presence-readers
useradd -M -u 21001 -g presence-readers -d /incoming -s /usr/sbin/nologin -p '*' presencea
useradd -M -u 21002 -g presence-readers -d /incoming -s /usr/sbin/nologin -p '*' presenceb
test "$(id -u presencea)" != "$(id -u presenceb)"
chmod 2770 "$a" "$b"
stage=keys
install -d -m 0700 /sandbox/keys
install -d -m 0755 /sandbox/authorized /run/sshd
ssh-keygen -q -t ed25519 -N '' -f /sandbox/keys/host
for account in presencea presenceb; do
    ssh-keygen -q -t ed25519 -N '' -f "/sandbox/keys/$account"
    install -m 0644 "/sandbox/keys/$account.pub" "/sandbox/authorized/$account"
done
test "$(ssh-keygen -lf /sandbox/keys/presencea.pub | awk '{print $2}')" != "$(ssh-keygen -lf /sandbox/keys/presenceb.pub | awk '{print $2}')"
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
AllowUsers presencea presenceb
ChrootDirectory /sandbox/jails/%u
ForceCommand internal-sftp -d /incoming -u 0027
DisableForwarding yes
PermitTTY no
PermitUserRC no
PermitUserEnvironment no
Subsystem sftp internal-sftp
LogLevel ERROR
CONF
stage=sshd
/usr/sbin/sshd -t -f /sandbox/sshd.conf
/usr/sbin/sshd -D -e -f /sandbox/sshd.conf &
server=$!
batch() {
    local account="$1" key="$2"
    sftp -b - -P 2222 -i "/sandbox/keys/$key" \
        -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=3 \
        -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/sandbox/keys/known_hosts \
        -o GlobalKnownHostsFile=/dev/null "$account@127.0.0.1"
}
stage=readiness
ready=0
for attempt in $(seq 1 15); do
    if printf 'pwd\n' | batch presencea presencea >/dev/null 2>&1; then ready=1; break; fi
    sleep 1
done
test "$ready" = 1
stage=own_transfer
printf 'synthetic presence fixture\n' > /sandbox/keys/payload
chmod 0644 /sandbox/keys/payload
printf '%s\n' 'put /sandbox/keys/payload /incoming/backup_final.cfg' \
    'get /incoming/backup_final.cfg /sandbox/keys/read-a' | batch presencea presencea
printf '%s\n' 'put /sandbox/keys/payload /incoming/backup_upload.part' \
    'get /incoming/backup_upload.part /sandbox/keys/read-b' | batch presenceb presenceb
cmp /sandbox/keys/payload /sandbox/keys/read-a
cmp /sandbox/keys/payload /sandbox/keys/read-b
stage=file_metadata
test "$(stat -c '%u:%g:%a' "$a/backup_final.cfg")" = "21001:$gid:640"
test "$(stat -c '%u:%g:%a' "$b/backup_upload.part")" = "21002:$gid:640"
refuse_key() {
    if printf 'pwd\n' | batch "$1" "$2" > /sandbox/keys/refusal 2>&1; then
        return 1
    fi
    grep -Fq 'Permission denied (publickey)' /sandbox/keys/refusal
}
stage=wrong_key
refuse_key presencea presenceb
refuse_key presenceb presencea
refuse_path() {
    local account="$1" command="$2"
    if printf '%s\n' "$command" | batch "$account" "$account" > /sandbox/keys/refusal 2>&1; then
        return 1
    fi
    grep -Eiq 'No such file|Permission denied|not found|does not exist' /sandbox/keys/refusal
}
stage=cross_jail
for account in presencea presenceb; do
    if test "$account" = presencea; then
        other=presenceb
        otherfile=backup_upload.part
    else
        other=presencea
        otherfile=backup_final.cfg
    fi
    for target in "/../$other/incoming" "/sandbox/jails/$other/incoming"; do
        refuse_path "$account" "ls $target"
        refuse_path "$account" "get $target/$otherfile /sandbox/keys/cross-read"
        refuse_path "$account" "put /sandbox/keys/payload $target/backup_cross.cfg"
        refuse_path "$account" "rm $target/$otherfile"
    done
done
stage=integrity
test ! -e /sandbox/keys/cross-read
cmp /sandbox/keys/payload "$a/backup_final.cfg"
cmp /sandbox/keys/payload "$b/backup_upload.part"
test "$(ls -A "$a")" = backup_final.cfg
test "$(ls -A "$b")" = backup_upload.part
stage=restore_modes
cleanup
server=
trap - EXIT
for dir in "$a" "$b"; do
    test "$(stat -c '%u:%g:%a' "$dir")" = "$uid:$gid:700"
done
printf '%s\n' 'F02_LOCAL_PRESENCE_SFTP_DISTINCT_JAILS_OK (SYNTHETIC_ONLY)'
