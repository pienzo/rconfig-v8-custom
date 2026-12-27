#!/usr/bin/env bash
# Disposable hosted-runner integration only. Never invoke on an operator VM.
set -euo pipefail
test "${GITHUB_ACTIONS:-}" = true
test "${RUNNER_ENVIRONMENT:-}" = github-hosted
test "${RCONFIG_APP_IMAGE:-}" = rconfig-custom-ci:production-bootstrap
case "${RCONFIG_DB_IMAGE:-}" in mariadb:10.11|mariadb:10.11.20-noble|rconfig-custom-ci:production-db-hardened) ;; *) exit 1 ;; esac
case "${RCONFIG_REDIS_IMAGE:-}" in redis:7-alpine|redis:7.4.12-alpine3.22|rconfig-custom-ci:production-redis-hardened) ;; *) exit 1 ;; esac
test -z "$(docker ps -aq --filter label=com.docker.compose.project=rconfig-v8-custom)"
if docker network inspect rconfig-v8-custom_backend >/dev/null 2>&1; then
    echo "Unexpected existing candidate network" >&2
    exit 1
fi
for volume in db_data redis_data storage; do
    if docker volume inspect "rconfig-v8-custom_$volume" >/dev/null 2>&1; then
        echo "Unexpected existing candidate volume" >&2
        exit 1
    fi
done
sudo test ! -e /etc/rconfig-v8-custom
sudo test ! -L /etc/rconfig-v8-custom
test "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$RCONFIG_APP_IMAGE")" = "$GITHUB_SHA"

compose() {
    sudo env RCONFIG_APP_IMAGE="$RCONFIG_APP_IMAGE" RCONFIG_DB_IMAGE="$RCONFIG_DB_IMAGE" \
        RCONFIG_REDIS_IMAGE="$RCONFIG_REDIS_IMAGE" docker compose --env-file /dev/null \
        -f compose.production.yaml -f compose.production-bootstrap.yaml \
        --profile infra --profile bootstrap "$@"
}
run_bootstrap() {
    compose run --rm --no-deps -T "$@"
}
refuse() {
    local expected="$1"
    shift
    local output status=0
    output="$(run_bootstrap "$@" 2>&1)" || status=$?
    test "$status" -ne 0
    grep -Fq -- "$expected" <<<"$output"
    echo "Expected refusal: $expected"
}

# The hosted runner is disposable. Retain all state until the runner expires
# (no destructive cleanup, even on failure). No host credentials are used.
sudo /usr/bin/python3 -B docker/production/provision.py --check \
    --app-url https://rconfig.example.invalid:18443 --timezone Europe/Rome
sudo /usr/bin/python3 -B docker/production/provision.py --create \
    --app-url https://rconfig.example.invalid:18443 --timezone Europe/Rome
test "$(sudo cat /etc/rconfig-v8-custom/provisioned-v1)" = production-config-v1
# The two exact local hardened images are built on this disposable runner.
# Require their source/role labels rather than pulling from a registry.
case "$RCONFIG_DB_IMAGE" in
    rconfig-custom-ci:production-db-hardened)
        test "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$RCONFIG_DB_IMAGE")" = "$GITHUB_SHA"
        test "$(docker image inspect -f '{{index .Config.Labels "org.rconfig.custom.infrastructure-role"}}' "$RCONFIG_DB_IMAGE")" = db
        ;;
    *) docker pull "$RCONFIG_DB_IMAGE" ;;
esac
case "$RCONFIG_REDIS_IMAGE" in
    rconfig-custom-ci:production-redis-hardened)
        test "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$RCONFIG_REDIS_IMAGE")" = "$GITHUB_SHA"
        test "$(docker image inspect -f '{{index .Config.Labels "org.rconfig.custom.infrastructure-role"}}' "$RCONFIG_REDIS_IMAGE")" = redis
        ;;
    *) docker pull "$RCONFIG_REDIS_IMAGE" ;;
esac
# Reuse this exact source-built image and local database/Redis images. The
# archive is disposable and stays on this runner (no upload or publication).
bundle_path="$RUNNER_TEMP/rconfig-offline-candidate"
app_id="$(docker image inspect -f '{{.Id}}' "$RCONFIG_APP_IMAGE")"
db_id="$(docker image inspect -f '{{.Id}}' "$RCONFIG_DB_IMAGE")"
redis_id="$(docker image inspect -f '{{.Id}}' "$RCONFIG_REDIS_IMAGE")"
python3 -B docker/production/bundle.py export --source "$PWD" --revision "$GITHUB_SHA" \
    --app-id "$app_id" --db-id "$db_id" --redis-id "$redis_id" --bundle "$bundle_path"
sums_id="$(sha256sum "$bundle_path/SHA256SUMS" | cut -d ' ' -f1)"
python3 -B "$bundle_path/bundle.py" verify --bundle "$bundle_path" --expected-sums-sha256 "$sums_id"
# Remove only the new candidate aliases in the disposable runner. The three
# original image tags and their accepted contents must remain untouched.
for role in app db redis; do
    tag="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["images"][sys.argv[2]]["tag"])' "$bundle_path/manifest.json" "$role")"
    docker image rm "$tag"
    if docker image inspect "$tag" >/dev/null 2>&1; then exit 1; fi
