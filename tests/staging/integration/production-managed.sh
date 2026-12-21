#!/usr/bin/env bash
# Continue only the same disposable hosted production role integration.
set -euo pipefail
test "$GITHUB_ACTIONS" = true
test "$RUNNER_ENVIRONMENT" = github-hosted
test "$RCONFIG_APP_IMAGE" = rconfig-custom-ci:production-bootstrap
test "$RCONFIG_DB_IMAGE" = mariadb:10.11
test "$RCONFIG_REDIS_IMAGE" = redis:7-alpine
test "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$RCONFIG_APP_IMAGE")" = "$GITHUB_SHA"
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = "true 2"

base=/etc/rconfig-v8-custom
data=/var/lib/rconfig-f02
tools=/usr/local/lib/rconfig-f02
fixture=/opt/rconfig-managed-ci
for path in "$data" "$tools" "$fixture" "$base/config/.env.managed" "$base/secrets/managed_runtime_approval"; do
    sudo test ! -e "$path"
    sudo test ! -L "$path"
done

dc() {
    sudo env RCONFIG_APP_IMAGE="$RCONFIG_APP_IMAGE" RCONFIG_DB_IMAGE="$RCONFIG_DB_IMAGE" \
        RCONFIG_REDIS_IMAGE="$RCONFIG_REDIS_IMAGE" docker compose --env-file /dev/null \
        -f compose.production.yaml -f compose.production-roles.yaml \
        --profile infra --profile roles "$@"
}
managed() {
    dc -f compose.production-managed.yaml "$@"
}
host() {
    sudo /usr/bin/python3 -E -s -B "$fixture/managed.py" "$@"
}
refuse() {
    local expected="$1"
    shift
    local output status=0
    output="$("$@" 2>&1)" || status=$?
    test "$status" -ne 0
    if ! grep -Fq -- "$expected" <<<"$output"; then
        echo "Expected refusal not observed: $expected" >&2
        # The host command only emits fixed-stage, redacted failure labels.
        # Do not echo arbitrary Compose/container output.
        grep -E '^production managed operation refused stage=[a-zA-Z0-9 ]+; inspect any partial private state
}
test "$(dc ps --status running --services | sort | paste -sd ' ' -)" = "db redis"
refuse 'managed approval must be mounted read-only' dc run --rm --no-deps -T \
    -e RCONFIG_PRODUCTION_RUNTIME=managed-v1 horizon horizon --check

# ONLY synthetic host prerequisite evidence for testing the application bridge.
# The hosted runner does not have approved dedicated XFS or real sender
# identities. Do not execute the installer, set quotas, start sshd or install
# systemd units here. Positive host commissioning is covered on the test VM.
sudo install -d -o root -g root -m 0755 "$fixture" "$tools" "$data"
sudo install -o root -g root -m 0644 docker/production/{managed.py,provision.py} "$fixture/"
sudo install -o root -g root -m 0644 tools/f02/publisher/{controller.py,issue_grant.py,publish.py} "$tools/"
# Use a regular private fixture file instead of reopening sudo's stdin
# through /dev/stdin (which can vary with sudo's PTY/pipe handling).
write_fixture() {
    local target="$1" mode="$2" tmp
    tmp="$(mktemp "$RUNNER_TEMP/managed-fixture.XXXXXXXX")"
    chmod 0600 "$tmp"
    cat > "$tmp"
    test -s "$tmp"
    sudo install -o root -g root -m "$mode" "$tmp" "$target"
    sudo cmp -s "$tmp" "$target"
    rm -- "$tmp"
}
printf 'managed-host-tools-v1\n' | write_fixture "$tools/installed-v1" 0400
refuse 'stage=offline commissioning markers' host --check-config
printf 'offline-managed-host-v1\n' | write_fixture "$data/commissioned-v1" 0400
printf 'offline-layout-validated\n' | write_fixture "$data/provisioned-v1" 0400
printf '%s\n' '{"version":1,"publisher_uid":2102,"publisher_gid":2102,"devices":[{"device":1,"uploader_uid":2101,"reader_gid":33}]}' |
    write_fixture "$data/device-bindings.json" 0600
