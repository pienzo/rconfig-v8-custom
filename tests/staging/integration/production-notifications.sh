#!/usr/bin/env bash
# Synthetic hosted fixture only. No external provider sends.
set -Eeuo pipefail
trap 'printf "PRODUCTION_NOTIFICATION_TEST_FAILED line=%s\n" "$LINENO" >&2' ERR
test "$GITHUB_ACTIONS" = true
test "$RUNNER_ENVIRONMENT" = github-hosted
test "$RCONFIG_APP_IMAGE" = rconfig-custom-ci:production-bootstrap
case "$RCONFIG_DB_IMAGE" in mariadb:10.11|mariadb:10.11.20-noble|rconfig-custom-ci:production-db-hardened) ;; *) exit 1 ;; esac
case "$RCONFIG_REDIS_IMAGE" in redis:7-alpine|redis:7.4.12-alpine3.22|rconfig-custom-ci:production-redis-hardened) ;; *) exit 1 ;; esac
dc() {
    sudo env RCONFIG_APP_IMAGE="$RCONFIG_APP_IMAGE" RCONFIG_DB_IMAGE="$RCONFIG_DB_IMAGE" \
        RCONFIG_REDIS_IMAGE="$RCONFIG_REDIS_IMAGE" RCONFIG_HTTPS_BIND_IP=127.0.0.1 \
        RCONFIG_HTTPS_PORT=18443 docker compose --env-file /dev/null \
        -f compose.production.yaml -f compose.production-roles.yaml \
        -f compose.production-managed.yaml -f compose.production-https.yaml \
        -f compose.production-native.yaml -f compose.production-presence.yaml \
        --profile infra --profile roles "$@"
}
notifications() { dc -f compose.production-notifications.yaml "$@"; }
test "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$RCONFIG_APP_IMAGE")" = "$GITHUB_SHA"
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = "true 2"
test "$(dc ps --status running --services | sort | paste -sd ' ' -)" = "db redis"
base=/etc/rconfig-v8-custom
data=/var/lib/rconfig-f02
target="$base/secrets/notification_runtime_config"
approval="$base/secrets/notification_runtime_approval"
input="$base/ci-managed-tools/notification-ci.json"
for path in "$target" "$approval" "$input" "$base/ci-managed-tools/notifications.py"; do
    sudo test ! -e "$path"
    sudo test ! -L "$path"
done
sudo install -o root -g root -m 0644 docker/production/notifications.py "$base/ci-managed-tools/notifications.py"
# Full profile validates all source/channel settings without dispatching anything.
fixture() {
    sudo python3 - "$input" "$1" <<'PY'
import json, os, sys
from datetime import datetime, timezone, timedelta
path, mode = sys.argv[1:]
floor = (datetime.now(timezone.utc) + timedelta(seconds=30 if mode == "email" else 600)).strftime("%Y-%m-%d %H:%M:%S")
if mode == "past":
    floor = "2000-01-01 00:00:00"
settings = {
    "custom-backup-notifications": {"enabled": True, "local_presence_enabled": True,
        "local_presence_from_utc": floor, "local_presence_events_email": "presence.present"},
    "rconfig-backup-email": {"enabled": True, "host": "127.0.0.1", "port": 2465,
        "mode": "smtps", "username": "synthetic", "password": "synthetic-only",
        "from": "source@example.invalid", "recipient": "sink@example.invalid"},
}
if mode == "full":
    settings["custom-backup-notifications"].update(
        f02_from_utc=floor, local_presence_events_telegram="presence.present,presence.absent,presence.error",
        local_presence_events_whatsapp="presence.present,presence.absent,presence.error")
    settings["rconfig-native-backup-notifications"] = {"enabled": True, "from_utc": floor}
    settings["rconfig-telegram"] = {"enabled": True, "bot_token": "123456:" + "A"*40, "chat_id": "-123456789"}
    settings["rconfig-whatsapp"] = {"enabled": True, "policy_approved": True,
        "presence_policy_approved": True, "from_utc": floor, "access_token": "A"*40,
        "phone_number_id": "123456789", "recipient": "39000000000",
        **{"template_"+suffix: "synthetic_"+suffix for suffix in
            ("success", "failed", "presence_present", "presence_absent", "presence_error")},
        **{"body_fields_"+suffix: "device.name,backup.status" for suffix in
            ("success", "failed", "presence_present", "presence_absent", "presence_error")}}
fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
with os.fdopen(fd, "w") as stream:
    json.dump({"version": 1, "settings": settings}, stream)
PY
}
prepare() {
    sudo python3 -E -s -B "$base/ci-managed-tools/notifications.py" "$1" --managed --input "$input"
}
fixture past
if prepare --check; then exit 1; fi
sudo rm -- "$input"
fixture full
prepare --check
prepare --approve
for role in app horizon scheduler; do
    notifications run --rm --no-deps -T "$role" "$role" --check
