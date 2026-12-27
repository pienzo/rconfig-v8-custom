#!/usr/bin/env bash
# Continue only the disposable hosted first-install/Managed/native fixture.
set -Eeuo pipefail
trap 'printf "PRODUCTION_PRESENCE_TEST_FAILED line=%s\n" "$LINENO" >&2' ERR
test "$GITHUB_ACTIONS" = true
test "$RUNNER_ENVIRONMENT" = github-hosted
test "$RCONFIG_APP_IMAGE" = rconfig-custom-ci:production-bootstrap
case "$RCONFIG_DB_IMAGE" in mariadb:10.11|mariadb:10.11.20-noble|rconfig-custom-ci:production-db-hardened) ;; *) exit 1 ;; esac
case "$RCONFIG_REDIS_IMAGE" in redis:7-alpine|redis:7.4.12-alpine3.22|rconfig-custom-ci:production-redis-hardened) ;; *) exit 1 ;; esac
case "$#:${1:-}" in
    0:|1:--compose-only) ;;
    *) exit 1 ;;
esac
dc() {
    sudo env RCONFIG_APP_IMAGE="$RCONFIG_APP_IMAGE" RCONFIG_DB_IMAGE="$RCONFIG_DB_IMAGE" \
        RCONFIG_REDIS_IMAGE="$RCONFIG_REDIS_IMAGE" RCONFIG_HTTPS_BIND_IP=127.0.0.1 \
        RCONFIG_HTTPS_PORT=18443 docker compose --env-file /dev/null \
        -f compose.production.yaml -f compose.production-roles.yaml \
        --profile infra --profile roles "$@"
}
combined() { dc -f compose.production-managed.yaml -f compose.production-https.yaml -f compose.production-native.yaml "$@"; }
presence() { combined -f compose.production-presence.yaml "$@"; }
# Compare full service definitions before enabling each overlay combination.
for profile in dormant combined; do
    if [ "$profile" = dormant ]; then cmd=dc; else cmd=combined; fi
    python3 - <( "$cmd" config --format json ) <( "$cmd" -f compose.production-presence.yaml config --format json ) <<'PY'
import json, sys
base, actual = [json.load(open(p)) for p in sys.argv[1:]]
assert base["name"] == actual["name"] and base["networks"] == actual["networks"]
assert base["volumes"] == actual["volumes"]
assert set(base["services"]) == set(actual["services"])
for name, service in actual["services"].items():
    if name in ("app", "horizon", "scheduler"):
        assert service["environment"].pop("RCONFIG_PRODUCTION_PRESENCE") == "local-presence-v1"
        expected = {"/run/secrets/presence_runtime_approval":
                    "/etc/rconfig-v8-custom/secrets/presence_runtime_approval"}
        if name == "horizon":
            expected["/run/rconfig-local-presence"] = "/var/lib/rconfig-local-presence"
        binds = {m["target"]: m for m in service["volumes"] if m["target"] in expected}
        assert set(binds) == set(expected)
        for target, m in binds.items():
            assert m["type"] == "bind" and m["source"] == expected[target]
            assert m["read_only"] is True and m["bind"]["create_host_path"] is False
        service["volumes"] = [m for m in service["volumes"] if m["target"] not in expected]
    for spec in (service, base["services"][name]):
        if "volumes" in spec:
            spec["volumes"].sort(key=lambda m: m["target"])
    assert service == base["services"][name], name
PY
done
echo 'PRODUCTION_PRESENCE_COMPOSE_CONTRACT=PASS'
if [ "${1:-}" = --compose-only ]; then exit 0; fi
test "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$RCONFIG_APP_IMAGE")" = "$GITHUB_SHA"
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = "true 2"
test "$(dc ps --status running --services | sort | paste -sd ' ' -)" = "db redis"
base=/etc/rconfig-v8-custom
data=/var/lib/rconfig-f02
source=/var/lib/rconfig-local-presence
approval="$base/secrets/presence_runtime_approval"
for path in "$source" "$approval" "$base/ci-managed-tools/controller.before-presence.json"; do
    sudo test ! -e "$path"
    sudo test ! -L "$path"
