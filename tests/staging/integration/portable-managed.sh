#!/usr/bin/env bash
# Called only by portable-first-install.sh after successful dormant bootstrap.
# No real device, external providers, host SSH, storage formatting or users.
set -euo pipefail
test "${GITHUB_ACTIONS:-}" = true
test "${RUNNER_ENVIRONMENT:-}" = github-hosted
[[ "${GITHUB_SHA:-}" =~ ^[0-9a-f]{40}$ ]]
# Accept the original disposable build tag or the verified offline alias for
# the identical source revision. Never accept a movable unrelated reference.
verify_sftp_image() {
    local ref="${RCONFIG_SFTP_IMAGE:-}" image_id revision
    if [[ "$ref" != rconfig-custom-ci:portable-sftp &&
          ! "$ref" =~ ^rconfig-v8-custom-offline-sftp:sha-[0-9a-f]{64}$ ]]; then
        echo 'PORTABLE_SFTP_IMAGE_CONTRACT=REFUSED (reference)' >&2
        return 1
    fi
    if ! image_id="$(docker image inspect -f '{{.Id}}' "$ref")" ||
       [[ ! "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]]; then
        echo 'PORTABLE_SFTP_IMAGE_CONTRACT=REFUSED (local identity)' >&2
        return 1
    fi
    if ! revision="$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$ref")" ||
       [[ "$revision" != "$GITHUB_SHA" ]]; then
        echo 'PORTABLE_SFTP_IMAGE_CONTRACT=REFUSED (revision)' >&2
        return 1
    fi
    if [[ "$ref" != rconfig-custom-ci:portable-sftp &&
          "$ref" != "rconfig-v8-custom-offline-sftp:sha-${image_id#sha256:}" ]]; then
        echo 'PORTABLE_SFTP_IMAGE_CONTRACT=REFUSED (alias identity)' >&2
        return 1
    fi
    echo 'PORTABLE_SFTP_IMAGE_CONTRACT=PASS'
}
verify_sftp_image
if [[ "$#" = 1 && "$1" = --image-contract-only ]]; then
    exit 0
fi
test "$#" = 7
project="$1"
plan="$2"
unsupported_plan="$3"
combined_plan="$4"
all_plan="$5"
presence_source="$6"
email_plan="$7"
test "$project" = "rconfig-portable-ci-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
export RCONFIG_PORTABLE_MANAGED_APPROVAL=managed-loopback-v1
export RCONFIG_SFTP_PORT=22222
test -z "$(ss -H -ltn 'sport = :22222')"
fixture="$(mktemp -d)"
chmod 700 "$fixture"
umask 077
base_overlay=()
managed_overlay=()
storage_args=()
sftp_address=127.0.0.1
if [ "${RCONFIG_TEST_STORAGE:-named}" = bind ]; then
    test -d "$RCONFIG_PORTABLE_APP_STORAGE"
    test -d "$RCONFIG_PORTABLE_MANAGED_STORAGE"
    base_overlay=(-f compose.portable-app-storage.yaml -f compose.portable-trusted-tls.yaml)
    # Bind only the existing disposable project's Docker bridge gateway,
    # never the CI runner's externally routed interface. No new host link.
    test "$(docker network inspect -f '{{.Driver}} {{index .Labels "com.docker.compose.project"}}' "${project}_ingress")" = "bridge $project"
    sftp_address="$(docker network inspect -f '{{(index .IPAM.Config 0).Gateway}}' "${project}_ingress")"
    export RCONFIG_PORTABLE_MANAGED_INGRESS_APPROVAL=network-ingress-v1
    export RCONFIG_SFTP_BIND_IP="$sftp_address"
    managed_overlay=(-f compose.portable-managed-storage.yaml -f compose.portable-managed-ingress.yaml)
    storage_args=(--app-storage "$RCONFIG_PORTABLE_APP_STORAGE" --managed-storage "$RCONFIG_PORTABLE_MANAGED_STORAGE")
fi
dc() { docker compose --env-file /dev/null -p "$project" -f compose.portable.yaml "${base_overlay[@]}" "$@"; }
mc() { dc -f compose.portable-managed.yaml "${managed_overlay[@]}" "$@"; }
nc() { mc -f compose.portable-native.yaml "$@"; }
pc() { RCONFIG_PRESENCE_SOURCE="$presence_source" RCONFIG_PORTABLE_PRESENCE_APPROVAL=presence-loopback-v1 nc -f compose.portable-presence.yaml "$@"; }
notified() { RCONFIG_PORTABLE_NOTIFICATION_APPROVAL=notifications-loopback-v1 RCONFIG_PORTABLE_NOTIFICATION_ENV_VOLUME=managed_config pc -f compose.portable-notifications.yaml "$@"; }
server_pid=
cleanup() {
    if [ -n "$server_pid" ]; then
        kill "$server_pid" 2>/dev/null || true
        wait "$server_pid" 2>/dev/null || true
    fi
    notified down --volumes --timeout 120 >/dev/null 2>&1 || true
    pc down --volumes --timeout 120 >/dev/null 2>&1 || true
    nc down --volumes --timeout 120 >/dev/null 2>&1 || true
    rm -rf -- "$fixture"
}
trap cleanup EXIT
phpcode="$(tail -n +2 tests/staging/integration/portable-managed.php)"
read -r device rule < <(dc exec -T horizon php -r "$phpcode" prepare)
[[ "$device" =~ ^[1-9][0-9]*$ && "$rule" =~ ^[1-9][0-9]*$ ]]
ssh-keygen -q -t ed25519 -N '' -f "$fixture/sender"
python3 - "$device" "$rule" "$fixture" <<'PY' > "$fixture/enrollment.json"
import json,sys
from pathlib import Path
d,r,root=int(sys.argv[1]),int(sys.argv[2]),Path(sys.argv[3])
print(json.dumps({"version":1,"budget":{
    "version":1,"total":{"bytes":1073741824,"files":1000},
    "publication":{"bytes":268435456,"files":20},
    "metadata":{"bytes":1048576,"files":100},
    "reserve_bytes":67108864,"reserve_inodes":128},
    "devices":[{"device":d,"rule":r,"filename":"backup-{run}.cfg",
    "public_key":" ".join((root/"sender.pub").read_text().split()[:2]),
    "limits":{"max_bytes":268435456,"max_files":10,"max_file_bytes":104857600,
    "reserve_bytes":67108864,"reserve_inodes":128}}]}))
PY
mc config --format json >"$fixture/compose.json"
python3 - "$fixture/compose.json" "$sftp_address" <<'PY'
import json,sys,os
s=json.load(open(sys.argv[1]))["services"]
def mounts(name):
    return {x["target"]:x for x in s[name]["volumes"]}
for name in ("app","horizon","scheduler"):
    assert s[name]["environment"]["RCONFIG_PRODUCTION_RUNTIME"]=="managed-v1"
    assert s[name]["read_only"]
    assert mounts(name)["/run/rconfig-config"]["source"]=="managed_config"
    assert mounts(name)["/run/rconfig-config"]["read_only"]
    if name!="horizon":
        assert all(v["source"]!="managed_data" for v in mounts(name).values())
pub=mounts("horizon")["/run/rconfig-f02/published"]
assert pub["read_only"] and pub["volume"]["subpath"]=="published"
q=mounts("sftp")["/var/lib/rconfig-f02/quarantine"]
assert q["volume"]["subpath"]=="quarantine" and len(mounts("sftp"))==2
ports=s["sftp"]["ports"]
assert len(ports)==1 and ports[0]["host_ip"]==sys.argv[2] and ports[0]["target"]==2222
assert str(ports[0]["published"])==os.environ["RCONFIG_SFTP_PORT"] and ports[0]["protocol"]=="tcp"
assert all(not spec.get("ports") for name,spec in s.items() if name not in ("app","sftp"))
assert set(s["sftp"]["networks"])=={"ingress"} and set(s["coordinator"]["networks"])=={"backend"}
assert mounts("coordinator")["/run/rconfig-f02/portable-bindings"]["volume"]["subpath"]=="portable-bindings"
assert mounts("coordinator")["/run/rconfig-f02/published"]["read_only"]
assert not s["coordinator"].get("ports")
assert all(not x.get("privileged") and "docker.sock" not in str(x) for x in s.values())
print("PORTABLE_MANAGED_COMPOSE_CONTRACT=PASS")
PY
provision() { mc run --rm --no-deps -T managed-storage-init "$@" < "$fixture/enrollment.json"; }
# The actual HTTPS-exported plan now drives the single operator command.
# Compare project container and volume identities around check/refusals.
commission() {
    python3 -B docker/production/portable_commission.py --project "$project" --enrollment "$fixture/enrollment.json" "${storage_args[@]}" "$@"
}
identity() {
    docker ps -aq --filter "label=com.docker.compose.project=$project" | sort
    docker volume ls -q --filter "label=com.docker.compose.project=$project" | sort
    docker network ls -q --filter "label=com.docker.compose.project=$project" | sort
}
before_apply="$(identity)"
commission --plan "$plan" --check | grep -Fx 'PORTABLE_COMMISSION_CHECK=PASS'
if commission --plan "$unsupported_plan" --apply --approval managed-loopback-v1; then exit 1; fi
if commission --plan "$plan" --apply; then exit 1; fi
if python3 -B docker/production/portable_commission.py --project "$project-absent" --enrollment "$fixture/enrollment.json" --plan "$plan" --apply --approval managed-loopback-v1; then exit 1; fi
test "$before_apply" = "$(identity)"
echo 'PORTABLE_COMMISSION_CHECK_AND_REFUSALS=PASS'
commission --plan "$plan" --apply --approval managed-loopback-v1 | grep -Fx 'PORTABLE_COMMISSION_APPLY=PASS (rules and device approvals unchanged)'
after_apply="$(identity)"
commission --plan "$plan" --apply --approval managed-loopback-v1 | grep -Fx 'PORTABLE_COMMISSION_APPLY=PASS (rules and device approvals unchanged)'
test "$after_apply" = "$(identity)"
echo 'PORTABLE_COMMISSION_REPEAT=PASS'
mc logs --no-color coordinator | grep -F 'F02_PORTABLE_COORDINATOR_READY=PASS'
# Verify the SSH host key via the protected volume, never trust-on-first-use.
mc exec -T sftp cat /run/rconfig-f02/host_ed25519.pub > "$fixture/host.pub"
printf '[%s]:%s %s\n' "$sftp_address" "$RCONFIG_SFTP_PORT" "$(cat "$fixture/host.pub")" > "$fixture/known_hosts"
client() {
    timeout 15 sftp -q -P "$RCONFIG_SFTP_PORT" -o BatchMode=yes -o IdentitiesOnly=yes \
        -o StrictHostKeyChecking=yes -o "UserKnownHostsFile=$fixture/known_hosts" \
        -o GlobalKnownHostsFile=/dev/null -o ConnectTimeout=3 -i "${1:-$fixture/sender}" \
        -b - "f02-$device@$sftp_address"
}
printf 'pwd\nbye\n' | client
if [ "${RCONFIG_TEST_STORAGE:-named}" = bind ]; then
    # Actual Docker mapping, not just normalized Compose. The former
    # loopback address must not be reachable and an unrelated key is denied.
    docker inspect -f '{{json .HostConfig.PortBindings}}' "$(mc ps -q sftp)" |
        python3 -c 'import json,sys; assert json.load(sys.stdin)=={"2222/tcp":[{"HostIp":sys.argv[1],"HostPort":sys.argv[2]}]}' "$sftp_address" "$RCONFIG_SFTP_PORT"
    python3 - "$RCONFIG_SFTP_PORT" <<'PYPORT'
import socket, sys
with socket.socket() as sock:
    sock.settimeout(3)
    assert sock.connect_ex(("127.0.0.1", int(sys.argv[1]))) != 0
PYPORT
    ssh-keygen -q -t ed25519 -N '' -f "$fixture/foreign"
    if printf 'pwd\nbye\n' | client "$fixture/foreign"; then exit 1; fi
    # An independent synthetic client container reaches the published
    # non-loopback gateway endpoint with strict host-key checking.
    tar -C "$fixture" -cf - sender known_hosts | timeout 45 docker run --rm -i --pull never \
        --network "${project}_ingress" --read-only --cap-drop ALL --security-opt no-new-privileges:true \
        --tmpfs /tmp:rw,nosuid,nodev,mode=1777 --entrypoint /bin/sh "$RCONFIG_SFTP_IMAGE" -ec '
        umask 077
        tar --no-same-owner -xf - -C /tmp
        printf "pwd\nbye\n" | timeout 15 sftp -q -P "$2" -o BatchMode=yes -o IdentitiesOnly=yes \
            -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/tmp/known_hosts -o GlobalKnownHostsFile=/dev/null \
            -o ConnectTimeout=3 -i /tmp/sender -b - "f02-$3@$1"
        ' sh "$sftp_address" "$RCONFIG_SFTP_PORT" "$device"
    # An already commissioned project cannot silently change its ingress.
    before_refusal="$(identity)"
    if (unset RCONFIG_PORTABLE_MANAGED_INGRESS_APPROVAL RCONFIG_SFTP_BIND_IP; commission --plan "$plan" --check); then exit 1; fi
    if RCONFIG_SFTP_BIND_IP=0.0.0.0 commission --plan "$plan" --check; then exit 1; fi
    if mc run --rm --no-deps -T -e RCONFIG_SFTP_BIND_IP=0.0.0.0 sftp; then exit 1; fi
    test "$before_refusal" = "$(identity)"
    echo 'PORTABLE_MANAGED_NETWORK_INGRESS_AND_REFUSALS=PASS'
fi
# No enrollment implicitly activates either rule or publisher.
mc exec -T coordinator sh -ec 'test -z "$(ls -A /var/lib/rconfig-f02/portable-enabled)"'
mc run --rm --no-deps -T managed-storage-init enable-device "$device" </dev/null
mc exec -T horizon php -r "$phpcode" activate
# Real scheduler creates occurrence. Coordinator obtains real grant via
# fixed PHP CLI. Do not query or print a secret grant nonce on the host.
run=
for ((i=0;i<100;i++)); do
    run="$(mc exec -T coordinator sh -ec 'for f in "/var/lib/rconfig-f02/quarantine/$1/grants/"*.json; do [ -f "$f" ] || continue; basename "$f" .json; done' sh "$device")"
    if [[ "$run" =~ ^[1-9][0-9]*$ ]]; then break; fi
    sleep 2
done
[[ "$run" =~ ^[1-9][0-9]*$ ]]
printf 'get /grants/%s.json %s/grant.json\nbye\n' "$run" "$fixture" | client
printf 'hostname portable-ci\n! managed synthetic backup\n' > "$fixture/payload.cfg"
python3 - "$device" "$run" "$fixture" <<'PY' > "$fixture/backup.ready.json"
import hashlib,json,sys,time
from pathlib import Path
device,run,root=int(sys.argv[1]),int(sys.argv[2]),Path(sys.argv[3])
g=json.loads((root/"grant.json").read_text())
assert g["device"]==device and g["run"]==run and g["filename"]==f"backup-{run}.cfg"
assert g["start"] <= int(time.time()) < g["deadline"]
p=(root/"payload.cfg").read_bytes()
print(json.dumps({"version":1,"device":device,"nonce":g["nonce"],"filename":g["filename"],"size":len(p),"sha256":hashlib.sha256(p).hexdigest()}))
PY
printf 'put %s/payload.cfg /incoming/backup-%s.cfg\nchmod 640 /incoming/backup-%s.cfg\nbye\n' "$fixture" "$run" "$run" | client
# Payload alone must not trigger publication or admission.
sleep 12
mc exec -T horizon php -r "$phpcode" pending
mc exec -T coordinator sh -ec 'test ! -e "/var/lib/rconfig-f02/published/$1/backup-$2.cfg"' sh "$device" "$run"
printf 'put %s/backup.ready.json /incoming/backup.ready.json\nchmod 640 /incoming/backup.ready.json\nbye\n' "$fixture" | client
proof=
for ((i=0;i<100;i++)); do
    status=0
    proof="$(mc exec -T horizon php -r "$phpcode" finish)" || status=$?
    if [ "$status" = 0 ]; then break; fi
    test "$status" = 10
    sleep 2
done
test "$status" = 0
[[ "$proof" == "RUN=$run DEV="* ]]
echo "$proof"
mc run --rm --no-deps -T managed-storage-init disable-device "$device" </dev/null
mc stop coordinator sftp
# Repeated provisioning and actual service recreation preserve the
# protected identities, the single receipt and the published inode.
provision init
mc run --rm --no-deps -T managed-config-init | grep -Fx 'PORTABLE_MANAGED_CONFIG=EXISTING'
mc up -d --no-deps --force-recreate --wait --wait-timeout 180 sftp coordinator horizon
printf 'pwd\nbye\n' | client
test "$proof" = "$(mc exec -T horizon php -r "$phpcode" verify)"
echo 'PORTABLE_MANAGED_REAL_APP_RECEIPT_AND_RECREATE=PASS'

# Add only the routed worker endpoint to the accepted Managed installation.
# All of the existing Managed data, rules, keys and receipt must survive.
previous="$(identity)"
commission --plan "$combined_plan" --check | grep -Fx 'PORTABLE_COMMISSION_CHECK=PASS'
test "$previous" = "$(identity)"
commission --plan "$combined_plan" --apply --approval managed-native-loopback-v1 | grep -Fx 'PORTABLE_COMMISSION_APPLY=PASS (rules and device approvals unchanged)'
test "$proof" = "$(nc exec -T horizon php -r "$phpcode" verify)"
combined_identity="$(identity)"
commission --plan "$combined_plan" --apply --approval managed-native-loopback-v1 | grep -Fx 'PORTABLE_COMMISSION_APPLY=PASS (rules and device approvals unchanged)'
if commission --plan "$plan" --apply --approval managed-loopback-v1; then exit 1; fi
test "$combined_identity" = "$(identity)"
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' "${project}_device_egress")" = 'false 1'
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' "${project}_backend")" = 'true 6'
cid="$(nc ps -q horizon)"
test "$(docker inspect -f '{{.State.Health.Status}} {{.HostConfig.ReadonlyRootfs}} {{.Config.User}}' "$cid")" = 'healthy true 1000:33'
test -z "$(docker port "$cid")"
gateway="$(docker network inspect -f '{{(index .IPAM.Config 0).Gateway}}' "${project}_device_egress")"
source="$(docker inspect -f "{{(index .NetworkSettings.Networks \"${project}_device_egress\").IPAddress}}" "$cid")"
docker exec "$cid" php -r '
$gateway = strtoupper(bin2hex(strrev(inet_pton($argv[1]))));
foreach (file("/proc/net/route") as $line) {
    $fields = preg_split("/\s+/", trim($line));
    if (($fields[1] ?? "") === "00000000" && ($fields[2] ?? "") === $gateway) exit(0);
}
exit(1);
' "$gateway"
echo 'PORTABLE_NATIVE_WORKER_ROUTE=PASS'
# Reuse the previously reviewed one-command synthetic SSH device and native
# Core job fixture. No extra product dependencies or external network target.
if ! /usr/bin/python3 -c 'import paramiko' >/dev/null 2>&1; then
    sudo apt-get -qq update
    sudo apt-get -qq install --no-install-recommends -y python3-paramiko
fi
native_php="$(tail -n +2 tests/staging/integration/production-native.php)"
worker() { docker exec -i --user 1000:33 "$cid" php -r "$native_php" -- "$@"; }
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
test "$proof" = "$(nc exec -T horizon php -r "$phpcode" verify)"
printf 'pwd\nbye\n' | client
echo 'PORTABLE_NATIVE_AND_MANAGED_CORE_BACKUP=PASS'

# Add the metadata-only observer to the already verified live Native+Managed stack.
presence_before="$(identity)"
source_state="$(stat -c '%u:%g:%a:%d:%i' "$presence_source" "$presence_source/positive/backup_ci.cfg"; sha256sum "$presence_source/positive/backup_ci.cfg")"
if commission --plan "$all_plan" --check; then exit 1; fi
commission --plan "$all_plan" --presence-source "$presence_source" --check | grep -Fx 'PORTABLE_COMMISSION_CHECK=PASS'
test "$presence_before" = "$(identity)"
commission --plan "$all_plan" --presence-source "$presence_source" --apply --approval managed-native-presence-loopback-v1 | grep -Fx 'PORTABLE_COMMISSION_APPLY=PASS (rules and device approvals unchanged)'
test "$proof" = "$(pc exec -T horizon php -r "$phpcode" verify)"
presence_identity="$(identity)"
commission --plan "$all_plan" --presence-source "$presence_source" --apply --approval managed-native-presence-loopback-v1 | grep -Fx 'PORTABLE_COMMISSION_APPLY=PASS (rules and device approvals unchanged)'
test "$presence_identity" = "$(identity)"
for role in app scheduler; do
    test -z "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/run/rconfig-local-presence"}}{{.Source}}{{end}}{{end}}' "$(pc ps -q "$role")")"
done
test "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/run/rconfig-local-presence"}}{{.Source}} {{.RW}}{{end}}{{end}}' "$(pc ps -q horizon)")" = "$presence_source false"
presence_php="$(tail -n +2 tests/staging/integration/production-presence.php)"
probe() { pc exec -T --user 1000:33 app php -r "$presence_php" -- "$@"; }
presence_ledger="$(probe ledger)"
test "${#presence_ledger}" = 64
probe seed
for ((i=0;i<180;i++)); do
    status=0
    probe verify || status=$?
    if [ "$status" = 0 ]; then break; fi
    test "$status" = 10
    sleep 2
