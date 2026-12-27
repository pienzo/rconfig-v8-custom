#!/usr/bin/env bash
# Continue only the same disposable hosted Managed production integration.
set -Eeuo pipefail
# Do not echo commands, cookies, credentials or response content on failure.
trap 'printf "PRODUCTION_HTTPS_TEST_FAILED line=%s\n" "$LINENO" >&2' ERR
test "$GITHUB_ACTIONS" = true
test "$RUNNER_ENVIRONMENT" = github-hosted
test "$RCONFIG_APP_IMAGE" = rconfig-custom-ci:production-bootstrap
case "$RCONFIG_DB_IMAGE" in mariadb:10.11|mariadb:10.11.20-noble|rconfig-custom-ci:production-db-hardened) ;; *) exit 1 ;; esac
case "$RCONFIG_REDIS_IMAGE" in redis:7-alpine|redis:7.4.12-alpine3.22|rconfig-custom-ci:production-redis-hardened) ;; *) exit 1 ;; esac
test "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$RCONFIG_APP_IMAGE")" = "$GITHUB_SHA"
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = "true 2"
if docker network inspect rconfig-v8-custom_ingress >/dev/null 2>&1; then
    echo 'Unexpected existing HTTPS ingress network' >&2
    exit 1
fi
base=/etc/rconfig-v8-custom
tls="$base/tls"
sudo test ! -e "$tls"
sudo test ! -L "$tls"
test -z "$(ss -H -ltn 'sport = :18443')"
umask 077
fixture="$(mktemp -d "$RUNNER_TEMP/production-https.XXXXXXXX")"
host=rconfig.example.invalid
port=18443
origin="https://$host:$port"
dc() {
    sudo env RCONFIG_APP_IMAGE="$RCONFIG_APP_IMAGE" RCONFIG_DB_IMAGE="$RCONFIG_DB_IMAGE" \
        RCONFIG_REDIS_IMAGE="$RCONFIG_REDIS_IMAGE" RCONFIG_HTTPS_BIND_IP=127.0.0.1 \
        RCONFIG_HTTPS_PORT="$port" docker compose --env-file /dev/null \
        -f compose.production.yaml -f compose.production-roles.yaml \
        --profile infra --profile roles "$@"
}
managed() { dc -f compose.production-managed.yaml "$@"; }
https() { managed -f compose.production-https.yaml "$@"; }
dormant_tls() { dc -f compose.production-https.yaml "$@"; }
refuse() {
    local expected="$1"
    shift
    local output status=0
    output="$("$@" 2>&1)" || status=$?
    test "$status" -ne 0
    if ! grep -Fq -- "$expected" <<<"$output"; then
        echo "Expected HTTPS refusal not observed: $expected" >&2
        return 1
    fi
    echo "Expected refusal: $expected"
}
test "$(dc ps --status running --services | sort | paste -sd ' ' -)" = "db redis"
sudo install -d -o root -g root -m 0700 "$tls"
# Disposable fixture only: never generate a customer certificate or trust it
# system-wide. curl authenticates the synthetic certificate explicitly.
sudo sh -ec '
    umask 077
    openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=rconfig.example.invalid \
        -addext subjectAltName=DNS:rconfig.example.invalid -addext extendedKeyUsage=serverAuth \
        -keyout "$1/privkey.pem" -out "$1/fullchain.pem" >/dev/null 2>&1
    chmod 0444 "$1/fullchain.pem"
    chmod 0400 "$1/privkey.pem"
' sh "$tls"
sudo cat "$tls/fullchain.pem" >"$fixture/ca.pem"
https config --format json | python3 -c '
import json,sys
c=json.load(sys.stdin)
assert c["name"]=="rconfig-v8-custom"
assert c["networks"]["backend"]["internal"]
assert not c["networks"]["ingress"].get("internal",False)
for name,r in c["services"].items():
    assert set(r["networks"])==({"backend","ingress"} if name=="app" else {"backend"})
    if name!="app":
        assert not r.get("ports")
        assert not any(v["target"].startswith("/run/secrets/rconfig_https_") for v in r.get("volumes",[]))
a=c["services"]["app"]
assert a["read_only"] and a["cap_drop"]==["ALL"]
assert len(a["ports"])==1
p=a["ports"][0]
assert (p["host_ip"],str(p["published"]),p["target"],p["protocol"])==("127.0.0.1","18443",8443,"tcp")
m={v["target"]:v for v in a["volumes"]}
for target,source in (("chain","fullchain.pem"),("key","privkey.pem")):
    v=m["/run/secrets/rconfig_https_"+target]
    assert v["source"]=="/etc/rconfig-v8-custom/tls/"+source
    assert v["read_only"] and not v["bind"]["create_host_path"]
