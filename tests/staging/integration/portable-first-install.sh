#!/usr/bin/env bash
# Disposable GitHub-hosted CI only. No user data or host setup.
set -euo pipefail
test "${GITHUB_ACTIONS:-}" = true
test "${RUNNER_ENVIRONMENT:-}" = github-hosted
[[ "${GITHUB_RUN_ID:-}" =~ ^[0-9]+$ ]]
[[ "${GITHUB_RUN_ATTEMPT:-}" =~ ^[0-9]+$ ]]
project="rconfig-portable-ci-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
export RCONFIG_PORTABLE_LAB_APPROVAL=loopback-only-v1
export RCONFIG_HTTPS_PORT=28443
export RCONFIG_TIMEZONE=Europe/Rome
origin="https://127.0.0.1:$RCONFIG_HTTPS_PORT"
storage_mode=${RCONFIG_TEST_STORAGE:-named}
test "$storage_mode" = named || test "$storage_mode" = bind
base_overlay=()
app_args=()
managed_args=()
storage_preference=named_volume
web_resolve=()
dc() { docker compose --env-file /dev/null -p "$project" -f compose.portable.yaml "${base_overlay[@]}" "$@"; }
nc() { dc -f compose.portable-native.yaml "$@"; }
for kind in container volume network; do
    test -z "$(docker "$kind" ls -q --filter "label=com.docker.compose.project=$project")"
done
test -z "$(ss -H -ltn 'sport = :28443')"
for image in "$RCONFIG_APP_IMAGE" "$RCONFIG_INIT_IMAGE" "$RCONFIG_DB_IMAGE" "$RCONFIG_REDIS_IMAGE"; do
    docker image inspect "$image" >/dev/null
done
fixture="$(mktemp -d)"
chmod 700 "$fixture"
mkdir -m 0755 "$fixture/presence-source"
presence_source="$fixture/presence-source"
if [ "$storage_mode" = bind ]; then
    export RCONFIG_PORTABLE_APP_STORAGE="$fixture/application-data"
    export RCONFIG_PORTABLE_MANAGED_STORAGE="$fixture/managed-data"
    sudo install -d -o root -g root -m 0755 "$RCONFIG_PORTABLE_APP_STORAGE" "$RCONFIG_PORTABLE_MANAGED_STORAGE"
    app_args=(--app-storage "$RCONFIG_PORTABLE_APP_STORAGE")
    managed_args=(--managed-storage "$RCONFIG_PORTABLE_MANAGED_STORAGE")
    base_overlay=(-f compose.portable-app-storage.yaml)
    storage_preference=existing_directory
    # The second real install covers operator-trusted TLS as well as writable
    # bind-backed storage. No public CA, DNS service or real key is used.
    export RCONFIG_PORTABLE_LAB_APPROVAL=trusted-tls-v1
    export RCONFIG_PORTABLE_TLS_SOURCE="$fixture/tls-input"
    export RCONFIG_PORTABLE_TLS_ORIGIN="https://rconfig-ci.example.invalid:$RCONFIG_HTTPS_PORT"
    export RCONFIG_HTTPS_BIND_IP=127.0.0.1
    origin="$RCONFIG_PORTABLE_TLS_ORIGIN"
    web_resolve=(--resolve "rconfig-ci.example.invalid:$RCONFIG_HTTPS_PORT:127.0.0.1")
    umask 077
    openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj '/CN=Disposable CI CA' \
        -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign' \
        -keyout "$fixture/ca.key" -out "$fixture/ca.pem" >/dev/null 2>&1
    openssl req -newkey rsa:2048 -nodes -subj '/CN=rconfig-ci.example.invalid' \
        -keyout "$fixture/server.key" -out "$fixture/server.csr" >/dev/null 2>&1
    printf '%s\n' 'basicConstraints=critical,CA:FALSE' 'extendedKeyUsage=serverAuth' \
        'subjectAltName=DNS:rconfig-ci.example.invalid' >"$fixture/extensions"
    openssl x509 -req -in "$fixture/server.csr" -CA "$fixture/ca.pem" -CAkey "$fixture/ca.key" \
        -CAcreateserial -days 2 -extfile "$fixture/extensions" -out "$fixture/server.pem" >/dev/null 2>&1
    sudo install -d -o root -g root -m 0700 "$RCONFIG_PORTABLE_TLS_SOURCE"
    sudo install -o root -g root -m 0444 "$fixture/ca.pem" "$RCONFIG_PORTABLE_TLS_SOURCE/ca.pem"
    sudo install -o root -g root -m 0444 "$fixture/server.pem" "$RCONFIG_PORTABLE_TLS_SOURCE/fullchain.pem"
    sudo install -o root -g root -m 0400 "$fixture/server.key" "$RCONFIG_PORTABLE_TLS_SOURCE/privkey.pem"
    rm -- "$fixture/server.key"
    base_overlay+=(-f compose.portable-trusted-tls.yaml)
    python3 -B docker/production/portable_storage.py --project "$project" "${app_args[@]}" "${managed_args[@]}" --check | grep -Fx 'PORTABLE_STORAGE_PREFLIGHT=PASS (no changes)'
    # Strong negative evidence: no bind target can alias a different root.
    if python3 -B docker/production/portable_storage.py --project "$project" "${app_args[@]}" --managed-storage "$RCONFIG_PORTABLE_APP_STORAGE" --check; then exit 1; fi