sudo sh -ec 'umask 077; openssl genpkey -algorithm ED25519 -out "$1"' sh "$data/publisher.pem"
sudo chown 2102:2102 "$data/publisher.pem"
sudo chmod 0600 "$data/publisher.pem"
sudo install -d -o root -g 33 -m 0750 "$data/published"
echo "PRODUCTION_MANAGED_SYNTHETIC_HOST_FIXTURE (NOT XFS OR SENDER ACCEPTANCE)"

original="$(sudo sha256sum "$base/config/.env")"
host --check-config
sudo test ! -e "$base/config/.env.managed"
sudo test ! -e "$base/secrets/managed_runtime_approval"
host --prepare-config
test "$original" = "$(sudo sha256sum "$base/config/.env")"
test "$(sudo stat -c '%u:%g:%a' "$base/config/.env.managed")" = 0:33:640
test "$(sudo stat -c '%u:%g:%a' "$base/secrets/managed_runtime_approval")" = 0:0:444
prepared="$(sudo sha256sum "$base/config/.env.managed")"
refuse 'production managed operation refused' host --prepare-config
test "$prepared" = "$(sudo sha256sum "$base/config/.env.managed")"
unset original prepared

managed config --format json | python3 -c '
import json,sys
c=json.load(sys.stdin)
assert c["name"]=="rconfig-v8-custom" and c["networks"]["backend"]["internal"]
assert set(c["services"])=={"db","redis","app","horizon","scheduler"}
for name in ("app","horizon","scheduler"):
    r=c["services"][name]
    assert r["read_only"] and r["cap_drop"]==["ALL"] and not r.get("ports")
    assert set(r["networks"])=={"backend"} and r["environment"]=={"RCONFIG_PRODUCTION_RUNTIME":"managed-v1"}
    m={x["target"]:x for x in r["volumes"]}
    expected={"/var/www/html/rconfig/.env","/run/secrets/managed_runtime_approval","/var/www/html/rconfig/storage"}
    if name=="horizon": expected.add("/run/rconfig-f02/published")
    assert set(m)==expected
    for target,source in (("/var/www/html/rconfig/.env","/etc/rconfig-v8-custom/config/.env.managed"),("/run/secrets/managed_runtime_approval","/etc/rconfig-v8-custom/secrets/managed_runtime_approval")):
        assert m[target]["source"]==source and m[target]["read_only"] and not m[target]["bind"]["create_host_path"]
    assert m["/var/www/html/rconfig/storage"]["volume"]["nocopy"]
    if name=="horizon":
        i=m["/run/rconfig-f02/published"]
        assert i["source"]=="/var/lib/rconfig-f02/published" and i["read_only"] and not i["bind"]["create_host_path"]
print("PRODUCTION_MANAGED_COMPOSE_CONTRACT=PASS")
'

# Approval is tied to exact dotenv bytes; the disposable negative fixture is
# restored before any role launch. No protected values are printed.
sudo cp -p "$base/secrets/managed_runtime_approval" "$fixture/approval.copy"
printf 'invalid\n' | sudo tee "$base/secrets/managed_runtime_approval" >/dev/null
refuse 'managed approval fingerprint mismatch' managed run --rm --no-deps -T horizon horizon --check
sudo cp -p "$fixture/approval.copy" "$base/secrets/managed_runtime_approval"
refuse 'ambient configuration override' managed run --rm --no-deps -T \
    -e RCONFIG_F02_CATCHUP_ENABLED=true horizon horizon --check

cat > "$RUNNER_TEMP/managed-negative.yaml" <<'YAML'
services:
  horizon:
    volumes:
      - type: bind
        source: /var/lib/rconfig-f02/published
        target: /run/rconfig-f02/published
        read_only: false
        bind:
          create_host_path: false
  app:
    volumes:
      - type: bind
        source: /var/lib/rconfig-f02/published
        target: /run/rconfig-f02/published
        read_only: true
        bind:
          create_host_path: false
