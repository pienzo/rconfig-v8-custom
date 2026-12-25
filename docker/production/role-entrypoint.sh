#!/bin/sh
# Explicit dormant or Managed production profile. No installer, rekey,
# migrate, repair, SFTP listener, timer or provider activation.
set -eu

fail() {
    printf 'production role refused: %s\n' "$1" >&2
    exit 1
}

[ "$#" -ge 1 ] && [ "$#" -le 2 ] || fail 'expected role [--check]'
role=$1
mode=${2:-}
case "$role" in app|horizon|scheduler) ;; *) fail 'invalid role' ;; esac
case "$mode" in ''|--check) ;; *) fail 'invalid mode' ;; esac
[ "${IS_DOCKER:-}" = true ] && [ -f /.dockerenv ] || fail 'explicit production runtime profile required'
profile=${RCONFIG_PRODUCTION_RUNTIME:-}
case "$profile" in dormant-v1|managed-v1) ;; *) fail 'explicit production runtime profile required' ;; esac

root=/var/www/html/rconfig
cd "$root" || fail 'application directory unavailable'

mount_mode() {
    LC_ALL=C awk -v target="$1" -v mode="$2" '
        $5 == target {
            count++
            if ($6 ~ ("(^|,)" mode "(,|$)")) matches++
        }
        END { exit !(count == 1 && matches == 1) }
    ' /proc/self/mountinfo
}

mount_mode / ro || fail 'read-only container root required'
dotenv="$root/.env"
portable=${RCONFIG_PORTABLE_CONFIG:-}
case "$portable" in
    '') mount_mode "$dotenv" ro || fail 'protected dotenv must be an explicit read-only mount' ;;
    portable-v1)
        dotenv=/run/rconfig-config/.env
        mount_mode /run/rconfig-config ro || fail 'portable configuration volume must be read-only'
        ;;
    *) fail 'invalid portable configuration profile' ;;
esac
mount_mode "$root/storage" rw || fail 'persistent storage mount required'
mount_mode "$root/bootstrap/cache" rw || fail 'writable bootstrap cache mount required'
LC_ALL=C awk '$1 == "NoNewPrivs:" && $2 == 1 { ok=1 } END { exit !ok }' /proc/self/status ||
    fail 'no-new-privileges required'

no_mount_tree() {
    LC_ALL=C awk -v target="$1" '
        $5 == target || index($5, target "/") == 1 { found=1 }
        END { exit found }
    ' /proc/self/mountinfo
}

for path in /run/docker.sock /var/run/docker.sock \
    /run/secrets/admin_password /run/secrets/staging_admin_password \
    /run/secrets/staging_f02_managed_approval /mnt/f02-synthetic; do
    [ ! -e "$path" ] && [ ! -L "$path" ] || fail 'forbidden privileged, bootstrap or external-intake path'
done
# The TLS private key is app-parent-only; never mount it into any worker.
tls_profile=${RCONFIG_PRODUCTION_HTTPS:-}
tls_chain=/run/secrets/rconfig_https_chain
tls_key=/run/secrets/rconfig_https_key
if [ "$tls_profile" = direct-v1 ] && [ "$role" = app ]; then
    if [ "$portable" = portable-v1 ]; then
        mount_mode /run/secrets ro &&
            [ "$(stat -c '%u:%g:%a' /run/secrets)" = 0:0:700 ] &&
            [ ! -L /run/secrets ] ||
            fail 'portable TLS volume must be protected and read-only'
        LC_ALL=C awk 'index($5, "/run/secrets/") == 1 { found=1 } END { exit found }' /proc/self/mountinfo ||
            fail 'nested TLS mounts forbidden'
        for path in "$tls_chain" "$tls_key"; do
            [ -f "$path" ] && [ ! -L "$path" ] || fail 'portable TLS credential missing'
        done
    else
        for path in "$tls_chain" "$tls_key"; do
            [ -f "$path" ] && [ ! -L "$path" ] && mount_mode "$path" ro ||
                fail 'HTTPS certificate and key must be read-only file mounts'
        done
    fi
    [ "$(stat -c '%u:%g:%a' "$tls_chain")" = 0:0:444 ] &&
        [ "$(stat -c '%u:%g:%a' "$tls_key")" = 0:0:400 ] ||
        fail 'protected HTTPS certificate and key permissions required'