fi
mkdir -m 0755 "$presence_source/positive" "$presence_source/negative"
printf 'synthetic local configuration\n' >"$presence_source/positive/backup_ci.cfg"
chmod 0644 "$presence_source/positive/backup_ci.cfg"
pc() { RCONFIG_PRESENCE_SOURCE="$presence_source" RCONFIG_PORTABLE_PRESENCE_APPROVAL=presence-loopback-v1 dc -f compose.portable-presence.yaml "$@"; }
cleanup() {
    pc down --volumes --timeout 120 >/dev/null 2>&1 || true
    nc down --volumes --timeout 120 >/dev/null 2>&1 || true
    if [ "$storage_mode" = bind ]; then
        # Disposable CI fixture only, no deletion of operator-supplied paths.
        test "$RCONFIG_PORTABLE_APP_STORAGE" = "$fixture/application-data"
        test "$RCONFIG_PORTABLE_MANAGED_STORAGE" = "$fixture/managed-data"
        sudo rm -rf -- "$fixture"
    else
        rm -rf -- "$fixture"
    fi
}
trap cleanup EXIT
dc config --format json >"$fixture/compose.json"
python3 - "$fixture/compose.json" "$storage_mode" <<'PY'
import json,sys,os
cfg=json.load(open(sys.argv[1]))
s=cfg["services"]
expected = {"type":"none","o":"bind","device":os.environ["RCONFIG_PORTABLE_APP_STORAGE"]} if sys.argv[2]=="bind" else {}
assert (cfg["volumes"]["storage"].get("driver_opts") or {})==expected
assert all(not v.get("driver_opts") for k,v in cfg["volumes"].items() if k!="storage")
assert set(s)=={"init","db","redis","bootstrap","app","horizon","scheduler"}
assert s["init"]["network_mode"]=="none"
assert not s["init"].get("ports")
for name, service in s.items():
    assert not service.get("privileged")
    assert service.get("pull_policy")=="never"
    for volume in service.get("volumes",[]):
        assert "docker.sock" not in str(volume)
        if volume["type"]=="bind":
            assert (name=="redis" and volume["source"].endswith("/docker/staging/redis-init.sh")) or (
                sys.argv[2]=="bind" and name=="init" and volume["source"]==os.environ["RCONFIG_PORTABLE_TLS_SOURCE"]
                and volume["target"]=="/run/rconfig-init/tls-input"
                and volume["bind"]["create_host_path"] is False)
            assert volume.get("read_only") is True
    if name!="app":
        assert not service.get("ports")
    if name in {"app","horizon","scheduler"}:
        assert "admin_auth" not in [v.get("source") for v in service["volumes"]]
        assert service["depends_on"]["bootstrap"]["condition"]=="service_completed_successfully"
