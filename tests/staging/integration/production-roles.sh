#!/usr/bin/env bash
# Continue ONLY the disposable hosted production-bootstrap job on the same image.
set -euo pipefail
test "${GITHUB_ACTIONS:-}" = true
test "${RUNNER_ENVIRONMENT:-}" = github-hosted
test "${RCONFIG_APP_IMAGE:-}" = rconfig-custom-ci:production-bootstrap
case "${RCONFIG_DB_IMAGE:-}" in mariadb:10.11|mariadb:10.11.20-noble|rconfig-custom-ci:production-db-hardened) ;; *) exit 1 ;; esac
case "${RCONFIG_REDIS_IMAGE:-}" in redis:7-alpine|redis:7.4.12-alpine3.22|rconfig-custom-ci:production-redis-hardened) ;; *) exit 1 ;; esac
test "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$RCONFIG_APP_IMAGE")" = "$GITHUB_SHA"
test "$(sudo cat /etc/rconfig-v8-custom/provisioned-v1)" = production-config-v1
test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = "true 2"

compose() {
    sudo env RCONFIG_APP_IMAGE="$RCONFIG_APP_IMAGE" RCONFIG_DB_IMAGE="$RCONFIG_DB_IMAGE" \
        RCONFIG_REDIS_IMAGE="$RCONFIG_REDIS_IMAGE" docker compose --env-file /dev/null \
        -f compose.production.yaml -f compose.production-bootstrap.yaml -f compose.production-roles.yaml \
        --profile infra --profile bootstrap --profile roles "$@"
}
test "$(compose ps --status running --services | sort | paste -sd ' ' -)" = "db redis"
compose config --format json | python3 -c '
import json, sys
c = json.load(sys.stdin)
assert c["name"] == "rconfig-v8-custom"
assert set(c["services"]) == {"db","redis","bootstrap","app","horizon","scheduler"}
assert c["networks"]["backend"]["internal"] is True
for name in ("app","horizon","scheduler"):
    role = c["services"][name]
    assert role["profiles"] == ["roles"] and role["pull_policy"] == "never"
    assert role["restart"] == "no" and role["read_only"]
    assert role["user"] == ("0:0" if name == "app" else "1000:33")
    assert role["cap_drop"] == ["ALL"]
    assert set(role.get("cap_add",[])) == ({"CHOWN","DAC_OVERRIDE","KILL","NET_BIND_SERVICE","SETGID","SETUID"} if name == "app" else set())
    assert role["stop_signal"] == ("SIGWINCH" if name == "app" else "SIGTERM")
    assert role["command"] == [name] and not role.get("secrets")
    assert role["environment"] == {"RCONFIG_PRODUCTION_RUNTIME":"dormant-v1"}
    assert role["healthcheck"]["test"]
    assert set(role["networks"]) == {"backend"} and not role.get("ports")
    assert set(role["depends_on"]) == {"db","redis"}
    assert all(v["condition"] == "service_healthy" for v in role["depends_on"].values())
    mounts = {m["target"]:m for m in role["volumes"]}
    assert set(mounts) == {"/var/www/html/rconfig/.env","/var/www/html/rconfig/storage"}
    assert mounts["/var/www/html/rconfig/.env"]["read_only"]
    assert mounts["/var/www/html/rconfig/storage"]["volume"]["nocopy"]
print("PRODUCTION_ROLES_COMPOSE_CONTRACT=PASS")
'

# Reuse the production bootstrap result, but never its admin credential mount.
for role in app horizon scheduler; do
    compose run --rm --no-deps -T "$role" "$role" --check |
        grep -Fx "PRODUCTION_ROLE_PREFLIGHT=PASS ($role)"
done
status=0
output="$(compose run --rm --no-deps -T -e APP_DEBUG=true horizon horizon --check 2>&1)" || status=$?
test "$status" -ne 0
grep -Fq 'ambient configuration override' <<<"$output"
echo 'PRODUCTION_ROLE_OVERRIDE_REFUSED=PASS'