else
    [ -z "$tls_profile" ] && [ -z "${RCONFIG_HTTPS_PORT:-}" ] && [ -z "${RCONFIG_HTTPS_BIND_IP:-}" ] ||
        fail 'HTTPS profile is app-only'
    for path in "$tls_chain" "$tls_key"; do
        [ ! -e "$path" ] && [ ! -L "$path" ] && no_mount_tree "$path" ||
            fail 'HTTPS credential mount forbidden without profile'
    done
fi

intake=/run/rconfig-f02/published
approval=/run/secrets/managed_runtime_approval
if [ "$profile" = managed-v1 ]; then
    if [ "$portable" = portable-v1 ]; then
        approval=/run/rconfig-config/managed_runtime_approval
        [ -f "$approval" ] && [ ! -L "$approval" ] && mount_mode /run/rconfig-config ro ||
            fail 'managed approval must be mounted read-only'
        [ ! -e /run/secrets/managed_runtime_approval ] && [ ! -L /run/secrets/managed_runtime_approval ] &&
            no_mount_tree /run/secrets/managed_runtime_approval || fail 'legacy managed approval forbidden in portable profile'
    else
        [ -f "$approval" ] && [ ! -L "$approval" ] && mount_mode "$approval" ro ||
            fail 'managed approval must be mounted read-only'
    fi
    if [ "$role" = horizon ]; then
        [ -d "$intake" ] && [ ! -L "$intake" ] && mount_mode "$intake" ro ||
            fail 'managed reader intake must be mounted read-only'
        LC_ALL=C awk -v target="$intake/" 'index($5, target) == 1 { found=1 } END { exit found }' /proc/self/mountinfo ||
            fail 'managed reader nested intake mount forbidden'
        [ -r "$intake" ] && [ -x "$intake" ] && [ ! -w "$intake" ] &&
            [ -x /usr/local/libexec/rconfig-f02-safe-digest ] || fail 'managed reader or digest helper unavailable'
    else
        [ ! -e "$intake" ] && [ ! -L "$intake" ] && no_mount_tree "$intake" ||
            fail 'managed intake is worker-only'
    fi
else
    [ ! -e "$approval" ] && [ ! -L "$approval" ] && no_mount_tree "$approval" &&
        [ ! -e "$intake" ] && [ ! -L "$intake" ] && no_mount_tree "$intake" ||
        fail 'dormant role cannot receive managed configuration or intake'