print("PRODUCTION_HTTPS_COMPOSE_CONTRACT=PASS")
'
refuse 'HTTPS certificate and key must be read-only file mounts' managed run --rm --no-deps -T \
    -e RCONFIG_PRODUCTION_HTTPS=direct-v1 -e RCONFIG_HTTPS_BIND_IP=127.0.0.1 \
    -e RCONFIG_HTTPS_PORT="$port" app app --check
refuse 'HTTPS profile is app-only' https run --rm --no-deps -T \
    -e RCONFIG_PRODUCTION_HTTPS=direct-v1 horizon horizon --check
refuse 'explicit HTTPS bind and port required' https run --rm --no-deps -T \
    -e RCONFIG_HTTPS_BIND_IP=0.0.0.0 app app --check
refuse 'HTTPS published port must match APP_URL' https run --rm --no-deps -T \
    -e RCONFIG_HTTPS_PORT=18444 app app --check
sudo chmod 0444 "$tls/privkey.pem"
refuse 'protected HTTPS certificate and key permissions required' https run --rm --no-deps -T app app --check
sudo chmod 0400 "$tls/privkey.pem"
# Keep the original synthetic key inside the root-only TLS fixture.
sudo cp -p "$tls/privkey.pem" "$tls/ci-original.key"
sudo sh -ec 'umask 077; openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out "$1" >/dev/null 2>&1; chmod 0400 "$1"' sh "$tls/privkey.pem"
refuse 'HTTPS certificate and key mismatch' https run --rm --no-deps -T app app --check
sudo cp -p "$tls/ci-original.key" "$tls/privkey.pem"
sudo rm -- "$tls/ci-original.key"
sudo cp -p "$tls/fullchain.pem" "$tls/ci-original.crt"
sudo sh -ec '
    umask 077
    openssl req -x509 -key "$1/privkey.pem" -days 1 -subj /CN=other.example.invalid \
        -addext subjectAltName=DNS:other.example.invalid -out "$1/fullchain.pem" >/dev/null 2>&1
    chmod 0444 "$1/fullchain.pem"
' sh "$tls"
refuse 'HTTPS certificate does not match origin' https run --rm --no-deps -T app app --check
sudo cp -p "$tls/ci-original.crt" "$tls/fullchain.pem"
sudo rm -- "$tls/ci-original.crt"
dormant_tls run --rm --no-deps -T app app --check | grep -Fx PRODUCTION_HTTPS_PREFLIGHT=PASS
https run --rm --no-deps -T app app --check | grep -Fx PRODUCTION_HTTPS_PREFLIGHT=PASS