app_image_id="$(docker image inspect -f '{{.Id}}' "$RCONFIG_APP_IMAGE")"
verify_roles() {
    local role id signal
    test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = "true 5"
    test "$(compose ps --status running --services | sort | paste -sd ' ' -)" = "app db horizon redis scheduler"
    for role in app horizon scheduler; do
        id="$(compose ps -q "$role")"
        signal=SIGTERM
        if [[ "$role" == app ]]; then signal=SIGWINCH; fi
        test "$(docker inspect -f '{{.Image}} {{.State.Health.Status}} {{.Config.StopSignal}}' "$id")" = "$app_image_id healthy $signal"
        docker inspect "$id" | python3 -c '
import json,sys
d=json.load(sys.stdin)[0]
assert d["HostConfig"]["ReadonlyRootfs"]
assert not d["HostConfig"].get("PortBindings")
assert any(s.startswith("no-new-privileges") for s in d["HostConfig"]["SecurityOpt"])
assert set(d["NetworkSettings"]["Networks"]) == {"rconfig-v8-custom_backend"}
m={x["Destination"]:x for x in d["Mounts"]}
assert not any(x.startswith("/run/secrets/") or x.endswith("docker.sock") for x in m)
assert m["/var/www/html/rconfig/.env"]["RW"] is False
assert m["/var/www/html/rconfig/storage"]["Name"] == "rconfig-v8-custom_storage"
'
        if [[ "$role" == app ]]; then
            test "$(docker exec "$id" cat /proc/1/comm)" = apache2
            docker top "$id" -eo pid,uid,gid,comm | awk '$1 ~ /^[0-9]+$/ && $2 == 1000 && $3 == 33 && $4 == "apache2" { found=1 } END { exit !found }'
            docker exec --user 1000:33 "$id" sh -ec '
                code=$(curl --max-time 5 -sS -o /dev/null -w "%{http_code}" http://127.0.0.1/)
                test "$code" = 200 || test "$code" = 302
            '
        else
            test "$(docker exec "$id" cat /proc/1/comm)" = php
            docker exec "$id" awk '/^Uid:/ { u=($2==1000 && $3==1000) } /^Gid:/ { g=($2==33 && $3==33) } END { exit !(u && g) }' /proc/1/status
        fi
        echo "PRODUCTION_ROLE_HEALTHY=PASS ($role)"
    done
    docker exec --user 1000:33 "$(compose ps -q horizon)" php artisan horizon:status --no-interaction
}
fingerprint() {
    # Never print the application key, user hash, or combined fingerprint.
    docker exec --user 1000:33 "$(compose ps -q horizon)" php -r '
        require "vendor/autoload.php";
        Illuminate\Support\Env::disablePutenv();
        $app=require "bootstrap/app.php";
        $app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
        $db=Illuminate\Support\Facades\DB::class;
        $migration=$db::table("migrations")->orderBy("migration")->pluck("migration")->all();
        $users=$db::table("users")->orderBy("id")->get(["id","email","password"])->all();
        $marker=stat(storage_path(".production-bootstrap-complete"));
        echo hash("sha256",serialize([$migration,$users,config("app.key"),$marker["dev"],$marker["ino"]]));
    '
}
wait_tick() {
    local id log
    id="$(compose ps -q scheduler)"
    for ((i=0;i<45;i++)); do
        log="$(docker logs "$id" 2>&1)"
        if grep -Eq 'No scheduled commands are ready to run|Running \[' <<<"$log"; then
            echo "PRODUCTION_SCHEDULER_TICK=PASS"
            return
        fi
        sleep 2
    done
    echo "Scheduler process did not emit a tick" >&2
    return 1
}
wait_empty() {
    local id
    id="$(compose ps -q horizon)"
    for ((i=0;i<30;i++)); do
        if docker exec --user 1000:33 "$id" php -r '
            require "vendor/autoload.php";
            Illuminate\Support\Env::disablePutenv();
            $app=require "bootstrap/app.php";
            $app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
            foreach(config("horizon.environments.production",[]) as $supervisor){
                foreach($supervisor["queue"] as $name){
                    if((int) Illuminate\Support\Facades\Queue::connection($supervisor["connection"])->size($name)!==0){exit(1);}
                }
            }
        '; then
            echo 'PRODUCTION_QUEUES_EMPTY=PASS'
            return
        fi
        sleep 2
    done
    return 1
}
stop_roles() {
    local before
    compose stop scheduler
    wait_empty
    compose stop horizon
    compose stop app
    for role in scheduler horizon app; do
        before="$(compose ps -a -q "$role")"
        test "$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}' "$before")" = "exited 0 false"
        echo "PRODUCTION_ROLE_ORDERLY_STOP=PASS ($role)"
    done
    test "$(docker network inspect -f '{{.Internal}} {{len .Containers}}' rconfig-v8-custom_backend)" = "true 2"
}

compose up -d --wait --wait-timeout 180 app horizon scheduler
verify_roles
wait_tick
before="$(fingerprint)"
test "${#before}" -eq 64
declare -A old_ids
for role in app horizon scheduler; do old_ids[$role]="$(compose ps -q "$role")"; done
stop_roles
compose up -d --no-deps --force-recreate --wait --wait-timeout 180 app horizon scheduler
verify_roles
for role in app horizon scheduler; do test "$(compose ps -q "$role")" != "${old_ids[$role]}"; done
after="$(fingerprint)"
test "$before" = "$after"
unset before after
echo 'PRODUCTION_ROLE_RECREATION_PERSISTENCE=PASS'
stop_roles
echo 'PRODUCTION_ROLES_INTEGRATION=PASS'
