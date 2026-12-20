#!/bin/sh
# Opt-in staging-only role dispatcher. This NEVER installs, migrates,
# rewrites keys, seeds storage, changes permissions or starts embedded Redis.
set -eu

fail() {
    printf 'staging role refused: %s\n' "$1" >&2
    exit 1
}

[ "$#" -ge 1 ] && [ "$#" -le 2 ] || fail 'expected role [--check|--managed-check|--managed]'
role=$1
mode=${2:-}

case "$role" in
    app|horizon|scheduler) ;;
    *) fail 'invalid role' ;;
esac
managed=false
case "$mode" in
    ''|--check) ;;
    --managed-check|--managed) managed=true ;;
    *) fail 'invalid option' ;;
esac

# Test-only path substitution: cannot be used to launch a service.
app_dir=/var/www/html/rconfig
if [ -n "${RCONFIG_STAGING_TEST_APP_DIR:-}" ]; then
    [ "$mode" = '--check' ] || fail 'test path override cannot launch services'
    app_dir=$RCONFIG_STAGING_TEST_APP_DIR
fi

env_file=$app_dir/.env
storage=$app_dir/storage
bootstrap_marker=$storage/.staging-bootstrap-complete

# Do not start when the separate, audited, one-time bootstrap has not run.
[ -f "$bootstrap_marker" ] && [ ! -L "$bootstrap_marker" ] || fail 'one-time staging bootstrap marker missing'
[ "$(cat "$bootstrap_marker")" = 'staging-bootstrap-v1' ] || fail 'invalid bootstrap marker'
[ -f "$env_file" ] && [ ! -L "$env_file" ] && [ -r "$env_file" ] || fail 'runtime .env is absent, symlinked, or unreadable'

# Require no write access by group/other, and no access at all by other.
mode_bits=$(stat -c '%a' "$env_file") || fail 'cannot inspect env mode'
[ $((0$mode_bits & 0027)) -eq 0 ] || fail 'runtime .env permissions too open'

# This launcher accepts only the provisioner's simple, single-line format.
# Reject alternative dotenv assignments, interpolation and duplicate keys.
# Never print the file or any secret on failure.
LC_ALL=C awk '
    /^$/ { next }
    /^#/ { next }
    /^[A-Z_][A-Z0-9_]*=([A-Za-z0-9_.\/:@+=-]*|"[A-Za-z0-9 _.\/:@+=-]*")$/ {
        split($0, parts, "=")
        if (seen[parts[1]]++) exit 1
        next
    }
    { exit 1 }
' "$env_file" || fail 'runtime .env is not canonical or contains duplicate settings'

# A Laravel config cache can override the reviewed dotenv contract.
[ ! -e "$app_dir/bootstrap/cache/config.php" ] && [ ! -L "$app_dir/bootstrap/cache/config.php" ] || fail 'cached Laravel configuration forbidden'
[ -z "${APP_CONFIG_CACHE+x}" ] || fail 'APP_CONFIG_CACHE override forbidden'

# Validate the *file* without sourcing an untrusted .env as shell code or
# displaying application key/password contents. An external provisioner must
# supply an independent, stable key and matching DB/Redis credentials.
require_exact_line() {
    key=${1%%=*}
    [ "$(grep -Ec "^${key}=" "$env_file")" -eq 1 ] || fail "required setting duplicate or missing: $key"
    grep -Fxq -- "$1" "$env_file" || fail "required setting invalid: $key"
}
require_pattern() {
    key=$2
    [ "$(grep -Ec "^${key}=" "$env_file")" -eq 1 ] || fail "required setting duplicate or missing: $key"
    grep -Eq -- "$1" "$env_file" || fail "invalid setting: $key"
}

