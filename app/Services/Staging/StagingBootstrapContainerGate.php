<?php

namespace App\Services\Staging;

/**
 * Fail-closed gate for explicit, separate, unprivileged bootstrap profiles.
 *
 * This only verifies local PHP/configuration/filesystem invariants. A future
 * one-shot operator entrypoint MUST separately prove image identity, isolated
 * network egress, exclusive host roles and consistent tested recovery state.
 */
final class StagingBootstrapContainerGate implements StagingBootstrapRuntimeGate
{
    private readonly string|false $initialEnvFingerprint;
    private readonly string $initialKeyFingerprint;

    public function __construct(private readonly BootstrapProfile $profile = BootstrapProfile::Staging)
    {
        $env = $this->envPath();
        $key = config('app.key');

        // In-memory digests only; never include the APP_KEY or digest in logs.
        $this->initialEnvFingerprint = $this->protectedFile($env) ? @hash_file('sha256', $env) : false;
        $this->initialKeyFingerprint = is_string($key) ? hash('sha256', $key) : '';
    }

    public function redisIndicesValid(): bool
    {
        return config('database.redis.client') === 'predis'
            && config('database.redis.default.host') === 'redis'
            && config('database.redis.cache.host') === 'redis'
            && (string) config('database.redis.default.port') === '6379'
            && (string) config('database.redis.cache.port') === '6379'
            && (string) config('database.redis.default.database') === '0'
            && (string) config('database.redis.cache.database') === '1'
            && config('queue.connections.redis.connection') === 'default'
            && config('cache.stores.redis.connection') === 'cache';
    }

    public function permitted(): bool
    {
        if (PHP_SAPI !== 'cli'
            || ! function_exists('posix_geteuid')
            || posix_geteuid() !== 1000
            || posix_getegid() !== 33
            || getenv('IS_DOCKER') !== 'true'
            || ! $this->profileIdentityValid()
            || config('app.env') !== 'production'
            || config('app.debug') !== false
            || config('database.default') !== 'mysql'
            || config('database.connections.mysql.driver') !== 'mysql'
            || config('database.connections.mysql.host') !== 'db'
            || (string) config('database.connections.mysql.port') !== '3306'
            || config('database.connections.mysql.database') !== $this->profile->database()
            || config('database.connections.mysql.username') !== $this->profile->databaseUser()
            || (string) config('database.connections.mysql.unix_socket') !== ''
            || ! $this->redisIndicesValid()
            || config('queue.default') !== 'redis'
            || config('cache.default') !== 'redis'
            || config('session.driver') !== 'redis'
            || config('rConfig.f02_queue_enabled', true) !== false
            // Current provision-env.sh omits MAIL_MAILER=log. The existing VM
            // will therefore REFUSE until that separate config gate is reviewed.
            || config('mail.default') !== 'log') {
            return false;
        }

        // Process-level overrides can supersede the protected .env file.
        foreach ([
            'APP_KEY', 'APP_ENV', 'APP_DEBUG', 'DB_CONNECTION', 'DB_HOST',
            'DB_PORT', 'DB_DATABASE', 'DB_USERNAME', 'DB_PASSWORD', 'DB_SOCKET',
            'REDIS_HOST', 'REDIS_PORT', 'REDIS_PASSWORD', 'REDIS_DB',
            'REDIS_CACHE_DB', 'QUEUE_CONNECTION', 'CACHE_DRIVER',
            'SESSION_DRIVER', 'RCONFIG_F02_QUEUE_ENABLED', 'MAIL_MAILER',
        ] as $key) {
            if (getenv($key) !== false) {
                return false;
            }
        }

        $dbPassword = config('database.connections.mysql.password');
        $redisPassword = config('database.redis.default.password');
        $key = config('app.key');

        if (! is_string($dbPassword)
            || preg_match('/\A[0-9a-fA-F]{64}\z/D', $dbPassword) !== 1
            || ! is_string($redisPassword)
            || preg_match('/\A[0-9a-fA-F]{64}\z/D', $redisPassword) !== 1
            || config('database.redis.cache.password') !== $redisPassword
            || ! is_string($key)
            || preg_match('/\Abase64:[A-Za-z0-9+\/]{43}=\z/D', $key) !== 1
            || $this->initialEnvFingerprint === false
            || ! $this->protectedFile($this->envPath())
            || ! $this->protectedFile($this->profile->adminFile())) {
            return false;
        }

        $currentEnvFingerprint = @hash_file('sha256', $this->envPath());

        return is_string($currentEnvFingerprint)
            && hash_equals($this->initialEnvFingerprint, $currentEnvFingerprint)
            && hash_equals($this->initialKeyFingerprint, hash('sha256', $key));
    }