done
# Missing explicit profile and tampered profile both fail closed.
if notifications run --rm --no-deps -T -e RCONFIG_PRODUCTION_NOTIFICATIONS= horizon horizon --check; then exit 1; fi
sudo chmod 0600 "$target"
if notifications run --rm --no-deps -T horizon horizon --check; then exit 1; fi
sudo chmod 0440 "$target"
echo 'PRODUCTION_NOTIFICATION_FULL_PROVIDER_PREFLIGHT=PASS'
# These files are disposable synthetic CI inputs only. Never do this to a
# live installation without draining and archiving the approved profile.
sudo rm -- "$input" "$target" "$approval"
fixture email
prepare --approve
# Real isolated worker attempts only a closed loopback SMTP port. Neither
# Telegram nor WhatsApp nor native/Managed outcomes can dispatch.
sudo mv -- "$data/controller.json" "$base/ci-managed-tools/controller.before-notifications.json"
notifications up -d --no-deps --force-recreate --wait --wait-timeout 180 app horizon scheduler
cid="$(notifications ps -q horizon)"
app="$(notifications ps -q app)"
full="$(docker inspect -f '{{.Id}}' "$cid")"
image="$(docker inspect -f '{{.Image}}' "$cid")"
sudo python3 -E -s -B "$base/ci-managed-tools/managed.py" --pin-reader --container-id "$full" --image-id "$image"
php_code="$(tail -n +2 tests/staging/integration/production-notifications.php)"
probe() { docker exec --user 1000:33 "$app" php -r "$php_code" -- "$@"; }
probe seed
for ((i=0;i<180;i++)); do
    status=0
    probe verify || status=$?
    if [ "$status" = 0 ]; then break; fi
    test "$status" = 10
    sleep 2
done
test "$status" = 0
notifications stop scheduler
for ((i=0;i<45;i++)); do
    status=0
    probe drain || status=$?
    if [ "$status" = 0 ]; then break; fi
    test "$status" = 10
    sleep 2
done
test "$status" = 0
notifications stop horizon app
for role in app horizon scheduler; do
    test "$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}' "$(notifications ps -a -q "$role")")" = 'exited 0 false'
done
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = 'true 2'
# Restart the identical approved roles (no profile replacement or lost pin).
notifications start app horizon scheduler
notifications up -d --no-deps --wait --wait-timeout 180 app horizon scheduler
test "$(notifications ps -q horizon)" = "$cid"
# Invoke only the unchanged reconciler; closed-loopback outcome must not retry.
docker exec --user 1000:33 "$app" php -r '
require "vendor/autoload.php";
$app = require "bootstrap/app.php";
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
app(App\Services\Notifications\LocalPresenceNotificationReconciler::class)->enqueue();
'
probe drain
notifications stop scheduler horizon app
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = 'true 2'
echo 'PRODUCTION_NOTIFICATION_RESTART=PASS'
echo 'PRODUCTION_NOTIFICATION_INTEGRATION=PASS'