require_exact_line 'APP_ENV=production'
require_exact_line 'APP_DEBUG=false'
require_exact_line 'MAIL_MAILER=log'
require_exact_line 'DB_CONNECTION=mysql'
require_exact_line 'DB_HOST=db'
require_exact_line 'DB_PORT=3306'
require_exact_line 'DB_DATABASE=rconfig_staging'
require_exact_line 'DB_USERNAME=rconfig_staging'
require_exact_line 'REDIS_HOST=redis'
require_exact_line 'REDIS_PORT=6379'
require_exact_line 'QUEUE_CONNECTION=redis'
require_exact_line 'CACHE_DRIVER=redis'
require_exact_line 'SESSION_DRIVER=redis'
if [ "$managed" = true ]; then
    require_exact_line 'RCONFIG_F02_QUEUE_ENABLED=true'
else
    require_exact_line 'RCONFIG_F02_QUEUE_ENABLED=false'
fi

# Baseline remains entirely dormant. Only the explicit managed staging
# profile requires the five strict F02 gates; all notification gates stay off.
for key in \
    RCONFIG_F02_RUNTIME_ENABLED \
    RCONFIG_F02_QUEUE_ENABLED \
    RCONFIG_F02_RECEIPT_ACCEPTANCE_ENABLED \
    RCONFIG_F02_FINALIZATION_APPROVED \
    RCONFIG_F02_TRUSTED_DELIVERY_REQUIRED \
    RCONFIG_CUSTOM_BACKUP_NOTIFICATIONS_ENABLED \
    RCONFIG_NATIVE_BACKUP_NOTIFICATIONS_ENABLED \
    RCONFIG_TELEGRAM_ENABLED \
    RCONFIG_BACKUP_EMAIL_ENABLED \
    RCONFIG_WHATSAPP_ENABLED \
    RCONFIG_WHATSAPP_POLICY_APPROVED
do
    expected=false
    if [ "$managed" = true ]; then
        case "$key" in
            RCONFIG_F02_RUNTIME_ENABLED|RCONFIG_F02_QUEUE_ENABLED|RCONFIG_F02_RECEIPT_ACCEPTANCE_ENABLED|RCONFIG_F02_FINALIZATION_APPROVED|RCONFIG_F02_TRUSTED_DELIVERY_REQUIRED)
                expected=true ;;
        esac
    fi
    if [ "$expected" = true ] || grep -q "^$key=" "$env_file"; then
        require_exact_line "$key=$expected"
    fi
    if value=$(printenv "$key"); then
        [ "$value" = "$expected" ] || fail "feature environment override forbidden: $key"
    fi
done

