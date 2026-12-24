#!/bin/sh
# A completed install is verified, not migrated or reseeded.
set -eu
root=/var/www/html/rconfig
cd "$root"
[ "${RCONFIG_PORTABLE_CONFIG:-}" = portable-v1 ] &&
    [ "${RCONFIG_PRODUCTION_BOOTSTRAP:-}" = production-first-install-v1 ] &&
    [ "${RCONFIG_PRODUCTION_BOOTSTRAP_APPROVAL:-}" = operator-reviewed-v1 ] &&
    [ "$(id -u):$(id -g)" = 1000:33 ] || exit 1
marker="$root/storage/.production-bootstrap-complete"
if [ -e "$marker" ] || [ -L "$marker" ]; then
    unset RCONFIG_PRODUCTION_BOOTSTRAP RCONFIG_PRODUCTION_BOOTSTRAP_APPROVAL
    export RCONFIG_PRODUCTION_RUNTIME=dormant-v1
    exec php "$root/docker/production/role-preflight.php" scheduler
fi
exec php "$root/docker/production/bootstrap.php" --apply