fi
# Local Presence is independent of the Managed receipt profile. Only the
# worker sees the approved source tree; no mounted PHP or arbitrary path.
presence_profile=${RCONFIG_PRODUCTION_PRESENCE:-}
presence_root=/run/rconfig-local-presence
presence_legacy_approval=/run/secrets/presence_runtime_approval
presence_approval="$presence_legacy_approval"
presence_seal=/run/rconfig-presence
case "$presence_profile" in
    local-presence-v1)
        if [ "$portable" = portable-v1 ]; then
            presence_approval="$presence_seal/presence_runtime_approval"
            [ -d "$presence_seal" ] && [ ! -L "$presence_seal" ] &&
                mount_mode "$presence_seal" ro &&
                [ "$(stat -c '%u:%g:%a' "$presence_seal")" = 0:0:755 ] &&
                [ "$(ls -A "$presence_seal")" = presence_runtime_approval ] &&
                [ ! -e "$presence_legacy_approval" ] && [ ! -L "$presence_legacy_approval" ] &&
                no_mount_tree "$presence_legacy_approval" ||
                fail 'portable presence approval must be a protected read-only mount'
            LC_ALL=C awk -v target="$presence_seal/" 'index($5, target) == 1 { found=1 } END { exit found }' /proc/self/mountinfo ||
                fail 'nested presence approval mount forbidden'
        else
            [ ! -e "$presence_seal" ] && [ ! -L "$presence_seal" ] && no_mount_tree "$presence_seal" &&
                mount_mode "$presence_approval" ro ||
                fail 'presence approval must be a protected read-only mount'
        fi
        [ -f "$presence_approval" ] && [ ! -L "$presence_approval" ] &&
            [ "$(stat -c '%u:%g:%a' "$presence_approval")" = 0:0:444 ] ||
            fail 'presence approval must be a protected read-only mount'
        if [ "$role" = horizon ]; then
            [ -d "$presence_root" ] && [ ! -L "$presence_root" ] &&
                mount_mode "$presence_root" ro && [ -r "$presence_root" ] &&
                [ -x "$presence_root" ] && [ ! -w "$presence_root" ] ||
                fail 'presence source must be worker-readable and read-only'
            if [ "$portable" = portable-v1 ]; then
                /bin/sh "$root/docker/production/portable_presence_source.sh" >/dev/null ||
                    fail 'portable presence source preflight refused'
            else
                [ "$(stat -c '%u:%g:%a' "$presence_root")" = 0:33:750 ] ||
                    fail 'presence source root ownership or mode mismatch'
            fi
            LC_ALL=C awk -v target="$presence_root/" 'index($5, target) == 1 { found=1 } END { exit found }' /proc/self/mountinfo ||
                fail 'presence nested source mount forbidden'
        else
            [ ! -e "$presence_root" ] && [ ! -L "$presence_root" ] && no_mount_tree "$presence_root" ||
                fail 'presence source is worker-only'
        fi
        ;;
    '')
        [ ! -e "$presence_approval" ] && [ ! -L "$presence_approval" ] && no_mount_tree "$presence_approval" &&
            [ ! -e "$presence_seal" ] && [ ! -L "$presence_seal" ] && no_mount_tree "$presence_seal" &&
            [ ! -e "$presence_root" ] && [ ! -L "$presence_root" ] && no_mount_tree "$presence_root" ||
            fail 'presence mount forbidden without profile'
        ;;
    *) fail 'invalid presence profile' ;;
esac
# Provider credentials are never supplied by ambient environment or Compose interpolation.
notification_profile=${RCONFIG_PRODUCTION_NOTIFICATIONS:-}
notification_seal=/run/rconfig-notifications
case "$notification_profile" in
    notifications-v1)
        if [ "$portable" = portable-v1 ]; then
            [ -d "$notification_seal" ] && [ ! -L "$notification_seal" ] &&
                mount_mode "$notification_seal" ro &&
                [ "$(stat -c '%u:%g:%a' "$notification_seal")" = 0:33:750 ] &&
                [ "$(ls -A "$notification_seal")" = "$(printf 'notification_runtime_approval\nnotification_runtime_config')" ] ||
                fail 'portable notification profile requires protected read-only volume'
            LC_ALL=C awk -v target="$notification_seal/" 'index($5, target) == 1 { found=1 } END { exit found }' /proc/self/mountinfo ||
                fail 'nested notification mount forbidden'
            for path in /run/secrets/notification_runtime_config /run/secrets/notification_runtime_approval; do
                [ ! -e "$path" ] && [ ! -L "$path" ] && no_mount_tree "$path" ||
                    fail 'legacy notification mounts forbidden in portable profile'
            done
        else
            [ ! -e "$notification_seal" ] && [ ! -L "$notification_seal" ] && no_mount_tree "$notification_seal" ||
                fail 'portable notification mount forbidden in legacy profile'
            for path in /run/secrets/notification_runtime_config /run/secrets/notification_runtime_approval; do
                [ -f "$path" ] && [ ! -L "$path" ] && mount_mode "$path" ro ||
                    fail 'notification profile requires protected read-only file mounts'
            done
        fi
        ;;
    '')
        for path in "$notification_seal" /run/secrets/notification_runtime_config /run/secrets/notification_runtime_approval; do
            [ ! -e "$path" ] && [ ! -L "$path" ] && no_mount_tree "$path" ||
                fail 'notification mounts forbidden without profile'
        done
        ;;
    *) fail 'invalid notification profile' ;;
esac
# Neither profile permits additional mounted application configuration or
# nested storage content.
LC_ALL=C awk -v conf="$root/config" -v storage="$root/storage/" '
    $5 == conf || index($5, conf "/") == 1 || index($5, storage) == 1 { found=1 }
    END { exit found }
' /proc/self/mountinfo || fail 'unexpected nested storage or configuration mount'

