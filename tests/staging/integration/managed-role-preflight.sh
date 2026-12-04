#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Hosted CI only, no service launches, no real secrets or data.
set -euo pipefail
test "${RUNNER_ENVIRONMENT:-}" = github-hosted
test "${GITHUB_ACTIONS:-}" = true
image=rconfig-custom-ci:smoke
fixture=$(mktemp -d "$RUNNER_TEMP/f02-managed-role.XXXXXXXX")
cleanup() {
    sudo rm -f -- "$fixture/env" "$fixture/env-bad" "$fixture/approval" "$fixture/bootstrap"
    sudo rmdir -- "$fixture/published/nested" "$fixture/published" "$fixture/nested" "$fixture"
}
trap cleanup EXIT
mkdir -p "$fixture/published/nested" "$fixture/nested"
printf 'staging-bootstrap-v1\n' > "$fixture/bootstrap"
printf 'managed-synthetic-reviewed-v1\n' > "$fixture/approval"
{
    printf '%s\n' \
        'APP_ENV=production' 'APP_DEBUG=false' 'MAIL_MAILER=log' \
        'DB_CONNECTION=mysql' 'DB_HOST=db' 'DB_PORT=3306' \
        'DB_DATABASE=rconfig_staging' 'DB_USERNAME=rconfig_staging' \
        'REDIS_HOST=redis' 'REDIS_PORT=6379' 'QUEUE_CONNECTION=redis' \
        'CACHE_DRIVER=redis' 'SESSION_DRIVER=redis' \
        'RCONFIG_F02_RUNTIME_ENABLED=true' 'RCONFIG_F02_QUEUE_ENABLED=true' \
        'RCONFIG_F02_RECEIPT_ACCEPTANCE_ENABLED=true' 'RCONFIG_F02_FINALIZATION_APPROVED=true' \
        'RCONFIG_F02_TRUSTED_DELIVERY_REQUIRED=true' \
        'RCONFIG_EXTERNAL_BACKUP_INTAKE_ROOT=/run/rconfig-f02/published' \
        'RCONFIG_F02_NATIVE_DIGEST_BINARY=/usr/local/libexec/rconfig-f02-safe-digest' \
        'RCONFIG_F02_MAX_DIGEST_BYTES=104857600' \
        'RCONFIG_F02_CATCHUP_ENABLED=false' 'RCONFIG_F02_CATCHUP_EPOCH='
    printf 'APP_KEY=base64:%043d=\n' 0
    printf 'DB_PASSWORD=%064d\n' 0
    printf 'REDIS_PASSWORD=%064d\n' 0
    printf 'RCONFIG_F02_PUBLISHER_PUBLIC_KEY=base64:%043d=\n' 0
    printf 'RCONFIG_F02_RECEIPT_HMAC_KEY=base64:%043d=\n' 0
} > "$fixture/env"
sed 's/^RCONFIG_F02_TRUSTED_DELIVERY_REQUIRED=true$/RCONFIG_F02_TRUSTED_DELIVERY_REQUIRED=false/' \
    "$fixture/env" > "$fixture/env-bad"
sudo chown 0:33 "$fixture/env" "$fixture/env-bad" "$fixture/published"
sudo chmod 0640 "$fixture/env" "$fixture/env-bad"
sudo chmod 0750 "$fixture/published"
sudo chown 0:0 "$fixture/approval" "$fixture/bootstrap"
sudo chmod 0444 "$fixture/approval" "$fixture/bootstrap"

base=(timeout 30 docker run --rm --network none --read-only --security-opt no-new-privileges
      --tmpfs /tmp:rw,nosuid,nodev,noexec,mode=1777
      --entrypoint /usr/local/bin/staging-role-entrypoint.sh
      --mount "type=bind,source=$fixture/bootstrap,target=/var/www/html/rconfig/storage/.staging-bootstrap-complete,readonly")
env_mount=(--mount "type=bind,source=$fixture/env,target=/var/www/html/rconfig/.env,readonly")
approve=(--mount "type=bind,source=$fixture/approval,target=/run/secrets/staging_f02_managed_approval,readonly")
reader=(--mount "type=bind,source=$fixture/published,target=/run/rconfig-f02/published,readonly")

refuse() {
    local output
    if output=$("$@" 2>&1); then
        echo 'Unexpected managed role acceptance' >&2
        exit 1
    fi
    if ! grep -Fq 'staging role refused:' <<< "$output"; then
        echo 'Managed role negative check did not reach the launcher' >&2
        exit 1
    fi
}
for role in app scheduler; do
    "${base[@]}" "${env_mount[@]}" "${approve[@]}" "$image" "$role" --managed-check
    refuse "${base[@]}" "${env_mount[@]}" "${approve[@]}" "${reader[@]}" "$image" "$role" --managed-check
done
"${base[@]}" "${env_mount[@]}" "${approve[@]}" "${reader[@]}" "$image" horizon --managed-check
refuse "${base[@]}" "${env_mount[@]}" "${reader[@]}" "$image" horizon --managed-check
refuse "${base[@]}" "${env_mount[@]}" "${reader[@]}" \
    --mount "type=bind,source=$fixture/approval,target=/run/secrets/staging_f02_managed_approval" \
    "$image" horizon --managed-check
refuse "${base[@]}" "${env_mount[@]}" "${approve[@]}" "$image" horizon --managed-check
refuse "${base[@]}" "${env_mount[@]}" "${approve[@]}" \
    --mount "type=bind,source=$fixture/published,target=/run/rconfig-f02/published" \
    "$image" horizon --managed-check
refuse "${base[@]}" "${env_mount[@]}" "${approve[@]}" "${reader[@]}" \
    --mount "type=bind,source=$fixture/nested,target=/run/rconfig-f02/published/nested,readonly" \
    "$image" horizon --managed-check
refuse "${base[@]}" "${env_mount[@]}" "${approve[@]}" "${reader[@]}" \
    --env RCONFIG_CUSTOM_BACKUP_NOTIFICATIONS_ENABLED=true "$image" horizon --managed-check
refuse "${base[@]}" "${env_mount[@]}" "${approve[@]}" "${reader[@]}" \
    --env RCONFIG_F02_RECEIPT_HMAC_KEY=synthetic "$image" horizon --managed-check
refuse "${base[@]}" "${approve[@]}" "${reader[@]}" \
    --mount "type=bind,source=$fixture/env-bad,target=/var/www/html/rconfig/.env,readonly" \
    "$image" horizon --managed-check
refuse "${base[@]}" "${env_mount[@]}" "${approve[@]}" "${reader[@]}" "$image" horizon --check
# A launch invocation without approval must stop at the guard, never start Horizon.
refuse "${base[@]}" "${env_mount[@]}" "${reader[@]}" "$image" horizon --managed
printf '%s\n' 'F02_MANAGED_ROLE_MOUNTS_AND_APPROVAL_OK (NO_SERVICE_START)'