if [ "$managed" = true ]; then
    # Explicit, isolated synthetic profile. Approval marker is an invocation
    # fence, not proof of actual network/DB isolation or operator consent.
    intake=/run/rconfig-f02/published
    approval=/run/secrets/staging_f02_managed_approval
    [ "$(id -u)" -eq 0 ] && [ -f /.dockerenv ] || fail 'managed profile requires container root'
    require_exact_line "RCONFIG_EXTERNAL_BACKUP_INTAKE_ROOT=$intake"
    require_pattern '^RCONFIG_F02_PUBLISHER_PUBLIC_KEY=base64:[A-Za-z0-9+/]{43}=$' 'RCONFIG_F02_PUBLISHER_PUBLIC_KEY'
    require_pattern '^RCONFIG_F02_RECEIPT_HMAC_KEY=base64:[A-Za-z0-9+/]{43}=$' 'RCONFIG_F02_RECEIPT_HMAC_KEY'
    require_exact_line 'RCONFIG_F02_NATIVE_DIGEST_BINARY=/usr/local/libexec/rconfig-f02-safe-digest'
    require_exact_line 'RCONFIG_F02_MAX_DIGEST_BYTES=104857600'
    require_exact_line 'RCONFIG_F02_CATCHUP_ENABLED=false'
    require_exact_line 'RCONFIG_F02_CATCHUP_EPOCH='
    for key in RCONFIG_EXTERNAL_BACKUP_INTAKE_ROOT RCONFIG_F02_PUBLISHER_PUBLIC_KEY \
        RCONFIG_F02_RECEIPT_HMAC_KEY RCONFIG_F02_NATIVE_DIGEST_BINARY \
        RCONFIG_F02_MAX_DIGEST_BYTES RCONFIG_F02_CATCHUP_ENABLED RCONFIG_F02_CATCHUP_EPOCH \
        APP_KEY DB_PASSWORD REDIS_PASSWORD
    do
        if printenv "$key" >/dev/null; then
            fail "managed environment override forbidden: $key"
        fi
    done
    # Refuse alternate connection URLs/socket paths in file or environment.
    for key in DB_URL DATABASE_URL DB_SOCKET REDIS_URL REDIS_CACHE_URL; do
        if grep -q "^$key=" "$env_file" || printenv "$key" >/dev/null; then
            fail "managed connection override forbidden: $key"
        fi
    done

    readonly_mount() {
        LC_ALL=C awk -v target="$1" '
            $5 == target {
                count++
                if ($6 ~ /(^|,)ro(,|$)/) readonly_count++
            }
            END { exit !(count == 1 && readonly_count == 1) }
        ' /proc/self/mountinfo
    }
    no_nested_mounts() {
        LC_ALL=C awk -v target="$1/" '
            index($5, target) == 1 { found = 1 }
            END { exit found }
        ' /proc/self/mountinfo
    }

    readonly_mount / || fail 'managed container root must be read-only'
    for socket in /run/docker.sock /var/run/docker.sock; do
        [ ! -e "$socket" ] && [ ! -L "$socket" ] || fail 'managed role cannot access Docker socket'
    done
    [ "$(stat -c '%u:%g:%a' "$env_file")" = '0:33:640' ] || fail 'managed dotenv ownership/mode invalid'
    readonly_mount "$env_file" || fail 'managed dotenv must be an explicit read-only mount'
    [ -f "$approval" ] && [ ! -L "$approval" ] || fail 'managed staging approval missing'
    [ "$(stat -c '%u:%g:%a' "$approval")" = '0:0:444' ] || fail 'managed staging approval ownership/mode invalid'
    readonly_mount "$approval" || fail 'managed staging approval must be mounted read-only'
    [ "$(wc -c < "$approval")" -eq 30 ] &&
        [ "$(cat "$approval")" = 'managed-synthetic-reviewed-v1' ] || fail 'managed staging approval invalid'
    runuser -u www-data -- test -r "$env_file" || fail 'managed app identity cannot read dotenv'
    if [ "$role" = horizon ]; then
        [ -d "$intake" ] && [ ! -L "$intake" ] || fail 'managed reader intake missing'
        readonly_mount "$intake" && no_nested_mounts "$intake" || fail 'managed reader mount must be read-only without submounts'
        runuser -u www-data -- test -r "$intake" && runuser -u www-data -- test -x "$intake" ||
            fail 'managed reader cannot access intake'
        if runuser -u www-data -- test -w "$intake"; then
            fail 'managed reader can write intake'
        fi
        [ -x /usr/local/libexec/rconfig-f02-safe-digest ] || fail 'native digest helper absent'
    else
        [ ! -e "$intake" ] && [ ! -L "$intake" ] &&
            no_nested_mounts "$intake" || fail 'managed intake is worker-only'
    fi
else
    if grep -q '^RCONFIG_F02_PUBLISHER_PUBLIC_KEY=' "$env_file"; then
        require_exact_line 'RCONFIG_F02_PUBLISHER_PUBLIC_KEY='
    fi
    [ -z "${RCONFIG_F02_PUBLISHER_PUBLIC_KEY:-}" ] || fail 'publisher key override forbidden'

    # Even with the runtime disabled, on-demand preview must not read an
    # external intake directory in this synthetic-only role.
    if grep -q '^RCONFIG_EXTERNAL_BACKUP_INTAKE_ROOT=' "$env_file"; then
        require_exact_line 'RCONFIG_EXTERNAL_BACKUP_INTAKE_ROOT='
    fi
    [ -z "${RCONFIG_EXTERNAL_BACKUP_INTAKE_ROOT:-}" ] || fail 'external intake override forbidden'
