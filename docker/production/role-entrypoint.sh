#!/bin/sh
# Dormant production profile only. No installer, rekey, migrate, repair or
# external backup/provider activation. No caller-supplied path substitutions.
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
[ "${IS_DOCKER:-}" = true ] && [ -f /.dockerenv ] &&
    [ "${RCONFIG_PRODUCTION_RUNTIME:-}" = dormant-v1 ] || fail 'explicit production runtime profile required'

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
mount_mode "$root/.env" ro || fail 'protected dotenv must be an explicit read-only mount'
mount_mode "$root/storage" rw || fail 'persistent storage mount required'
mount_mode "$root/bootstrap/cache" rw || fail 'writable bootstrap cache mount required'
LC_ALL=C awk '$1 == "NoNewPrivs:" && $2 == 1 { ok=1 } END { exit !ok }' /proc/self/status ||
    fail 'no-new-privileges required'

for path in /run/docker.sock /var/run/docker.sock \
    /run/secrets/admin_password /run/secrets/staging_admin_password \
    /run/rconfig-f02/published /mnt/f02-synthetic; do
    [ ! -e "$path" ] && [ ! -L "$path" ] || fail 'forbidden privileged, bootstrap or external-intake path'
done
# This dormant profile never accepts separately mounted configuration or
# nested storage content. Future Managed/Presence profiles must explicitly
# validate their reviewed read-only mounts.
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

[ "$mode" != --check ] || exit 0
case "$role" in
    app) exec /usr/local/bin/apache2-foreground ;;
    horizon) exec php artisan horizon ;;
    scheduler) exec php artisan schedule:work --no-interaction ;;
esac