done
test "$status" = 0
pc stop scheduler
for ((i=0;i<45;i++)); do
    status=0
    probe drain || status=$?
    if [ "$status" = 0 ]; then break; fi
    test "$status" = 10
    sleep 2
done
test "$status" = 0
test "$(probe ledger)" = "$presence_ledger"
test "$proof" = "$(pc exec -T horizon php -r "$phpcode" verify)"
test "$source_state" = "$(stat -c '%u:%g:%a:%d:%i' "$presence_source" "$presence_source/positive/backup_ci.cfg"; sha256sum "$presence_source/positive/backup_ci.cfg")"
printf 'pwd\nbye\n' | client
echo 'PORTABLE_ALL_BACKUP_MODES_AND_SOURCE_INTEGRITY=PASS'

# Attach the actual email adapter via the unified wizard plan.
# Only a closed loopback SMTP endpoint is used; history is not replayed.
pc start scheduler
pc up -d --no-deps --wait --wait-timeout 180 scheduler
test -z "$(ss -H -ltn 'sport = :2465')"
receipt_ledger() {
    "$1" exec -T --user 1000:33 app php -r '
require "vendor/autoload.php";
Illuminate\Support\Env::disablePutenv();
$a = require "bootstrap/app.php";
$a->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
foreach (["external_backup_rules","external_backup_check_runs","external_backup_delivery_admissions","external_backup_file_receipts","configs"] as $t) {
    $rows = Illuminate\Support\Facades\DB::select("CHECKSUM TABLE " . $t);
    echo json_encode($rows) . "\n";
}'
}
history="$(receipt_ledger pc)"
test -n "$history"
# Disposable fixture only: restore the previously accepted Native+Managed
# runtime (retain the sealed Presence volume and all histories). This proves
# one unified apply adds both Presence and notifications, not just the latter.
nc up -d --no-deps --force-recreate --wait --wait-timeout 180 app horizon scheduler
test "$history" = "$(receipt_ledger nc)"
foundation_ids="$(for role in init bootstrap db redis sftp coordinator; do nc ps -aq "$role"; done)"
python3 - "$fixture/notify.json" "$fixture/changed.json" <<'PY'
import json, os, sys
from datetime import datetime, timezone, timedelta
floor = (datetime.now(timezone.utc) + timedelta(seconds=180)).strftime("%Y-%m-%d %H:%M:%S")
settings = {
    "custom-backup-notifications": {"enabled": True, "local_presence_enabled": True,
        "local_presence_from_utc": floor, "local_presence_events_email": "presence.present"},
    "rconfig-backup-email": {"enabled": True, "host": "127.0.0.1", "port": 2465,
        "mode": "smtps", "username": "synthetic", "password": "synthetic-only",
        "from": "source@example.invalid", "recipient": "sink@example.invalid"},
}
for path in sys.argv[1:]:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump({"version": 1, "settings": settings}, stream)
    settings["rconfig-backup-email"]["host"] = "127.0.0.2"