YAML
refuse 'managed reader intake must be mounted read-only' managed -f "$RUNNER_TEMP/managed-negative.yaml" \
    run --rm --no-deps -T horizon horizon --check
refuse 'managed intake is worker-only' managed -f "$RUNNER_TEMP/managed-negative.yaml" \
    run --rm --no-deps -T app app --check

# Compare the real DB admin, ledger, APP_KEY, and existing bootstrap marker
# across profile transition and recreation. Never print the fingerprint.
fingerprint_code='
require "vendor/autoload.php";
Illuminate\Support\Env::disablePutenv();
$app=require "bootstrap/app.php";
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
$db=Illuminate\Support\Facades\DB::class;
$m=$db::table("migrations")->orderBy("migration")->pluck("migration")->all();
$u=$db::table("users")->orderBy("id")->get(["id","email","password"])->all();
$s=stat(storage_path(".production-bootstrap-complete"));
echo hash("sha256",serialize([$m,$u,config("app.key"),$s["dev"],$s["ino"]]));
'
before="$(dc run --rm --no-deps -T --entrypoint php horizon -r "$fingerprint_code")"
test "$(printf '%s' "$before" | wc -c)" = 64
for role in app horizon scheduler; do
    managed run --rm --no-deps -T "$role" "$role" --check |
        grep -Fx "PRODUCTION_ROLE_PREFLIGHT=PASS ($role)"
done
managed up -d --wait --wait-timeout 180 app horizon scheduler
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = "true 5"
id="$(docker inspect -f '{{.Id}}' "$(managed ps -q horizon)")"
app="$(docker inspect -f '{{.Id}}' "$(managed ps -q app)")"
image="$(docker image inspect -f '{{.Id}}' "$RCONFIG_APP_IMAGE")"
for role in app horizon scheduler; do
    cid="$(managed ps -q "$role")"
    test "$(docker inspect -f '{{.Image}} {{.State.Health.Status}} {{.HostConfig.ReadonlyRootfs}}' "$cid")" = "$image healthy true"
    echo "PRODUCTION_MANAGED_ROLE_HEALTHY=PASS ($role)"
done
docker exec --user 1000:33 "$id" sh -ec 'test -r /run/rconfig-f02/published; test ! -w /run/rconfig-f02/published'
test "$before" = "$(docker exec --user 1000:33 "$id" php -r "$fingerprint_code")"
refuse 'production managed operation refused' host --check-reader --container-id "$app" --image-id "$image"
host --check-reader --container-id "$id" --image-id "$image"
sudo test ! -e "$data/controller.json"
host --pin-reader --container-id "$id" --image-id "$image"
test "$(sudo stat -c '%u:%g:%a' "$data/controller.json")" = 0:0:600
refuse 'production managed operation refused' host --pin-reader --container-id "$id" --image-id "$image"
sudo test ! -e "$data/timer-enabled"
sudo test ! -e "$data/automation.json"

# Real scheduler tick and queue drain before stopping/recreating roles.
sid="$(managed ps -q scheduler)"
for ((i=0;i<45;i++)); do
    if docker logs "$sid" 2>&1 | grep -Eq 'No scheduled commands are ready to run|Running \['; then break; fi
    sleep 2
done
test "$i" -lt 45
managed stop scheduler
docker exec --user 1000:33 "$id" php -r '
require "vendor/autoload.php";
Illuminate\Support\Env::disablePutenv();
$app=require "bootstrap/app.php";
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
foreach(config("horizon.environments.production",[]) as $s)
    foreach($s["queue"] as $q)
        if((int) Illuminate\Support\Facades\Queue::connection($s["connection"])->size($q)!==0) exit(1);
'
managed stop horizon app
for role in app horizon scheduler; do
    test "$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}' "$(managed ps -a -q "$role")")" = 'exited 0 false'
