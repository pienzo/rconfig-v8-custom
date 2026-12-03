<?php

return [
    // Private read-only mount configured by the deployer, never through an API.
    // Empty root means on-disk previews are disabled.
    'intake_root' => env('RCONFIG_EXTERNAL_BACKUP_INTAKE_ROOT', ''),
    // OFF until trusted F02 upload-finalization and descriptor handoff pass staging.
    'receipt_acceptance_enabled' => (bool) env('RCONFIG_F02_RECEIPT_ACCEPTANCE_ENABLED', false),
    'receipt_hmac_key' => env('RCONFIG_F02_RECEIPT_HMAC_KEY', ''),
    // Strict operational acceptance must require trusted publication. OFF only
    // for the existing gated compatibility/synthetic path until publisher approval.
    'trusted_delivery_required' => env('RCONFIG_F02_TRUSTED_DELIVERY_REQUIRED', false),
    // Ed25519 verification key only. The private key belongs to the publisher.
    'publisher_public_key' => env('RCONFIG_F02_PUBLISHER_PUBLIC_KEY', ''),
    // Dormant until receipt acceptance and a reviewed staging deployment.
    'finalization_approved' => env('RCONFIG_F02_FINALIZATION_APPROVED', false),
    'runtime_enabled' => (bool) env('RCONFIG_F02_RUNTIME_ENABLED', false),
    'queue_enabled' => (bool) env('RCONFIG_F02_QUEUE_ENABLED', false),
    // Opt-in only. Rotate this nonsecret epoch on re-enable or runtime policy
    // changes; a new epoch seeds only the current minute.
    'catchup_enabled' => env('RCONFIG_F02_CATCHUP_ENABLED', false),
    'catchup_epoch' => env('RCONFIG_F02_CATCHUP_EPOCH', ''),
    // Built into the custom image. Not configurable by an API user.
    'safe_digest_binary' => env('RCONFIG_F02_NATIVE_DIGEST_BINARY', '/usr/local/libexec/rconfig-f02-safe-digest'),
    // Initial cap; any higher limit requires bounded-I/O staging evidence.
    'max_digest_bytes' => (int) env('RCONFIG_F02_MAX_DIGEST_BYTES', 104857600),
];