PY
inline_plan="$(python3 -B -c 'import base64,json,sys; print(base64.b64encode(json.dumps(json.load(open(sys.argv[1])), separators=(",", ":")).encode()).decode())' "$email_plan")"
notify_run() {
    python3 -B docker/production/portable_setup.py --project "$project" "${storage_args[@]}" --profile "$fixture/notify.json" --presence-source "$presence_source" --enrollment "$fixture/enrollment.json" "$@"
}
notify_cli() { notify_run --plan "$email_plan" "$@"; }
notify_inline() { notify_run --plan-b64="$inline_plan" "$@"; }
initial_notify="$(identity)"
if notify_inline --apply; then exit 1; fi
if notify_cli --plan "$unsupported_plan" --apply --approval portable-setup-v1; then exit 1; fi
if notify_inline --plan-b64='!!!!' --check; then exit 1; fi
if notify_inline --plan "$email_plan" --check; then exit 1; fi
notify_inline --check | grep -Fx 'PORTABLE_SETUP_CHECK=PASS (no changes)'
test "$initial_notify" = "$(identity)"
notify_inline --apply --approval portable-setup-v1 | grep -Fx 'PORTABLE_SETUP_APPLY=PASS (rules and device approvals unchanged)'
test "$foundation_ids" = "$(for role in init bootstrap db redis sftp coordinator; do notified ps -aq "$role"; done)"
test "$history" = "$(receipt_ledger notified)"
active_notify="$(identity)"
notify_cli --check | grep -Fx 'PORTABLE_SETUP_CHECK=PASS (no changes)'
notify_cli --apply --approval portable-setup-v1 | grep -Fx 'PORTABLE_SETUP_APPLY=PASS (rules and device approvals unchanged)'
if notify_cli --profile "$fixture/changed.json" --check; then exit 1; fi
if notify_cli --profile "$fixture/changed.json" --apply --approval portable-setup-v1; then exit 1; fi
python3 - "$fixture/enrollment.json" "$fixture/changed-enrollment.json" <<'PYENROLL'
import json, sys
doc = json.load(open(sys.argv[1]))
doc["devices"][0]["filename"] = "changed-{run}.cfg"
with open(sys.argv[2], "x") as stream:
    json.dump(doc, stream)