done
managed up -d --no-deps --force-recreate --wait --wait-timeout 180 horizon
new="$(docker inspect -f '{{.Id}}' "$(managed ps -q horizon)")"
test "$new" != "$id"
test "$before" = "$(docker exec --user 1000:33 "$new" php -r "$fingerprint_code")"
unset before
# Old pin cannot silently follow the replacement, even with the same image.
sudo /usr/bin/python3 -E -s -B - "$tools" "$data" "$id" <<'PY'
import json, pathlib, sys
sys.path.insert(0,sys.argv[1])
import controller
from publish import Refused
config=json.loads((pathlib.Path(sys.argv[2])/"controller.json").read_text())
assert config["container_id"]==sys.argv[3]
try:
    controller.DockerReader(sys.argv[2],config).validate()
except Refused:
    print("PRODUCTION_MANAGED_STALE_PIN_REFUSED=PASS")
else:
    raise SystemExit(1)
PY
refuse 'production managed operation refused' host --pin-reader --container-id "$new" --image-id "$image"
managed stop horizon
test "$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}' "$new")" = 'exited 0 false'
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = "true 2"
echo 'PRODUCTION_MANAGED_INTEGRATION=PASS (SYNTHETIC HOST FIXTURE)'
 <<<"$output" >&2 || true
        return 1
    fi
    echo "Expected refusal: $expected"
}
test "$(dc ps --status running --services | sort | paste -sd ' ' -)" = "db redis"
refuse 'managed approval must be mounted read-only' dc run --rm --no-deps -T \
    -e RCONFIG_PRODUCTION_RUNTIME=managed-v1 horizon horizon --check

# ONLY synthetic host prerequisite evidence for testing the application bridge.
# The hosted runner does not have approved dedicated XFS or real sender
# identities. Do not execute the installer, set quotas, start sshd or install
# systemd units here. Positive host commissioning is covered on the test VM.
sudo install -d -o root -g root -m 0755 "$fixture" "$tools" "$data"
sudo install -o root -g root -m 0644 docker/production/{managed.py,provision.py} "$fixture/"
sudo install -o root -g root -m 0644 tools/f02/publisher/{controller.py,issue_grant.py,publish.py} "$tools/"
# Use a regular private fixture file instead of reopening sudo's stdin
# through /dev/stdin (which can vary with sudo's PTY/pipe handling).
write_fixture() {
    local target="$1" mode="$2" tmp
    tmp="$(mktemp "$RUNNER_TEMP/managed-fixture.XXXXXXXX")"
    chmod 0600 "$tmp"
    cat > "$tmp"
    test -s "$tmp"
    sudo install -o root -g root -m "$mode" "$tmp" "$target"
    sudo cmp -s "$tmp" "$target"
    rm -- "$tmp"
}
printf 'managed-host-tools-v1\n' | write_fixture "$tools/installed-v1" 0400
refuse 'stage=offline commissioning markers' host --check-config
printf 'offline-managed-host-v1\n' | write_fixture "$data/commissioned-v1" 0400
printf 'offline-layout-validated\n' | write_fixture "$data/provisioned-v1" 0400
printf '%s\n' '{"version":1,"publisher_uid":2102,"publisher_gid":2102,"devices":[{"device":1,"uploader_uid":2101,"reader_gid":33}]}' |
    write_fixture "$data/device-bindings.json" 0600
sudo sh -ec 'umask 077; openssl genpkey -algorithm ED25519 -out "$1"' sh "$data/publisher.pem"
sudo chown 2102:2102 "$data/publisher.pem"
sudo chmod 0600 "$data/publisher.pem"
sudo install -d -o root -g 33 -m 0750 "$data/published"
echo "PRODUCTION_MANAGED_SYNTHETIC_HOST_FIXTURE (NOT XFS OR SENDER ACCEPTANCE)"

original="$(sudo sha256sum "$base/config/.env")"
host --check-config
sudo test ! -e "$base/config/.env.managed"
sudo test ! -e "$base/secrets/managed_runtime_approval"
host --prepare-config
test "$original" = "$(sudo sha256sum "$base/config/.env")"
test "$(sudo stat -c '%u:%g:%a' "$base/config/.env.managed")" = 0:33:640
test "$(sudo stat -c '%u:%g:%a' "$base/secrets/managed_runtime_approval")" = 0:0:444
prepared="$(sudo sha256sum "$base/config/.env.managed")"
refuse 'production managed operation refused' host --prepare-config
test "$prepared" = "$(sudo sha256sum "$base/config/.env.managed")"
unset original prepared