assert len(s["app"]["ports"])==1 and s["app"]["ports"][0]["host_ip"]=="127.0.0.1"
print("PORTABLE_COMPOSE_CONTRACT=PASS")
PY
start() {
    dc up -d --wait --wait-timeout 300
    for role in app horizon scheduler db redis; do
        cid="$(dc ps -q "$role")"
        test "$(docker inspect -f '{{.State.Health.Status}}' "$cid")" = healthy
    done
    for role in init bootstrap; do
        cid="$(dc ps -aq "$role")"
        test "$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}}' "$cid")" = "exited 0"
    done
}
fingerprints() {
    dc run --rm --no-deps -T --entrypoint sha256sum init \
        /run/rconfig-init/config/.env /run/rconfig-init/db/mariadb_root_password \
        /run/rconfig-init/db/mariadb_app_password /run/rconfig-init/redis/redis.conf \
        /run/rconfig-init/admin/admin_password /run/rconfig-init/tls/rconfig_https_chain \
        /run/rconfig-init/tls/rconfig_https_key
}
dbfingerprint() {
    dc exec -T horizon php -r '
    require "vendor/autoload.php";
    Illuminate\Support\Env::disablePutenv();
    $a=require "bootstrap/app.php";
    $a->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
    $db=Illuminate\Support\Facades\DB::class;
    echo hash("sha256",json_encode([$db::table("migrations")->orderBy("id")->get(),$db::table("users")->orderBy("id")->get(["id","email","password"])])), PHP_EOL;'
}
start
dc logs --no-color init | grep -q 'PORTABLE_INIT=CREATED'
dc logs --no-color bootstrap | grep -q 'PRODUCTION_BOOTSTRAP_OK'
before="$(fingerprints)"
db_before="$(dbfingerprint)"
umask 077
dc exec -T app cat /run/secrets/rconfig_https_chain >"$fixture/served.pem"
if [ "$storage_mode" = bind ]; then
    cmp "$fixture/served.pem" "$fixture/server.pem"
    cp "$fixture/ca.pem" "$fixture/cert.pem"
    if curl --noproxy '*' --cacert "$fixture/cert.pem" --max-time 10 -sS -o /dev/null "https://127.0.0.1:$RCONFIG_HTTPS_PORT/login" 2>/dev/null; then exit 1; fi
    if dc run --rm --no-deps -T -e RCONFIG_PORTABLE_TLS_ORIGIN="https://wrong.example.invalid:$RCONFIG_HTTPS_PORT" init; then exit 1; fi
    test "$before" = "$(fingerprints)"
    echo 'PORTABLE_TRUSTED_TLS_IDENTITY_AND_REFUSAL=PASS'
else
    cp "$fixture/served.pem" "$fixture/cert.pem"
fi
dc run --rm --no-deps -T --entrypoint cat bootstrap /run/secrets/admin_password >"$fixture/password"
web() { curl --noproxy '*' "${web_resolve[@]}" --cacert "$fixture/cert.pem" --max-time 10 -sS "$@"; }
test "$(web -c "$fixture/cookies" -o "$fixture/login.html" -w '%{http_code}' "$origin/login")" = 200
python3 - "$fixture/login.html" "$fixture/password" <<'PY' | \
    web -b "$fixture/cookies" -c "$fixture/cookies" -H 'Content-Type: application/x-www-form-urlencoded' \
        -H "Origin: $origin" -e "$origin/login" --data-binary @- -o /dev/null -w '%{http_code} %{redirect_url}' "$origin/login" >"$fixture/redirect"
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode
import sys
class Parser(HTMLParser):
    token=None
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=="meta" and a.get("name")=="csrf-token":
            self.token=a.get("content")