fi
require_pattern '^APP_KEY=base64:[A-Za-z0-9+/]{43}=$' 'APP_KEY'
require_pattern '^DB_PASSWORD=[[:xdigit:]]{64}$' 'DB_PASSWORD'
require_pattern '^REDIS_PASSWORD=[[:xdigit:]]{64}$' 'REDIS_PASSWORD'

# Docker-supplied environment overrides win over Dotenv. Fail closed if they
# could contradict the reviewed synthetic-only role contract.
[ -z "${APP_KEY:-}" ] || fail 'APP_KEY environment override forbidden'
[ -z "${DB_PASSWORD:-}" ] || fail 'DB_PASSWORD environment override forbidden'
[ -z "${REDIS_PASSWORD:-}" ] || fail 'REDIS_PASSWORD environment override forbidden'
[ "${APP_DEBUG:-false}" = false ] || fail 'debug environment override forbidden'
[ -z "${MAIL_MAILER+x}" ] || fail 'mail transport environment override forbidden'
[ "${APP_ENV:-production}" = production ] || fail 'APP_ENV environment override forbidden'
[ "${DB_HOST:-db}" = db ] || fail 'DB_HOST environment override forbidden'
[ "${REDIS_HOST:-redis}" = redis ] || fail 'REDIS_HOST environment override forbidden'
[ "${DB_PORT:-3306}" = 3306 ] || fail 'DB_PORT environment override forbidden'
[ "${REDIS_PORT:-6379}" = 6379 ] || fail 'REDIS_PORT environment override forbidden'
[ "${DB_DATABASE:-rconfig_staging}" = rconfig_staging ] || fail 'DB_DATABASE environment override forbidden'
[ "${DB_USERNAME:-rconfig_staging}" = rconfig_staging ] || fail 'DB_USERNAME environment override forbidden'
[ "${DB_CONNECTION:-mysql}" = mysql ] || fail 'DB_CONNECTION environment override forbidden'
[ "${QUEUE_CONNECTION:-redis}" = redis ] || fail 'QUEUE_CONNECTION environment override forbidden'
[ "${CACHE_DRIVER:-redis}" = redis ] || fail 'CACHE_DRIVER environment override forbidden'
[ "${SESSION_DRIVER:-redis}" = redis ] || fail 'SESSION_DRIVER environment override forbidden'

if [ "$mode" = '--check' ]; then
    printf 'staging role preflight passed: %s (no service started)\n' "$role"
    exit 0
fi

if [ "$mode" = '--managed-check' ]; then
    printf 'managed staging role preflight passed: %s (no service started)\n' "$role"
    exit 0
fi

# This image is built with www-data as the application identity. Prevent
# launching PHP workers as root or if they cannot read their credentials.
[ "$(id -u)" -eq 0 ] || fail 'role launcher must be invoked by container root'
runuser -u www-data -- test -r "$env_file" || fail 'web/worker user cannot read runtime .env'
runuser -u www-data -- test -w "$storage" || fail 'web/worker user cannot write storage'
runuser -u www-data -- test -w "$app_dir/bootstrap/cache" || fail 'web/worker user cannot write bootstrap/cache'

cd "$app_dir" || fail 'application working directory unavailable'
case "$role" in
    # The official foreground script execs Apache after loading its envvars.
    # PHP roles require a per-container SIGTERM stop signal (not the image's
    # Apache SIGWINCH). setpriv drops identity and execs PHP without a wrapper.
    app) exec /usr/local/bin/apache2-foreground ;;
    horizon) exec setpriv --reuid=www-data --regid=www-data --init-groups -- php artisan horizon ;;
    scheduler) exec setpriv --reuid=www-data --regid=www-data --init-groups -- php artisan schedule:work --no-interaction ;;
esac