PYENROLL
if notify_cli --enrollment "$fixture/changed-enrollment.json" --check; then exit 1; fi
test "$active_notify" = "$(identity)"
echo 'PORTABLE_INLINE_PLAN_AND_FILE_REPEAT=PASS'
echo 'PORTABLE_UNIFIED_ONBOARDING_AND_REPEAT=PASS'
# Use the existing real scheduled notification test with the same fixture
# (two historical observations and three suspended Presence rules).
notification_php="$(tail -n +2 tests/staging/integration/production-notifications.php)"
notification_probe() { notified exec -T --user 1000:33 app php -r "$notification_php" -- "$@"; }
# Wait for the prospective floor, even if commissioning completed quickly.
python3 - "$fixture/notify.json" <<'PYFLOOR'
import json, sys, time
from datetime import datetime, timezone
floor = json.load(open(sys.argv[1]))["settings"]["custom-backup-notifications"]["local_presence_from_utc"]
remaining = (datetime.strptime(floor, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)).total_seconds()
assert remaining <= 180
time.sleep(max(0, remaining + 1))
PYFLOOR
notification_probe seed
for ((i=0;i<180;i++)); do
    status=0
    notification_probe verify || status=$?
    if [ "$status" = 0 ]; then break; fi
    test "$status" = 10
    sleep 2