p=Parser()
p.feed(Path(sys.argv[1]).read_text())
assert p.token
print(urlencode({"_token":p.token,"username":"rconfig-admin@example.invalid","password":Path(sys.argv[2]).read_text().strip()}),end="")
PY
test "$(cat "$fixture/redirect")" = "302 $origin/dashboard"
test "$(web -b "$fixture/cookies" -o /dev/null -w '%{http_code}' "$origin/dashboard")" = 200
echo "PORTABLE_AUTHENTICATED_DASHBOARD=PASS"
if [ "$storage_mode" = bind ]; then
    echo 'PORTABLE_TRUSTED_TLS_AUTHENTICATION=PASS'
    # Renew the reviewed certificate at the same origin. The serving app is
    # offline during replacement; DB, Redis, worker and scheduler stay running.
    openssl req -newkey rsa:2048 -nodes -subj '/CN=rconfig-ci.example.invalid' \
        -keyout "$fixture/renew.key" -out "$fixture/renew.csr" >/dev/null 2>&1
    openssl x509 -req -in "$fixture/renew.csr" -CA "$fixture/ca.pem" -CAkey "$fixture/ca.key" \
        -CAcreateserial -days 2 -extfile "$fixture/extensions" -out "$fixture/renew.pem" >/dev/null 2>&1
    rm -- "$fixture/ca.key"
    app_id="$(dc ps -q app)"
    others="$(dc ps -q db redis horizon scheduler | sort)"
    # A new key with the old certificate must refuse without changing secrets.
    sudo install -o root -g root -m 0400 "$fixture/renew.key" "$RCONFIG_PORTABLE_TLS_SOURCE/privkey.pem"
    if dc run --rm --no-deps -T init --check-tls-rotation; then exit 1; fi
    test "$before" = "$(fingerprints)"
    sudo install -o root -g root -m 0444 "$fixture/renew.pem" "$RCONFIG_PORTABLE_TLS_SOURCE/fullchain.pem"
    rm -- "$fixture/renew.key"
    dc run --rm --no-deps -T init --check-tls-rotation | grep -Fx 'PORTABLE_TLS_ROTATION=READY'
    if dc run --rm --no-deps -T init; then exit 1; fi
    test "$before" = "$(fingerprints)"
    dc stop -t 120 app
    test "$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}}' "$app_id")" = 'exited 0'
    if dc run --rm --no-deps -T init --rotate-tls; then exit 1; fi
    test "$before" = "$(fingerprints)"
    dc run --rm --no-deps -T -e RCONFIG_PORTABLE_TLS_ROTATION_APPROVAL=offline-rotate-v1 init --rotate-tls |
        grep -Fx 'PORTABLE_TLS_ROTATION=ROTATED'
    renewed="$(fingerprints)"
    test "$renewed" != "$before"
    test "$(printf '%s\n' "$renewed" | grep -v /tls/)" = "$(printf '%s\n' "$before" | grep -v /tls/)"
    dc run --rm --no-deps -T -e RCONFIG_PORTABLE_TLS_ROTATION_APPROVAL=offline-rotate-v1 init --rotate-tls |
        grep -Fx 'PORTABLE_TLS_ROTATION=EXISTING'
    test "$renewed" = "$(fingerprints)"
    dc run --rm --no-deps -T init | grep -Fx 'PORTABLE_INIT=EXISTING'
    dc up -d --no-deps --wait --wait-timeout 180 app
    test "$(dc ps -q app)" = "$app_id"
    test "$(dc ps -q db redis horizon scheduler | sort)" = "$others"
    test "$db_before" = "$(dbfingerprint)"
    dc exec -T app cat /run/secrets/rconfig_https_chain >"$fixture/served-renewed.pem"
    cmp "$fixture/served-renewed.pem" "$fixture/renew.pem"
    # Check the certificate actually presented on the wire, not just its mount.
    openssl s_client -connect "127.0.0.1:$RCONFIG_HTTPS_PORT" -servername rconfig-ci.example.invalid \
        -CAfile "$fixture/ca.pem" -verify_hostname rconfig-ci.example.invalid -verify_return_error \
        </dev/null 2>/dev/null | openssl x509 -out "$fixture/wire-renewed.pem"
    cmp "$fixture/wire-renewed.pem" "$fixture/renew.pem"
    test "$(web -b "$fixture/cookies" -o /dev/null -w '%{http_code}' "$origin/dashboard")" = 200
    before="$renewed"
    echo 'PORTABLE_TRUSTED_TLS_RENEWAL=PASS'
fi
# The wizard uses the same real authenticated HTTPS session as the dashboard.
test "$(web -H 'Accept: application/json' -o /dev/null -w '%{http_code}' "$origin/api/settings/portable-setup")" = 401
test "$(web -b "$fixture/cookies" -c "$fixture/cookies" -o "$fixture/setup.html" -w '%{http_code}' "$origin/settings/portable-setup")" = 200
python3 - "$fixture/setup.html" "$fixture/setup-headers" <<'PYCSRF'
from html.parser import HTMLParser
from pathlib import Path
import sys
class Parser(HTMLParser):
    token=None
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=="meta" and a.get("name")=="csrf-token":
            self.token=a.get("content")
