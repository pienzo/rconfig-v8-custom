<?php

namespace App\Services\ExternalBackups;

/**
 * The unadmitted receipt path exists solely for historical isolated tests.
 * No operational profile (including local or staging) can opt into it.
 * Configuration approval is necessary, not proof of OS isolation or deployment.
 */
final class ExternalBackupOperationalPolicy
{
    public static function testing(): bool
    {
        return app()->environment('testing') && config('app.env') === 'testing';
    }

    public static function trustedConfigured(): bool
    {
        $encoded = config('external-backups.publisher_public_key', '');
        $key = is_string($encoded) && str_starts_with($encoded, 'base64:')
            ? base64_decode(substr($encoded, 7), true) : false;

        return config('external-backups.trusted_delivery_required', false) === true
            && function_exists('sodium_crypto_sign_verify_detached')
            && $key !== false && strlen($key) === 32
            && 'base64:' . base64_encode($key) === $encoded;
    }

    public static function activationAllowed(): bool
    {
        return self::trustedConfigured()
            || (self::testing() && config('external-backups.trusted_delivery_required', false) === false);
    }

    public static function runtimeAllowed(): bool
    {
        // Preserve the granular gate combinations used by the existing isolated
        // diagnostic/transaction tests. Operational callers need all gates.
        return self::testing() || (new ExternalBackupRuleActivation)->available();
    }
}
