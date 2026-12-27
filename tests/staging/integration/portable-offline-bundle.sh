#!/usr/bin/env bash
# Disposable GitHub-hosted CI only. No registry publication or customer data.
set -euo pipefail
test "${GITHUB_ACTIONS:-}" = true
test "${RUNNER_ENVIRONMENT:-}" = github-hosted
[[ "${GITHUB_SHA:-}" =~ ^[0-9a-f]{40}$ ]]
test "$(git rev-parse HEAD)" = "$GITHUB_SHA"
root="$(git rev-parse --show-toplevel)"
fixture="$(mktemp -d)"
chmod 700 "$fixture"
cleanup() {
    git -C "$root" worktree remove "$fixture/source" || true
    rm -rf -- "$fixture"
}
trap cleanup EXIT
git worktree add --detach "$fixture/source" "$GITHUB_SHA"
id() { docker image inspect -f '{{.Id}}' "$1"; }
bundle="$fixture/bundle"
python3 -B "$fixture/source/docker/production/bundle.py" export \
    --source "$fixture/source" --revision "$GITHUB_SHA" --bundle "$bundle" \
    --app-id "$(id "$RCONFIG_APP_IMAGE")" --db-id "$(id "$RCONFIG_DB_IMAGE")" \
    --redis-id "$(id "$RCONFIG_REDIS_IMAGE")" --init-id "$(id "$RCONFIG_INIT_IMAGE")" \
    --sftp-id "$(id "$RCONFIG_SFTP_IMAGE")"
sums="$(sha256sum "$bundle/SHA256SUMS" | cut -d' ' -f1)"
containers() { docker ps -aq --no-trunc | sort; }
before="$(containers)"
candidate() { python3 -B "$bundle/bundle.py" "$@" --bundle "$bundle" --expected-sums-sha256 "$sums"; }
candidate verify
# Remove only the new bundle aliases, never tags from the test/build inputs.
# This forces load to recreate the exact portable references locally.
while IFS='=' read -r key tag; do
    [[ "$key" =~ ^RCONFIG_(APP|DB|REDIS|INIT|SFTP)_IMAGE$ ]]
    [[ "$tag" =~ ^rconfig-v8-custom-offline-(app|db|redis|init|sftp):sha-[0-9a-f]{64}$ ]]
    docker image rm "$tag" >/dev/null
    if docker image inspect "$tag" >/dev/null 2>&1; then exit 1; fi
done <"$bundle/images.env"
candidate load
candidate check-local
candidate prepare --destination "$fixture/deployment"
if candidate prepare --destination "$fixture/deployment"; then exit 1; fi
test "$before" = "$(containers)"
cmp "$bundle/images.env" "$fixture/deployment/images.env"
echo 'PORTABLE_OFFLINE_BUNDLE_AND_PREPARE=PASS'
# Both existing end-to-end tests now run from the exact distributed archive,
# with only imported immutable image aliases and no source checkout dependency.
cd "$fixture/deployment"
set -a
source ./images.env
set +a
bash -n tests/staging/integration/portable-managed.sh
bash tests/staging/integration/portable-managed.sh --image-contract-only
if RCONFIG_SFTP_IMAGE="$RCONFIG_REDIS_IMAGE" bash tests/staging/integration/portable-managed.sh --image-contract-only; then exit 1; fi
if RCONFIG_SFTP_IMAGE="rconfig-v8-custom-offline-sftp:sha-$(printf '%064d' 0)" bash tests/staging/integration/portable-managed.sh --image-contract-only; then exit 1; fi
test "$before" = "$(containers)"
bash -n tests/staging/integration/portable-first-install.sh
bash tests/staging/integration/portable-first-install.sh
RCONFIG_TEST_STORAGE=bind bash tests/staging/integration/portable-first-install.sh
echo 'PORTABLE_OFFLINE_BUNDLE_BOTH_PROFILES=PASS'