protected_state() {
    sudo sha256sum "$base/config/.env" "$base/config/.env.managed" \
        "$base/secrets/managed_runtime_approval" /var/lib/rconfig-f02/controller.json
}
before="$(protected_state)"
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
db_before="$(dc run --rm --no-deps -T --entrypoint php horizon -r "$fingerprint_code")"
test "$(printf '%s' "$db_before" | wc -c)" = 64
https up -d --no-deps --wait --wait-timeout 180 app
cid="$(https ps -q app)"
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = "true 3"
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_ingress)" = "false 1"
test "$(docker inspect -f '{{.State.Health.Status}} {{.HostConfig.ReadonlyRootfs}}' "$cid")" = "healthy true"
test "$(docker port "$cid" 8443/tcp)" = "127.0.0.1:18443"
echo 'PRODUCTION_HTTPS_APP_HEALTHY_AND_BIND=PASS'
docker exec --user 1000:33 "$cid" sh -ec 'test ! -r /run/secrets/rconfig_https_key'
echo 'PRODUCTION_HTTPS_KEY_UNREADABLE_BY_WORKER=PASS'
for net in backend ingress; do
    ip="$(docker inspect -f "{{(index .NetworkSettings.Networks \"rconfig-v8-custom_$net\").IPAddress}}" "$cid")"
    test -n "$ip"
    if docker exec --user 1000:33 "$cid" curl --noproxy '*' --max-time 3 -sS -o /dev/null "http://$ip/" 2>/dev/null; then
        echo "Unexpected non-loopback plaintext HTTP listener" >&2
        exit 1
    fi
done
echo 'PRODUCTION_HTTPS_NO_NONLOOPBACK_HTTP=PASS'
web() {
    curl --noproxy '*' --cacert "$fixture/ca.pem" --resolve "$host:$port:127.0.0.1" \
        --max-time 15 -sS "$@"
}
test "$(web --tlsv1.2 --tls-max 1.2 -o /dev/null -w '%{http_code}' "$origin/login")" = 200
test "$(web --tlsv1.3 --tls-max 1.3 -o /dev/null -w '%{http_code}' "$origin/login")" = 200
echo 'PRODUCTION_HTTPS_TLS12_AND_TLS13=PASS'
test "$(web -H 'Host: other.example.invalid' -o /dev/null -w '%{http_code}' "$origin/login")" = 403
echo 'PRODUCTION_HTTPS_HOST_REFUSED=PASS'
if curl --noproxy '*' --cacert "$fixture/ca.pem" --resolve "wrong.example.invalid:$port:127.0.0.1" \
    --max-time 5 -sS -o /dev/null "https://wrong.example.invalid:$port/login" 2>/dev/null; then
    echo "Unexpected certificate verification success" >&2
    exit 1
fi
# Apache may return a TLS-required HTTP 400; ordinary GUI traffic must never
# be served over that plaintext connection.
plain="$(curl --noproxy '*' --max-time 5 -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:$port/" 2>/dev/null || true)"
case "$plain" in 000|400) ;; *) echo "Unexpected plaintext response" >&2; exit 1 ;; esac
echo 'PRODUCTION_HTTPS_PEER_VERIFICATION_AND_PLAINTEXT_REFUSAL=PASS'

# Real login with the fresh synthetic administrator created by bootstrap.
# No password, session cookie, CSRF token or response body reaches the logs.
admin="$(docker exec --user 1000:33 "$cid" php -r '
require "vendor/autoload.php";
Illuminate\Support\Env::disablePutenv();
$app=require "bootstrap/app.php";
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
echo Illuminate\Support\Facades\DB::table("users")->whereRaw("LOWER(role) = ?",["admin"])->first()->email;
')"
test -n "$admin"
test "$(web -c "$fixture/cookies" -o "$fixture/login.html" -w '%{http_code}' "$origin/login")" = 200
sudo python3 - "$fixture/login.html" "$base/secrets/admin_password" "$admin" <<'PY' | \
    web -b "$fixture/cookies" -c "$fixture/cookies" -H "Origin: $origin" \
        -H 'Content-Type: application/x-www-form-urlencoded' -e "$origin/login" \
        --data-binary @- -o /dev/null -w '%{http_code} %{redirect_url}' "$origin/login" >"$fixture/redirect"
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode
import sys
class Token(HTMLParser):
    token = None
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta" and a.get("name") == "csrf-token":
            self.token = a.get("content")
p = Token()
p.feed(Path(sys.argv[1]).read_text())
assert p.token
print(urlencode({"_token":p.token,"username":sys.argv[3],"password":Path(sys.argv[2]).read_text().strip()}),end="")
PY
test "$(cat "$fixture/redirect")" = "302 $origin/dashboard"
test "$(web -b "$fixture/cookies" -o /dev/null -w '%{http_code}' "$origin/dashboard")" = 200
python3 - "$fixture/cookies" <<'PY'
from pathlib import Path
import sys
cookies = [l.split("\t") for l in Path(sys.argv[1]).read_text().splitlines() if l and (not l.startswith("#") or l.startswith("#HttpOnly_"))]
assert any(len(c)==7 and c[3]=="TRUE" and c[5].lower().endswith("session") for c in cookies)
PY
echo 'PRODUCTION_HTTPS_AUTHENTICATED_DASHBOARD=PASS'
test "$db_before" = "$(docker exec --user 1000:33 "$cid" php -r "$fingerprint_code")"
test "$before" = "$(protected_state)"
unset before db_before admin
https stop app
test "$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}' "$cid")" = 'exited 0 false'
test "$(docker network inspect -f '{{len .Containers}}' rconfig-v8-custom_ingress)" = 0
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = "true 2"
rm -- "$fixture/cookies" "$fixture/login.html" "$fixture/redirect" "$fixture/ca.pem"
rmdir "$fixture"
echo 'PRODUCTION_HTTPS_INTEGRATION=PASS (SYNTHETIC CERTIFICATE)'
