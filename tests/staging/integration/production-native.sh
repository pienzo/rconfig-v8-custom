#!/usr/bin/env bash
# Continue only the same disposable hosted Managed/HTTPS integration.
set -Eeuo pipefail
trap 'printf "PRODUCTION_NATIVE_TEST_FAILED line=%s\n" "$LINENO" >&2' ERR
test "$GITHUB_ACTIONS" = true
test "$RUNNER_ENVIRONMENT" = github-hosted
test "$RCONFIG_APP_IMAGE" = rconfig-custom-ci:production-bootstrap
case "$RCONFIG_DB_IMAGE" in mariadb:10.11|mariadb:10.11.20-noble|rconfig-custom-ci:production-db-hardened) ;; *) exit 1 ;; esac
case "$RCONFIG_REDIS_IMAGE" in redis:7-alpine|redis:7.4.12-alpine3.22|rconfig-custom-ci:production-redis-hardened) ;; *) exit 1 ;; esac
case "${1:-}" in
    ""|--compose-only) test "$#" -le 1 ;;
    *) echo 'Unknown native integration mode' >&2; exit 1 ;;
esac
umask 077
fixture="$(mktemp -d "$RUNNER_TEMP/production-native.XXXXXXXX")"
server_pid=
cleanup() {
    if [ -n "$server_pid" ]; then
        kill "$server_pid" 2>/dev/null || true
        wait "$server_pid" 2>/dev/null || true
    fi
    rm -f -- "$fixture/connection.json" "$fixture/connection.tmp" "$fixture/baseline.json" "$fixture/combined.json"
    rmdir "$fixture"
}
trap cleanup EXIT
dc() {
    sudo env RCONFIG_APP_IMAGE="$RCONFIG_APP_IMAGE" RCONFIG_DB_IMAGE="$RCONFIG_DB_IMAGE" \
        RCONFIG_REDIS_IMAGE="$RCONFIG_REDIS_IMAGE" RCONFIG_HTTPS_BIND_IP=127.0.0.1 \
        RCONFIG_HTTPS_PORT=18443 docker compose --env-file /dev/null \
        -f compose.production.yaml -f compose.production-roles.yaml \
        --profile infra --profile roles "$@"
}
managed() { dc -f compose.production-managed.yaml -f compose.production-https.yaml "$@"; }
native() { managed -f compose.production-native.yaml "$@"; }
# Compare the entire normalized service definitions: the sole intended change
# is the Horizon network map, retaining every managed mount and role gate.
for profile in dormant managed; do
    if [ "$profile" = dormant ]; then
        dc config --format json >"$fixture/baseline.json"
        dc -f compose.production-native.yaml config --format json >"$fixture/combined.json"
    else
        managed config --format json >"$fixture/baseline.json"
        native config --format json >"$fixture/combined.json"
    fi
    python3 - "$fixture/baseline.json" "$fixture/combined.json" <<'PY'
import json
import sys
from pathlib import Path
base, combined = [json.loads(Path(p).read_text()) for p in sys.argv[1:]]
assert combined["name"] == base["name"] == "rconfig-v8-custom"
network = combined["networks"].pop("device_egress")
assert network["driver"] == "bridge" and not network.get("internal", False)
h = combined["services"]["horizon"]
assert set(h["networks"]) == {"backend", "device_egress"}
assert h["networks"].pop("device_egress")["gw_priority"] == 1
assert not h.get("ports")
assert h["user"] == "1000:33" and h["read_only"]
assert h["cap_drop"] == ["ALL"]
# Compose serializes a list-form network as null, while an explicit empty
# mapping can render as {}. Normalize only that empty endpoint representation;
# all meaningful endpoint options and all other service fields must match.
for doc in (base, combined):
    nets = doc["services"]["horizon"]["networks"]
    assert set(nets) == {"backend"}
    if nets["backend"] is None:
        nets["backend"] = {}
assert combined["networks"] == base["networks"], "network definitions changed"
assert set(combined["services"]) == set(base["services"]), "service set changed"
for name, original in base["services"].items():
    actual = combined["services"][name]
    differences = sorted(k for k in set(original) | set(actual)
                         if k not in original or k not in actual or original[k] != actual[k])
    assert not differences, f"{name}: differing fields {differences}"