if [ "$role" = app ]; then
    [ "$(id -u):$(id -g)" = 0:0 ] || fail 'Apache parent must be container root'
    # Never bootstrap Laravel as root. The official foreground script then
    # execs Apache PID1; its request workers inherit www-data.
    setpriv --reuid=www-data --regid=www-data --init-groups -- \
        php "$root/docker/production/role-preflight.php" "$role"
else
    [ "$(id -u):$(id -g)" = 1000:33 ] || fail 'PHP role must be uid1000:gid33'
    php "$root/docker/production/role-preflight.php" "$role"
fi

if [ "$tls_profile" = direct-v1 ]; then
    # Laravel's unprivileged exact-dotenv and origin/port checks have passed.
    authority="$(sed -n 's/^APP_URL=https:\/\///p' "$dotenv")"
    host=${authority%%:*}
    case "$authority" in ''|*[!a-z0-9.:-]*) fail 'invalid HTTPS authority' ;; esac
    case "$host" in
        *[!0-9.]*) check=-checkhost; san='DNS:'; match="Hostname $host does match certificate" ;;
        *) check=-checkip; san='IP Address:'; match="IP $host does match certificate" ;;
    esac
    LC_ALL=C openssl x509 -in "$tls_chain" -noout -ext subjectAltName 2>/dev/null |
        grep -Fq "$san" || fail 'HTTPS certificate subject alternative name required'
    # Some OpenSSL versions report name mismatches in stdout rather than the
    # status; require the exact positive verification sentence as well.
    verified="$(LC_ALL=C openssl x509 -in "$tls_chain" -noout "$check" "$host" 2>/dev/null)" ||
        fail 'HTTPS certificate does not match origin'
    [ "$verified" = "$match" ] || fail 'HTTPS certificate does not match origin'
    openssl x509 -in "$tls_chain" -noout -checkend 0 >/dev/null 2>&1 ||
        fail 'HTTPS certificate expired'
    start="$(LC_ALL=C openssl x509 -in "$tls_chain" -noout -startdate 2>/dev/null)" ||
        fail 'HTTPS certificate validity unavailable'
    start_epoch="$(LC_ALL=C date -u -d "${start#notBefore=}" +%s 2>/dev/null)" ||
        fail 'HTTPS certificate validity unavailable'
    [ "$start_epoch" -le "$(date -u +%s)" ] || fail 'HTTPS certificate not yet valid'
    cert_pub="$(openssl x509 -in "$tls_chain" -noout -pubkey 2>/dev/null)" ||
        fail 'HTTPS certificate public key unavailable'
    key_pub="$(openssl pkey -in "$tls_key" -passin pass: -pubout 2>/dev/null)" ||
        fail 'HTTPS key unreadable or encrypted'
    [ -n "$cert_pub" ] && [ "$cert_pub" = "$key_pub" ] ||
        fail 'HTTPS certificate and key mismatch'
    unset cert_pub key_pub verified start start_epoch
    # Supply only validated literal origin values to Apache's configuration;
    # neither TLS file is passed to the Laravel preflight or another role.
    RCONFIG_HTTPS_AUTHORITY=$authority
    RCONFIG_HTTPS_AUTHORITY_ALT=$authority
    if [ "$RCONFIG_HTTPS_PORT" = 443 ]; then
        RCONFIG_HTTPS_AUTHORITY=$host
        RCONFIG_HTTPS_AUTHORITY_ALT="$host:443"
    fi
    export RCONFIG_HTTPS_AUTHORITY RCONFIG_HTTPS_AUTHORITY_ALT
    apache2ctl -t -D RCONFIG_DIRECT_TLS -c "Include $root/docker/production/apache-https.conf" \
        >/dev/null 2>&1 || fail 'HTTPS Apache configuration refused'
    printf '%s\n' 'PRODUCTION_HTTPS_PREFLIGHT=PASS'
    [ "$mode" != --check ] || exit 0
    exec /usr/local/bin/apache2-foreground -D RCONFIG_DIRECT_TLS -c "Include $root/docker/production/apache-https.conf"
fi

[ "$mode" != --check ] || exit 0
case "$role" in
    app) exec /usr/local/bin/apache2-foreground ;;
    horizon) exec php artisan horizon ;;
    scheduler) exec php artisan schedule:work --no-interaction ;;
esac