done
test "$status" = 0
notified stop scheduler
for ((i=0;i<45;i++)); do
    status=0
    notification_probe drain || status=$?
    if [ "$status" = 0 ]; then break; fi
    test "$status" = 10
    sleep 2
done
test "$status" = 0
test "$history" = "$(receipt_ledger notified)"
test "$source_state" = "$(stat -c '%u:%g:%a:%d:%i' "$presence_source" "$presence_source/positive/backup_ci.cfg"; sha256sum "$presence_source/positive/backup_ci.cfg")"
printf 'pwd\nbye\n' | client
echo 'PORTABLE_NOTIFICATION_COMMISSION_AND_REAL_WORKER=PASS'

if [ "${RCONFIG_TEST_STORAGE:-named}" = bind ]; then
    test "$(stat -c '%d:%i' "$RCONFIG_PORTABLE_APP_STORAGE")" = "$(notified exec -T horizon stat -c '%d:%i' /var/www/html/rconfig/storage)"
    test "$(stat -c '%d:%i' "$RCONFIG_PORTABLE_MANAGED_STORAGE")" = "$(notified exec -T coordinator stat -c '%d:%i' /var/lib/rconfig-f02)"
    test "$(stat -c '%d:%i' "$RCONFIG_PORTABLE_MANAGED_STORAGE/published")" = "$(notified exec -T horizon stat -c '%d:%i' /run/rconfig-f02/published)"
    test "$(stat -c '%d:%i' "$RCONFIG_PORTABLE_MANAGED_STORAGE/quarantine")" = "$(notified exec -T sftp stat -c '%d:%i' /var/lib/rconfig-f02/quarantine)"
    echo 'PORTABLE_MANAGED_NETWORK_REAL_RECEIPT_RECREATE_AND_PROFILES=PASS'
    echo 'PORTABLE_BIND_ALL_BACKUP_MODES_AND_NOTIFICATIONS=PASS'