p=Parser()
p.feed(Path(sys.argv[1]).read_text())
assert p.token and p.token.isalnum()
Path(sys.argv[2]).write_text("X-CSRF-TOKEN: "+p.token+"\nAccept: application/json\nContent-Type: application/json\n")
PYCSRF
test "$(web -b "$fixture/cookies" -H "Origin: $origin" -e "$origin/settings/portable-setup" -H 'Accept: application/json' -o "$fixture/resources.json" -w '%{http_code}' "$origin/api/settings/portable-setup")" = 200
test "$(web -b "$fixture/cookies" -H "Origin: $origin" -e "$origin/settings/portable-setup" -H @"$fixture/setup-headers" -d '{"devices":12,"backups_per_device_per_day":1,"average_backup_kib":256,"retention_days":90,"storage":"named_volume","backup_modes":["native","local_presence","managed_sftp"],"notification_channels":["email","telegram","whatsapp"]}' -o "$fixture/commissioning-plan.json" -w '%{http_code}' "$origin/api/settings/portable-setup/plan")" = 200
python3 - "$fixture/resources.json" "$fixture/commissioning-plan.json" <<'PYPLAN'
import json,sys
resources,plan=(json.load(open(name)) for name in sys.argv[1:])
assert resources["runtime"]=={"managed":False,"local_presence":False,"automatic_notifications":False}
assert "application_storage_free_mib" in resources["resources"]
assert plan["version"]==1 and plan["plan_only"] is True and plan["applied"] is False
assert plan["workload"]["backup_modes"]==["native","local_presence","managed_sftp"]
assert plan["recommendation"]["estimated_payload_mib"]==270
assert plan["recommendation"]["suggested_backup_space_mib"]==5660
assert plan["recommendation"]["selected_storage_requires_separate_check"] is True
PYPLAN
# Export the specific supported profile from the actual authenticated planner.
test "$(web -b "$fixture/cookies" -H "Origin: $origin" -e "$origin/settings/portable-setup" -H @"$fixture/setup-headers" -d "{\"devices\":1,\"backups_per_device_per_day\":1,\"average_backup_kib\":256,\"retention_days\":90,\"storage\":\"$storage_preference\",\"backup_modes\":[\"managed_sftp\"],\"notification_channels\":[]}" -o "$fixture/managed-plan.json" -w '%{http_code}' "$origin/api/settings/portable-setup/plan")" = 200
# Other supported selections must also come from the authenticated wizard.
for selection in native combined presence all email; do
    channels='[]'
    storage="$storage_preference"
    modes='["native"]'
    if [ "$selection" = combined ]; then modes='["native","managed_sftp"]'; fi
    if [ "$selection" = presence ]; then modes='["local_presence"]'; storage=existing_directory; fi
    if [ "$selection" = email ]; then channels='["email"]'; fi
    if [ "$selection" = all ] || [ "$selection" = email ]; then modes='["native","managed_sftp","local_presence"]'; fi
    test "$(web -b "$fixture/cookies" -H "Origin: $origin" -e "$origin/settings/portable-setup" -H @"$fixture/setup-headers" -d "{\"devices\":2,\"backups_per_device_per_day\":1,\"average_backup_kib\":256,\"retention_days\":90,\"storage\":\"$storage\",\"backup_modes\":$modes,\"notification_channels\":$channels}" -o "$fixture/$selection-plan.json" -w '%{http_code}' "$origin/api/settings/portable-setup/plan")" = 200
done
test "$before" = "$(fingerprints)"
test "$db_before" = "$(dbfingerprint)"
echo "PORTABLE_SETUP_GUIDED_PLAN=PASS"
# Native-only on the initial stack: no enrollment, no SFTP image requirement.
native_commission() {
    env -u RCONFIG_SFTP_IMAGE python3 -B docker/production/portable_commission.py \
        --project "$project" --plan "$fixture/native-plan.json" "${app_args[@]}" "$@"
}
identity() {
    docker ps -aq --filter "label=com.docker.compose.project=$project" | sort
    docker volume ls -q --filter "label=com.docker.compose.project=$project" | sort
    docker network ls -q --filter "label=com.docker.compose.project=$project" | sort
}
original="$(identity)"
if [ "$storage_mode" = bind ]; then
    # Fresh startup must have mounted the actual directory, not an ordinary volume.
    test "$(stat -c '%d:%i' "$RCONFIG_PORTABLE_APP_STORAGE")" = "$(dc exec -T horizon stat -c '%d:%i' /var/www/html/rconfig/storage)"
    if python3 -B docker/production/portable_commission.py --project "$project" --plan "$fixture/native-plan.json" --check; then exit 1; fi
