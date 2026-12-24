#!/usr/bin/env bash
# Called only by portable-first-install.sh after successful dormant bootstrap.
# No real device, external providers, host SSH, storage formatting or users.
set -euo pipefail
test "${GITHUB_ACTIONS:-}" = true
test "${RUNNER_ENVIRONMENT:-}" = github-hosted
test "$#" = 3
project="$1"
plan="$2"
unsupported_plan="$3"
test "$project" = "rconfig-portable-ci-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
export RCONFIG_PORTABLE_MANAGED_APPROVAL=managed-loopback-v1
export RCONFIG_SFTP_PORT=22222
test -z "$(ss -H -ltn 'sport = :22222')"
test "$RCONFIG_SFTP_IMAGE" = rconfig-custom-ci:portable-sftp
fixture="$(mktemp -d)"
chmod 700 "$fixture"
umask 077
dc() { docker compose --env-file /dev/null -p "$project" -f compose.portable.yaml "$@"; }
mc() { dc -f compose.portable-managed.yaml "$@"; }
cleanup() {
    mc down --volumes --timeout 120 >/dev/null 2>&1 || true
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
python3 - "$fixture/compose.json" <<'PY'
import json,sys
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
assert s["sftp"]["ports"][0]["host_ip"]=="127.0.0.1"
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
    python3 -B docker/production/portable_commission.py --project "$project" --enrollment "$fixture/enrollment.json" "$@"
}
identity() {
    docker ps -aq --filter "label=com.docker.compose.project=$project" | sort
    docker volume ls -q --filter "label=com.docker.compose.project=$project" | sort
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
printf '[127.0.0.1]:%s %s\n' "$RCONFIG_SFTP_PORT" "$(cat "$fixture/host.pub")" > "$fixture/known_hosts"
client() {
    timeout 15 sftp -q -P "$RCONFIG_SFTP_PORT" -o BatchMode=yes -o IdentitiesOnly=yes \
        -o StrictHostKeyChecking=yes -o "UserKnownHostsFile=$fixture/known_hosts" \
        -o GlobalKnownHostsFile=/dev/null -o ConnectTimeout=3 -i "$fixture/sender" \
        -b - "f02-$device@127.0.0.1"
}
printf 'pwd\nbye\n' | client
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