fi

# Targeted maintenance acceptance on the already functioning disposable stack.
# The historical uncertain delivery must remain uncertain and unchanged.
notified up -d --no-deps --no-recreate --wait --wait-timeout 180 scheduler
maintenance_php() {
    notified exec -T --user 1000:33 app php -r '
require "vendor/autoload.php";
Illuminate\Support\Env::disablePutenv();
$a = require "bootstrap/app.php";
$a->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
$db = Illuminate\Support\Facades\DB::class;
$t = $db::table("custom_backup_notification_deliveries");
switch ($argv[1]) {
case "pending":
    $t->insert(["source_type"=>"synthetic-maintenance", "source_id"=>1,
        "event_type"=>"presence.present", "channel"=>"email", "destination_key"=>str_repeat("a",64),
        "status"=>"pending", "created_at"=>now(), "updated_at"=>now()]);
    break;
case "remove":
    if ($t->where("source_type","synthetic-maintenance")->where("status","pending")->delete() !== 1) exit(1);
    break;
case "delayed":
    Illuminate\Support\Facades\Redis::connection("default")->zadd("queues:BackupNotifications:delayed", 4102444800, "synthetic-maintenance-delayed");
    break;
case "undelay":
    if (Illuminate\Support\Facades\Redis::connection("default")->zrem("queues:BackupNotifications:delayed", "synthetic-maintenance-delayed") !== 1) exit(1);
    break;
case "disabled":
    foreach (["custom-backup-notifications","rconfig-native-backup-notifications",
        "rconfig-backup-email","rconfig-telegram","rconfig-whatsapp"] as $section) {
        if (config($section . ".enabled") !== false) exit(1);
    }
    break;
case "history":
    if ($t->count() !== 1 || $t->sole()->status !== "uncertain") exit(1);
    echo json_encode($db::select("CHECKSUM TABLE custom_backup_notification_deliveries")) . "\n";
    break;
default: exit(1);
}' -- "$@"
}
maintenance_history="$(maintenance_php history)"
maintenance_ids="$(identity)"
python3 - "$fixture/notify.json" "$fixture/rotated.json" "$fixture/disabled.json" "$email_plan" "$fixture/disabled-plan.json" <<'PYMAINT'
import json, os, sys
doc = json.load(open(sys.argv[1]))
# The far-future floor ensures the synthetic recipient is never contacted.
doc["settings"]["custom-backup-notifications"]["local_presence_from_utc"] = "2099-01-01 00:00:00"
doc["settings"]["rconfig-backup-email"].update(password="synthetic-rotated", recipient="rotated@example.invalid")
plan = json.load(open(sys.argv[4]))
plan["workload"]["notification_channels"] = []
for path, value in ((sys.argv[2], doc), (sys.argv[3], {"version":1,"settings":{}}), (sys.argv[5], plan)):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "w") as stream:
        json.dump(value, stream)