fi
native_commission --check | grep -Fx 'PORTABLE_COMMISSION_CHECK=PASS'
if native_commission --apply --approval managed-loopback-v1; then exit 1; fi
test "$original" = "$(identity)"
native_commission --apply --approval native-loopback-v1 | grep -Fx 'PORTABLE_COMMISSION_APPLY=PASS (rules and device approvals unchanged)'
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' "${project}_device_egress")" = "false 1"
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' "${project}_backend")" = "true 5"
test -z "$(docker port "$(nc ps -q horizon)")"
test -z "$(docker ps -aq --filter "label=com.docker.compose.project=$project" --filter "label=com.docker.compose.service=sftp")"
test "$before" = "$(fingerprints)"
test "$db_before" = "$(dbfingerprint)"
native_identity="$(identity)"
native_commission --apply --approval native-loopback-v1 | grep -Fx 'PORTABLE_COMMISSION_APPLY=PASS (rules and device approvals unchanged)'
test "$native_identity" = "$(identity)"
echo 'PORTABLE_NATIVE_ONLY_COMMISSION_REPEAT=PASS'
# Disposable test recreation (not a commissioning downgrade). Retain volumes.
nc down --timeout 120
start
dc logs --no-color init | grep -q 'PORTABLE_INIT=EXISTING'
dc logs --no-color bootstrap | grep -q 'PRODUCTION_ROLE_PREFLIGHT=PASS'
test "$before" = "$(fingerprints)"
test "$db_before" = "$(dbfingerprint)"
test "$(web -o /dev/null -w '%{http_code}' "$origin/login")" = 200
echo "PORTABLE_FIRST_INSTALL_AND_RECREATE=PASS"
# Local Presence alone uses an existing source, without Managed or routed worker.
presence_commission() {
    env -u RCONFIG_SFTP_IMAGE python3 -B docker/production/portable_commission.py \
        --project "$project" --plan "$fixture/presence-plan.json" "${app_args[@]}" "$@"
}
source_state="$(stat -c '%u:%g:%a:%d:%i' "$presence_source" "$presence_source/positive/backup_ci.cfg"; sha256sum "$presence_source/positive/backup_ci.cfg")"
original="$(identity)"
if presence_commission --check; then exit 1; fi
ln -s "$presence_source" "$fixture/foreign-link"
if presence_commission --presence-source "$fixture/foreign-link" --check; then exit 1; fi
test "$original" = "$(identity)"
presence_commission --presence-source "$presence_source" --check | grep -Fx 'PORTABLE_COMMISSION_CHECK=PASS'
presence_commission --presence-source "$presence_source" --apply --approval presence-loopback-v1 | grep -Fx 'PORTABLE_COMMISSION_APPLY=PASS (rules and device approvals unchanged)'
test -z "$(docker ps -aq --filter "label=com.docker.compose.project=$project" --filter "label=com.docker.compose.service=sftp")"
presence_identity="$(identity)"
presence_commission --presence-source "$presence_source" --apply --approval presence-loopback-v1 | grep -Fx 'PORTABLE_COMMISSION_APPLY=PASS (rules and device approvals unchanged)'
test "$presence_identity" = "$(identity)"
test "$source_state" = "$(stat -c '%u:%g:%a:%d:%i' "$presence_source" "$presence_source/positive/backup_ci.cfg"; sha256sum "$presence_source/positive/backup_ci.cfg")"
test "$before" = "$(fingerprints)"
test "$db_before" = "$(dbfingerprint)"
echo 'PORTABLE_PRESENCE_ONLY_COMMISSION_REPEAT=PASS'
# Disposable test recreation, retaining the already sealed named volumes.
pc down --timeout 120
start
# Keep the already bootstrapped disposable project for actual Managed receipt.
bash tests/staging/integration/portable-managed.sh "$project" "$fixture/managed-plan.json" "$fixture/commissioning-plan.json" "$fixture/combined-plan.json" "$fixture/all-plan.json" "$presence_source" "$fixture/email-plan.json"

if [ "$storage_mode" = bind ]; then
    # The inner teardown removes Docker volume references, not host contents.
    sudo test -f "$RCONFIG_PORTABLE_APP_STORAGE/.production-bootstrap-complete"
    sudo test -f "$RCONFIG_PORTABLE_MANAGED_STORAGE/portable-ready-v1"
    echo 'PORTABLE_BIND_STORAGE_DATA_PRESERVED=PASS'
    echo 'PORTABLE_TRUSTED_TLS_ALL_PROFILES=PASS'
fi