    public function attemptClaimed(): bool
    {
        if (! $this->permitted()
            || ($this->profile === BootstrapProfile::Production
                && getenv('RCONFIG_PRODUCTION_BOOTSTRAP_APPROVAL') !== 'operator-reviewed-v1')) {
            return false;
        }

        $storage = storage_path();
        $attempt = $storage . '/' . $this->profile->attemptDirectory();
        $marker = $storage . '/' . $this->profile->completionMarker();
        clearstatcache(true, $attempt);
        $mode = @fileperms($attempt);

        return $storage === base_path('storage')
            && is_dir($storage)
            && ! is_link($storage)
            && realpath($storage) === $storage
            && is_dir($attempt)
            && ! is_link($attempt)
            && realpath($attempt) === $attempt
            && fileowner($attempt) === 1000
            && filegroup($attempt) === 33
            && $mode !== false
            && ($mode & 0777) === 0700
            && $this->profile->foreignMarkersAbsent($storage)
            && is_writable($attempt)
            && ! file_exists($marker)
            && ! is_link($marker);
    }

    public function replacementPassword(): ?string
    {
        if (! $this->permitted()) {
            return null;
        }

        $value = @file_get_contents($this->profile->adminFile());

        if (! is_string($value)
            || preg_match('/\A[0-9a-fA-F]{64}\n\z/D', $value) !== 1) {
            return null;
        }

        return substr($value, 0, 64);
    }

    public function postflightReady(): bool
    {
        if (! $this->permitted()) {
            return false;
        }

        $storage = storage_path();
        $data = $storage . '/app/rconfig/data';
        $cache = base_path('bootstrap/cache');
        $marker = $storage . '/' . $this->profile->completionMarker();
        clearstatcache(true, $data);

        if ($storage !== base_path('storage')
            || ! is_dir($storage)
            || is_link($storage)
            || realpath($storage) !== $storage
            || ! is_writable($storage)
            || ! $this->profile->foreignMarkersAbsent($storage)
            || ! is_dir($data)
            || is_link($data)
            || (fileperms($data) & 0777) !== 0750
            || ! is_dir($cache)
            || is_link($cache)
            || ! is_writable($cache)
            || file_exists($marker)
            || is_link($marker)) {
            return false;
        }

        foreach ([
            'default.yml', 'ios-ssh-enable.yml', 'ios-ssh-noenable.yml',
            'ios-telnet-enable.yml', 'ios-telnet-noenable.yml',
        ] as $template) {
            $file = $storage . '/app/rconfig/templates/' . $template;

            if (! is_file($file) || is_link($file) || filesize($file) === 0) {
                return false;
            }
        }

        return $this->permitted();
    }

    private function profileIdentityValid(): bool
    {
        if ($this->profile === BootstrapProfile::Staging) {
            return getenv('RCONFIG_STAGING_BOOTSTRAP') === 'core-synthetic-v1'
                && getenv('RCONFIG_PRODUCTION_BOOTSTRAP') === false;
        }

        if (getenv('RCONFIG_PRODUCTION_BOOTSTRAP') !== 'production-first-install-v1'
            || getenv('RCONFIG_STAGING_BOOTSTRAP') !== false
            || config('app.force_https') !== true
            || ! str_starts_with((string) config('app.url'), 'https://')
            || config('session.secure') !== true) {
            return false;
        }

        foreach ([
            'external-backups.runtime_enabled',
            'external-backups.queue_enabled',
            'external-backups.receipt_acceptance_enabled',
            'external-backups.finalization_approved',
            'external-backups.trusted_delivery_required',
            'external-backups.catchup_enabled',
            'custom-backup-notifications.enabled',
            'custom-backup-notifications.local_presence_enabled',
            'rconfig-native-backup-notifications.enabled',
            'rconfig-telegram.enabled',
            'rconfig-backup-email.enabled',
            'rconfig-whatsapp.enabled',
            'rconfig-whatsapp.policy_approved',
            'rconfig-whatsapp.presence_policy_approved',
            'local-backup-presence.runtime_enabled',
            'local-backup-presence.queue_enabled',
            'local-backup-presence.scheduler_enabled',
            'local-backup-presence.dispatch_enabled',
            'local-backup-presence.catchup_enabled',
            'local-backup-presence.activation_api_enabled',
            'local-backup-presence.manual_probe_enabled',
            'local-backup-presence.manual_dispatch_enabled',
            'local-backup-presence.manual_api_enabled',
        ] as $flag) {
            if (config($flag) !== false) {
                return false;
            }
        }

        foreach ([
            'external-backups.intake_root',
            'external-backups.publisher_public_key',
            'external-backups.receipt_hmac_key',
            'external-backups.catchup_epoch',
        ] as $key) {
            if (config($key) !== '') {
                return false;
            }
        }

        return config('local-backup-presence.roots') === [];
    }

    private function envPath(): string
    {
        if ($this->profile === BootstrapProfile::Production
            && getenv('RCONFIG_PORTABLE_CONFIG') === 'portable-v1') {
            return '/run/rconfig-config/.env';
        }

        return base_path('.env');
    }

    private function protectedFile(string $path): bool
    {
        clearstatcache(true, $path);

        return is_file($path)
            && ! is_link($path)
            && is_readable($path)
            && fileowner($path) === 0
            && filegroup($path) === 33
            && (fileperms($path) & 0777) === 0640;
    }
}
