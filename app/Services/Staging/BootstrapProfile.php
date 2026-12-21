<?php

namespace App\Services\Staging;

/**
 * Explicit first-install profiles. Existing staging callers remain synthetic.
 */
enum BootstrapProfile
{
    case Staging;
    case Production;

    public function database(): string
    {
        return $this === self::Staging ? 'rconfig_staging' : 'rconfig';
    }

    public function databaseUser(): string
    {
        return $this === self::Staging ? 'rconfig_staging' : 'rconfig_app';
    }

    public function adminFile(): string
    {
        return $this === self::Staging ? '/run/secrets/staging_admin_password' : '/run/secrets/admin_password';
    }

    public function adminName(): string
    {
        return $this === self::Staging ? 'Staging administrator' : 'rConfig administrator';
    }

    public function adminEmail(): string
    {
        return $this === self::Staging ? 'staging-admin@example.invalid' : 'rconfig-admin@example.invalid';
    }

    public function attemptDirectory(): string
    {
        return $this === self::Staging ? '.staging-bootstrap-attempt' : '.production-bootstrap-attempt';
    }

    public function completionMarker(): string
    {
        return $this === self::Staging ? '.staging-bootstrap-complete' : '.production-bootstrap-complete';
    }

    public function completionContent(): string
    {
        return $this === self::Staging ? 'staging-bootstrap-v1' : 'production-bootstrap-v1';
    }

    public function other(): self
    {
        return $this === self::Staging ? self::Production : self::Staging;
    }

    public function foreignMarkersAbsent(string $storage): bool
    {
        foreach ([$this->other()->attemptDirectory(), $this->other()->completionMarker()] as $name) {
            $path = $storage . '/' . $name;
            if (file_exists($path) || is_link($path)) {
                return false;
            }
        }

        return true;
    }
}