managed config --format json | python3 -c '
import json,sys
c=json.load(sys.stdin)
assert c["name"]=="rconfig-v8-custom" and c["networks"]["backend"]["internal"]
assert set(c["services"])=={"db","redis","app","horizon","scheduler"}
for name in ("app","horizon","scheduler"):
    r=c["services"][name]
    assert r["read_only"] and r["cap_drop"]==["ALL"] and not r.get("ports")
    assert set(r["networks"])=={"backend"} and r["environment"]=={"RCONFIG_PRODUCTION_RUNTIME":"managed-v1"}
    m={x["target"]:x for x in r["volumes"]}
    expected={"/var/www/html/rconfig/.env","/run/secrets/managed_runtime_approval","/var/www/html/rconfig/storage"}
    if name=="horizon": expected.add("/run/rconfig-f02/published")
    assert set(m)==expected
    for target,source in (("/var/www/html/rconfig/.env","/etc/rconfig-v8-custom/config/.env.managed"),("/run/secrets/managed_runtime_approval","/etc/rconfig-v8-custom/secrets/managed_runtime_approval")):
        assert m[target]["source"]==source and m[target]["read_only"] and not m[target]["bind"]["create_host_path"]
    assert m["/var/www/html/rconfig/storage"]["volume"]["nocopy"]
    if name=="horizon":
        i=m["/run/rconfig-f02/published"]
        assert i["source"]=="/var/lib/rconfig-f02/published" and i["read_only"] and not i["bind"]["create_host_path"]
print("PRODUCTION_MANAGED_COMPOSE_CONTRACT=PASS")
'

# Approval is tied to exact dotenv bytes; the disposable negative fixture is
# restored before any role launch. No protected values are printed.
sudo cp -p "$base/secrets/managed_runtime_approval" "$fixture/approval.copy"
printf 'invalid\n' | sudo tee "$base/secrets/managed_runtime_approval" >/dev/null
refuse 'managed approval fingerprint mismatch' managed run --rm --no-deps -T horizon horizon --check
sudo cp -p "$fixture/approval.copy" "$base/secrets/managed_runtime_approval"
refuse 'ambient configuration override' managed run --rm --no-deps -T \
    -e RCONFIG_F02_CATCHUP_ENABLED=true horizon horizon --check

cat > "$RUNNER_TEMP/managed-negative.yaml" <<'YAML'
services:
  horizon:
    volumes:
      - type: bind
        source: /var/lib/rconfig-f02/published
        target: /run/rconfig-f02/published
        read_only: false
        bind:
          create_host_path: false
  app:
    volumes:
      - type: bind
        source: /var/lib/rconfig-f02/published
        target: /run/rconfig-f02/published
        read_only: true
        bind:
          create_host_path: false
YAML
refuse 'managed reader intake must be mounted read-only' managed -f "$RUNNER_TEMP/managed-negative.yaml" \
    run --rm --no-deps -T horizon horizon --check
refuse 'managed intake is worker-only' managed -f "$RUNNER_TEMP/managed-negative.yaml" \
    run --rm --no-deps -T app app --check

# Compare the real DB admin, ledger, APP_KEY, and existing bootstrap marker
# across profile transition and recreation. Never print the fingerprint.
fingerprint_code='
require "vendor/autoload.php";
Illuminate\Support\Env::disablePutenv();
$app=require "bootstrap/app.php";
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
$db=Illuminate\Support\Facades\DB::class;
$m=$db::table("migrations")->orderBy("migration")->pluck("migration")->all();
$u=$db::table("users")->orderBy("id")->get(["id","email","password"])->all();
$s=stat(storage_path(".production-bootstrap-complete"));
echo hash("sha256",serialize([$m,$u,config("app.key"),$s["dev"],$s["ino"]]));
'
before="$(dc run --rm --no-deps -T --entrypoint php horizon -r "$fingerprint_code")"
test "$(printf '%s' "$before" | wc -c)" = 64
for role in app horizon scheduler; do
    managed run --rm --no-deps -T "$role" "$role" --check |
        grep -Fx "PRODUCTION_ROLE_PREFLIGHT=PASS ($role)"