done
sudo test ! -e "$data/timer-enabled"
sudo test ! -e "$data/automation.json"
sudo install -d -o root -g 33 -m 0750 "$source" "$source/positive" "$source/negative"
umask 077
fixture="$(mktemp "$RUNNER_TEMP/presence-fixture.XXXXXXXX")"
printf 'synthetic local configuration\n' >"$fixture"
sudo install -o root -g 33 -m 0440 "$fixture" "$source/positive/backup_ci.cfg"
printf 'invalid\n' >"$fixture"
sudo install -o root -g root -m 0444 "$fixture" "$approval"
refuse() {
    local expected="$1" status=0 output
    shift
    output="$("$@" 2>&1)" || status=$?
    test "$status" -ne 0
    grep -Fq "$expected" <<<"$output"
    echo "Expected refusal: $expected"
}
refuse 'presence approval or gate mismatch' presence run --rm --no-deps -T horizon horizon --check
printf 'local-presence-production-v1\n' >"$fixture"
sudo install -o root -g root -m 0444 "$fixture" "$approval"
rm -- "$fixture"
refuse 'presence mount forbidden without profile' presence run --rm --no-deps -T \
    -e RCONFIG_PRODUCTION_PRESENCE= horizon horizon --check
refuse 'presence approval must be a protected read-only mount' combined run --rm --no-deps -T \
    -e RCONFIG_PRODUCTION_PRESENCE=local-presence-v1 horizon horizon --check
cat > "$RUNNER_TEMP/presence-negative.yaml" <<'YAML'
services:
  horizon:
    volumes:
      - type: bind
        source: /var/lib/rconfig-local-presence
        target: /run/rconfig-local-presence
        read_only: false
        bind:
          create_host_path: false
  app:
    volumes:
      - type: bind
        source: /var/lib/rconfig-local-presence
        target: /run/rconfig-local-presence
        read_only: true
        bind:
          create_host_path: false
YAML
refuse 'presence source must be worker-readable and read-only' presence -f "$RUNNER_TEMP/presence-negative.yaml" \
    run --rm --no-deps -T horizon horizon --check
refuse 'presence source is worker-only' presence -f "$RUNNER_TEMP/presence-negative.yaml" \
    run --rm --no-deps -T app app --check
dc -f compose.production-presence.yaml run --rm --no-deps -T horizon horizon --check

# Previous hosted test deliberately left a stale pin; preserve it rather than
# overwrite. No running old worker, timer, real sender or pending grant.
sudo mv -- "$data/controller.json" "$base/ci-managed-tools/controller.before-presence.json"
presence up -d --no-deps --force-recreate --wait --wait-timeout 180 app horizon scheduler
cid="$(presence ps -q horizon)"
app="$(presence ps -q app)"
test "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/run/rconfig-local-presence"}}{{.Source}} {{.RW}}{{end}}{{end}}' "$cid")" = "$source false"
test "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/run/rconfig-f02/published"}}{{.Source}} {{.RW}}{{end}}{{end}}' "$cid")" = '/var/lib/rconfig-f02/published false'
full="$(docker inspect -f '{{.Id}}' "$cid")"
image="$(docker inspect -f '{{.Image}}' "$cid")"
sudo /usr/bin/python3 -E -s -B "$base/ci-managed-tools/managed.py" --check-reader --container-id "$full" --image-id "$image"
sudo /usr/bin/python3 -E -s -B "$base/ci-managed-tools/managed.py" --pin-reader --container-id "$full" --image-id "$image"
echo 'PRODUCTION_PRESENCE_MANAGED_PIN=PASS'
php_code="$(tail -n +2 tests/staging/integration/production-presence.php)"
probe() { docker exec --user 1000:33 "$app" php -r "$php_code" -- "$@"; }
ledger="$(probe ledger)"
test "${#ledger}" = 64
hash="$(sudo sha256sum "$source/positive/backup_ci.cfg")"
probe seed
for ((i=0;i<180;i++)); do
    status=0
    probe verify || status=$?
    if [ "$status" = 0 ]; then break; fi
    test "$status" = 10
    sleep 2
done
test "$status" = 0
presence stop scheduler
for ((i=0;i<45;i++)); do
    status=0
    probe drain || status=$?
    if [ "$status" = 0 ]; then break; fi
    test "$status" = 10
    sleep 2
done
test "$status" = 0
test "$(probe ledger)" = "$ledger"
test "$(sudo sha256sum "$source/positive/backup_ci.cfg")" = "$hash"
echo 'PRODUCTION_PRESENCE_UNRELATED_HISTORY_AND_SOURCE_UNCHANGED=PASS'
presence stop horizon app
for role in app horizon scheduler; do
    test "$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}' "$(presence ps -a -q "$role")")" = 'exited 0 false'
done
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = 'true 2'
echo 'PRODUCTION_PRESENCE_INTEGRATION=PASS'