done
python3 -B "$bundle_path/bundle.py" load --bundle "$bundle_path" --expected-sums-sha256 "$sums_id"
test "$(docker image inspect -f '{{.Id}}' "$RCONFIG_APP_IMAGE")" = "$app_id"
test "$(docker image inspect -f '{{.Id}}' "$RCONFIG_DB_IMAGE")" = "$db_id"
test "$(docker image inspect -f '{{.Id}}' "$RCONFIG_REDIS_IMAGE")" = "$redis_id"
# The generated env is nonsecret and must map every role to its loaded alias.
sudo env -u RCONFIG_APP_IMAGE -u RCONFIG_DB_IMAGE -u RCONFIG_REDIS_IMAGE \
    docker compose --env-file "$bundle_path/images.env" -f compose.production.yaml \
    -f compose.production-roles.yaml --profile infra --profile roles config --format json |
    python3 -c '
import json, sys
c = json.load(sys.stdin)
m = json.load(open(sys.argv[1]))["images"]
for service, role in (("app","app"),("horizon","app"),("scheduler","app"),("db","db"),("redis","redis")):
    assert c["services"][service]["image"] == m[role]["tag"]
    assert c["services"][service]["pull_policy"] == "never"
print("CANDIDATE_COMPOSE_IMAGE_REFS=PASS")
' "$bundle_path/manifest.json"
compose config --format json | python3 -c '
import json, sys
c = json.load(sys.stdin)
assert c["name"] == "rconfig-v8-custom"
assert set(c["services"]) == {"db", "redis", "bootstrap"}
assert c["networks"]["backend"]["internal"] is True
b = c["services"]["bootstrap"]
assert b["user"] == "1000:33" and b["read_only"]
assert b["cap_drop"] == ["ALL"]
assert b["command"] == ["--check"]
assert b["pull_policy"] == "never" and b["restart"] == "no"
for service in c["services"].values():
    assert not service.get("ports")
    assert set(service["networks"]) == {"backend"}
assert {s["source"] for s in b["secrets"]} == {"admin_password"}
print("PRODUCTION_BOOTSTRAP_COMPOSE_CONTRACT=PASS")
'
compose up -d --wait --wait-timeout 180 db redis
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = "true 2"

# Seed the named storage normally before testing the dormant role fence.
# Explicit --check never starts a role; real preflight must refuse without
# the first-install attempt/completion pair.
run_bootstrap bootstrap | grep -Fx 'PRODUCTION_BOOTSTRAP_PREFLIGHT (NO MIGRATIONS OR ACCOUNT CHANGES)'
for role in app horizon scheduler; do
    status=0
    output="$(sudo env RCONFIG_APP_IMAGE="$RCONFIG_APP_IMAGE" RCONFIG_DB_IMAGE="$RCONFIG_DB_IMAGE" \
        RCONFIG_REDIS_IMAGE="$RCONFIG_REDIS_IMAGE" docker compose --env-file /dev/null \
        -f compose.production.yaml -f compose.production-bootstrap.yaml -f compose.production-roles.yaml \
        --profile infra --profile bootstrap --profile roles run --rm --no-deps -T "$role" "$role" --check 2>&1)" || status=$?
    test "$status" -ne 0
    grep -Fq 'completed production bootstrap required' <<<"$output"
    echo "PRODUCTION_PREBOOTSTRAP_ROLE_REFUSED=PASS ($role)"
done

# Actual image preflight and rejection of a forbidden ambient override and
# an unapproved migration. A second fresh check proves no tables were created.
run_bootstrap bootstrap | grep -Fx 'PRODUCTION_BOOTSTRAP_PREFLIGHT (NO MIGRATIONS OR ACCOUNT CHANGES)'
refuse 'explicit operator approval required' bootstrap --apply
refuse 'ambient configuration override' \
    -e APP_DEBUG=true -e RCONFIG_PRODUCTION_BOOTSTRAP_APPROVAL=operator-reviewed-v1 bootstrap --apply
run_bootstrap bootstrap | grep -Fx 'PRODUCTION_BOOTSTRAP_PREFLIGHT (NO MIGRATIONS OR ACCOUNT CHANGES)'

run_bootstrap -e RCONFIG_PRODUCTION_BOOTSTRAP_APPROVAL=operator-reviewed-v1 bootstrap --apply |
    grep -Fx 'PRODUCTION_BOOTSTRAP_OK (NO APPLICATION ROLES STARTED)'
refuse 'previous bootstrap attempt exists; recovery required' \
    -e RCONFIG_PRODUCTION_BOOTSTRAP_APPROVAL=operator-reviewed-v1 bootstrap --apply
refuse 'previous bootstrap attempt exists; recovery required' bootstrap

# Independent database/credential/marker verification in a one-shot container.
# No HTTP or worker processes and no secret values in stdout.
run_bootstrap --entrypoint php bootstrap -r '
require "vendor/autoload.php";
Illuminate\Support\Env::disablePutenv();
$app = require "bootstrap/app.php";
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
$p = App\Services\Staging\BootstrapProfile::Production;
$state = new App\Services\Staging\StagingBootstrapStateService($p);
$password = trim(file_get_contents($p->adminFile()));
if (!$state->hasCompleteMigrationLedger() || !$state->isSealed($password)
    || (new App\Services\Staging\SealDefaultAdminService($p))->ready()
    || file_get_contents(storage_path($p->completionMarker())) !== $p->completionContent()
    || (fileperms(storage_path($p->attemptDirectory())) & 0777) !== 0700
    || !$p->foreignMarkersAbsent(storage_path())) {
    exit(1);
}
echo "PRODUCTION_ADMIN_LEDGER_AND_MARKERS=PASS\n";
'
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = "true 2"
test "$(compose ps --status running --services | sort | paste -sd ' ' -)" = "db redis"
echo "PRODUCTION_FIRST_INSTALL_INTEGRATION=PASS"