done
managed up -d --wait --wait-timeout 180 app horizon scheduler
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = "true 5"
id="$(docker inspect -f '{{.Id}}' "$(managed ps -q horizon)")"
app="$(docker inspect -f '{{.Id}}' "$(managed ps -q app)")"
image="$(docker image inspect -f '{{.Id}}' "$RCONFIG_APP_IMAGE")"
for role in app horizon scheduler; do
    cid="$(managed ps -q "$role")"
    test "$(docker inspect -f '{{.Image}} {{.State.Health.Status}} {{.HostConfig.ReadonlyRootfs}}' "$cid")" = "$image healthy true"
    echo "PRODUCTION_MANAGED_ROLE_HEALTHY=PASS ($role)"
done
docker exec --user 1000:33 "$id" sh -ec 'test -r /run/rconfig-f02/published; test ! -w /run/rconfig-f02/published'
test "$before" = "$(docker exec --user 1000:33 "$id" php -r "$fingerprint_code")"
refuse 'production managed operation refused' host --check-reader --container-id "$app" --image-id "$image"
host --check-reader --container-id "$id" --image-id "$image"
sudo test ! -e "$data/controller.json"
host --pin-reader --container-id "$id" --image-id "$image"
test "$(sudo stat -c '%u:%g:%a' "$data/controller.json")" = 0:0:600
refuse 'production managed operation refused' host --pin-reader --container-id "$id" --image-id "$image"
sudo test ! -e "$data/timer-enabled"
sudo test ! -e "$data/automation.json"

# Real scheduler tick and queue drain before stopping/recreating roles.
sid="$(managed ps -q scheduler)"
for ((i=0;i<45;i++)); do
    if docker logs "$sid" 2>&1 | grep -Eq 'No scheduled commands are ready to run|Running \['; then break; fi
    sleep 2
done
test "$i" -lt 45
managed stop scheduler
docker exec --user 1000:33 "$id" php -r '
require "vendor/autoload.php";
Illuminate\Support\Env::disablePutenv();
$app=require "bootstrap/app.php";
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
foreach(config("horizon.environments.production",[]) as $s)
    foreach($s["queue"] as $q)
        if((int) Illuminate\Support\Facades\Queue::connection($s["connection"])->size($q)!==0) exit(1);
'
managed stop horizon app
for role in app horizon scheduler; do
    test "$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}' "$(managed ps -a -q "$role")")" = 'exited 0 false'
done
managed up -d --no-deps --force-recreate --wait --wait-timeout 180 horizon
new="$(docker inspect -f '{{.Id}}' "$(managed ps -q horizon)")"
test "$new" != "$id"
test "$before" = "$(docker exec --user 1000:33 "$new" php -r "$fingerprint_code")"
unset before
# Old pin cannot silently follow the replacement, even with the same image.
sudo /usr/bin/python3 -E -s -B - "$tools" "$data" "$id" <<'PY'
import json, pathlib, sys
sys.path.insert(0,sys.argv[1])
import controller
from publish import Refused
config=json.loads((pathlib.Path(sys.argv[2])/"controller.json").read_text())
assert config["container_id"]==sys.argv[3]
try:
    controller.DockerReader(sys.argv[2],config).validate()
except Refused:
    print("PRODUCTION_MANAGED_STALE_PIN_REFUSED=PASS")
else:
    raise SystemExit(1)
PY
refuse 'production managed operation refused' host --pin-reader --container-id "$new" --image-id "$image"
managed stop horizon
test "$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}' "$new")" = 'exited 0 false'
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = "true 2"
echo 'PRODUCTION_MANAGED_INTEGRATION=PASS (SYNTHETIC HOST FIXTURE)'