PYMAINT
maintenance() {
    python3 -B docker/production/portable_notification_maintain.py --project "$project" \
        "${storage_args[@]}" --presence-source "$presence_source" "$@"
}
rotate() { maintenance --plan "$email_plan" --current-profile "$fixture/notify.json" --profile "$fixture/rotated.json" "$@"; }
maintenance_php pending
if rotate --apply --approval notifications-maintenance-v1; then exit 1; fi
test "$maintenance_ids" = "$(identity)"
maintenance_php remove
maintenance_php delayed
if rotate --apply --approval notifications-maintenance-v1; then exit 1; fi
test "$maintenance_ids" = "$(identity)"
maintenance_php undelay
rotate --check | grep -Fx 'PORTABLE_NOTIFICATION_MAINTENANCE_CHECK=PASS (no persistent changes)'
test "$maintenance_ids" = "$(identity)"
rotate --apply --approval notifications-maintenance-v1 | grep -Fx 'PORTABLE_NOTIFICATION_MAINTENANCE_APPLY=PASS (no rule or device activation)'
test "$maintenance_history" = "$(maintenance_php history)"
test "$maintenance_ids" = "$(identity)"
rotate --apply --approval notifications-maintenance-v1 | grep -Fx 'PORTABLE_NOTIFICATION_MAINTENANCE=EXISTING (no changes)'
if maintenance --plan "$fixture/disabled-plan.json" --current-profile "$fixture/notify.json" --profile "$fixture/disabled.json" --apply --approval notifications-maintenance-v1; then exit 1; fi
maintenance --plan "$fixture/disabled-plan.json" --current-profile "$fixture/rotated.json" --profile "$fixture/disabled.json" --apply --approval notifications-maintenance-v1 |
    grep -Fx 'PORTABLE_NOTIFICATION_MAINTENANCE_APPLY=PASS (no rule or device activation)'
maintenance_php disabled
test "$maintenance_history" = "$(maintenance_php history)"
test "$maintenance_ids" = "$(identity)"
test "$history" = "$(receipt_ledger notified)"
test "$source_state" = "$(stat -c '%u:%g:%a:%d:%i' "$presence_source" "$presence_source/positive/backup_ci.cfg"; sha256sum "$presence_source/positive/backup_ci.cfg")"
printf 'pwd\nbye\n' | client
echo 'PORTABLE_NOTIFICATION_MAINTENANCE_ROTATE_REVOKE_HISTORY=PASS'