PY
done
echo 'PRODUCTION_NATIVE_COMPOSE_CONTRACT=PASS'
if [ "${1:-}" = --compose-only ]; then exit 0; fi
test "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$RCONFIG_APP_IMAGE")" = "$GITHUB_SHA"
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = "true 2"
if docker network inspect rconfig-v8-custom_device_egress >/dev/null 2>&1; then
    echo 'Unexpected existing native egress network' >&2
    exit 1
fi
test "$(dc ps --status running --services | sort | paste -sd ' ' -)" = "db redis"
protected_state() {
    sudo sha256sum /etc/rconfig-v8-custom/config/.env /etc/rconfig-v8-custom/config/.env.managed \
        /etc/rconfig-v8-custom/secrets/managed_runtime_approval /var/lib/rconfig-f02/controller.json
}
before="$(protected_state)"
# Apt dependency is only for the hosted synthetic fixture; no product dependency.
if ! /usr/bin/python3 -c 'import paramiko' >/dev/null 2>&1; then
    sudo apt-get -qq update
    sudo apt-get -qq install --no-install-recommends -y python3-paramiko
fi
native up -d --no-deps --wait --wait-timeout 180 horizon
cid="$(native ps -q horizon)"
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = 'true 3'
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_device_egress)" = 'false 1'
test "$(docker network inspect -f '{{len .Containers}}' rconfig-v8-custom_ingress)" = 0
test "$(docker inspect -f '{{.State.Health.Status}} {{.HostConfig.ReadonlyRootfs}} {{.Config.User}}' "$cid")" = 'healthy true 1000:33'
test -z "$(docker port "$cid")"
test "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/run/rconfig-f02/published"}}{{.Source}} {{.RW}}{{end}}{{end}}' "$cid")" = '/var/lib/rconfig-f02/published false'
gateway="$(docker network inspect -f '{{(index .IPAM.Config 0).Gateway}}' rconfig-v8-custom_device_egress)"
source="$(docker inspect -f '{{(index .NetworkSettings.Networks "rconfig-v8-custom_device_egress").IPAddress}}' "$cid")"
docker exec "$cid" php -r '
$gateway = strtoupper(bin2hex(strrev(inet_pton($argv[1]))));
foreach (file("/proc/net/route") as $line) {
    $fields = preg_split("/\s+/", trim($line));
    if (($fields[1] ?? "") === "00000000" && ($fields[2] ?? "") === $gateway) { exit(0); }
}
exit(1);
' "$gateway"
echo 'PRODUCTION_NATIVE_WORKER_ROUTE=PASS'
php_code="$(tail -n +2 tests/staging/integration/production-native.php)"
worker() { docker exec -i --user 1000:33 "$cid" php -r "$php_code" -- "$@"; }
ledger="$(worker ledger)"
test "${#ledger}" = 64
/usr/bin/python3 tests/staging/integration/production-native-ssh.py "$gateway" "$source" "$fixture" &
server_pid=$!
for ((i=0;i<60;i++)); do
    if test -f "$fixture/connection.json"; then break; fi
    kill -0 "$server_pid"
    sleep 1
done
test -f "$fixture/connection.json"
batch="$(worker seed <"$fixture/connection.json")"
[[ "$batch" =~ ^[0-9a-f-]{36}$ ]]
rm -- "$fixture/connection.json"
for ((i=0;i<75;i++)); do
    status=0
    worker verify "$batch" || status=$?
    if [ "$status" = 0 ]; then break; fi
    test "$status" = 10
    sleep 2
done
test "$status" = 0
wait "$server_pid"
server_pid=
test "$(worker ledger)" = "$ledger"
test "$(protected_state)" = "$before"
echo 'PRODUCTION_NATIVE_MANAGED_HISTORY_UNCHANGED=PASS'
native stop horizon
test "$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}' "$cid")" = 'exited 0 false'
test "$(docker network inspect -f '{{len .Containers}}' rconfig-v8-custom_device_egress)" = 0
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = 'true 2'
echo 'PRODUCTION_NATIVE_INTEGRATION=PASS'
