<?php

// Shared exact dormant/managed production dotenv contract. Bootstrap is dormant by default. Entrypoints supply
// their own fail-closed productionRequire function and explicit ambient allowlist.
function productionManagedKey(string $value): bool
{
    if (preg_match('/\Abase64:[A-Za-z0-9+\/]{43}=\z/D', $value) !== 1) {
        return false;
    }
    $raw = base64_decode(substr($value, 7), true);

    return is_string($raw) && strlen($raw) === 32 && base64_encode($raw) === substr($value, 7);
}

function productionEnvPath(string $root): string
{
    $profile = getenv('RCONFIG_PORTABLE_CONFIG');
    if ($profile === false) {
        return $root . '/.env';
    }

    $directory = '/run/rconfig-config';
    $files = getenv('RCONFIG_PRODUCTION_RUNTIME') === 'managed-v1'
        ? ['.', '..', '.env', 'managed_runtime_approval'] : ['.', '..', '.env'];
    productionRequire($profile === 'portable-v1'
        && ! file_exists($root . '/.env') && ! is_link($root . '/.env')
        && is_dir($directory) && ! is_link($directory) && realpath($directory) === $directory
        && fileowner($directory) === 0 && filegroup($directory) === 33
        && (fileperms($directory) & 0777) === 0750
        && scandir($directory) === $files, 'protected portable dotenv directory required');
    $mounts = file('/proc/self/mountinfo', FILE_IGNORE_NEW_LINES);
    productionRequire(is_array($mounts), 'portable mount inventory unavailable');
    $count = 0;
    foreach ($mounts as $line) {
        $fields = explode(' ', $line);
        $target = $fields[4] ?? '';
        productionRequire(! str_starts_with($target, $directory . '/'), 'nested portable configuration mount forbidden');
        if ($target === $directory) {
            productionRequire(in_array('ro', explode(',', $fields[5] ?? ''), true), 'portable configuration must be read-only');
            $count++;
        }
    }
    productionRequire($count === 1, 'explicit portable configuration mount required');

    return $directory . '/.env';
}

function productionConfigFingerprint(string $root, array $allowedAmbient, bool $managed = false): string
{
    $envPath = productionEnvPath($root);
    if (getenv('RCONFIG_PORTABLE_CONFIG') === 'portable-v1') {
        productionRequire(! $managed || getenv('RCONFIG_PRODUCTION_RUNTIME') === 'managed-v1',
            'explicit portable managed profile required');
        $allowedAmbient[] = 'RCONFIG_PORTABLE_CONFIG';
    }
    // Refuse ambient settings before Laravel loads any providers. The approved
    // dotenv has no arbitrary extension points at first installation.
    $keys = array_merge(array_keys(getenv()), array_keys($_ENV), array_keys($_SERVER));
    foreach ($keys as $key) {
        if (in_array($key, $allowedAmbient, true)) {
            continue;
        }
        productionRequire(preg_match('/^(APP_|ASSET_|DB_|REDIS_|RCONFIG_|MAIL_|CACHE_|SESSION_|QUEUE_|HORIZON_|HEALTHCHECK_|SECURITY_CHECK_|BROADCAST_|LARAVEL_|LOG_|AUTH_|BCRYPT_|HASH_|FILESYSTEM_|TIMEZONE$)/', (string) $key) !== 1, 'ambient configuration override');
    }

    productionRequire(is_file($envPath) && ! is_link($envPath) && is_readable($envPath)
        && fileowner($envPath) === 0 && filegroup($envPath) === 33
        && (fileperms($envPath) & 0777) === 0640 && filesize($envPath) <= 8192, 'protected configuration or credential missing');

    $dotenv = file_get_contents($envPath);
    productionRequire(is_string($dotenv), 'dotenv unavailable');
    productionRequire(preg_match('/^APP_URL=https:\/\/([a-z0-9.-]{1,253})(?::([1-9][0-9]{0,4}))?$/m', $dotenv, $url) === 1, 'HTTPS origin required');
    foreach (explode('.', $url[1]) as $label) {
        productionRequire(preg_match('/\A[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\z/D', $label) === 1, 'invalid HTTPS hostname');
    }
    productionRequire(preg_match('/\A[0-9.]+\z/D', $url[1]) !== 1
        || filter_var($url[1], FILTER_VALIDATE_IP, FILTER_FLAG_IPV4) !== false, 'invalid HTTPS IPv4 address');
    productionRequire(! isset($url[2]) || (int) $url[2] <= 65535, 'invalid HTTPS port');
    productionRequire(preg_match('/^TIMEZONE=([A-Za-z0-9_+-]+(?:\/[A-Za-z0-9_+-]+)*)$/m', $dotenv, $timezone) === 1, 'timezone required');
    new DateTimeZone($timezone[1]);

    // Exact format of docker/production/provision.py. Only the five
    // validated per-install values are masked. Never print the dotenv.
    $expected = <<<'ENV'
APP_NAME="rConfig V8 Custom"
APP_ENV=production
APP_KEY=<protected>
APP_DEBUG=false
APP_URL=<origin>
APP_FORCE_HTTPS=true
TIMEZONE=<timezone>
APP_DIR_PATH=/var/www/html/rconfig
LOG_CHANNEL=daily
LOG_LEVEL=warning
MAIL_MAILER=log
DB_CONNECTION=mysql
DB_HOST=db
DB_PORT=3306
DB_DATABASE=rconfig
DB_USERNAME=rconfig_app
DB_PASSWORD=<protected>
BROADCAST_DRIVER=log
CACHE_DRIVER=redis
CACHE_PREFIX=rconfig_custom
QUEUE_CONNECTION=redis
SESSION_DRIVER=redis
SESSION_LIFETIME=120
SESSION_SECURE_COOKIE=true
REDIS_HOST=redis
REDIS_PORT=6379
REDIS_PASSWORD=<protected>
REDIS_DB=0
REDIS_CACHE_DB=1
HORIZON_PREFIX=rconfig_custom_horizon:
HORIZON_MIN_PROCESS=1
HORIZON_MAX_PROCESS=1
HORIZON_DEFAULT_MAX_PROCESS=1
HEALTHCHECK_PING_ENABLED=false
HEALTHCHECK_OFFLINE_MODE=true
HEALTHCHECK_AIR_GAPPED=true
SECURITY_CHECK_SCHEDULE=false
RCONFIG_CONFIG_FILE_MODE=0440
RCONFIG_CONFIG_DIR_MODE=0750
RCONFIG_EXTERNAL_BACKUP_INTAKE_ROOT=
RCONFIG_F02_PUBLISHER_PUBLIC_KEY=
RCONFIG_F02_RECEIPT_HMAC_KEY=
RCONFIG_F02_CATCHUP_EPOCH=
RCONFIG_F02_RUNTIME_ENABLED=false
RCONFIG_F02_QUEUE_ENABLED=false
RCONFIG_F02_RECEIPT_ACCEPTANCE_ENABLED=false
RCONFIG_F02_FINALIZATION_APPROVED=false
RCONFIG_F02_TRUSTED_DELIVERY_REQUIRED=false
RCONFIG_F02_CATCHUP_ENABLED=false
RCONFIG_CUSTOM_BACKUP_NOTIFICATIONS_ENABLED=false
RCONFIG_NATIVE_BACKUP_NOTIFICATIONS_ENABLED=false
RCONFIG_LOCAL_PRESENCE_NOTIFICATIONS_ENABLED=false
RCONFIG_TELEGRAM_ENABLED=false
RCONFIG_BACKUP_EMAIL_ENABLED=false
RCONFIG_WHATSAPP_ENABLED=false
RCONFIG_WHATSAPP_POLICY_APPROVED=false
RCONFIG_WHATSAPP_PRESENCE_POLICY_APPROVED=false
ENV;
    if ($managed) {
        $expected = str_replace([
            "RCONFIG_EXTERNAL_BACKUP_INTAKE_ROOT=\n",
            "RCONFIG_F02_PUBLISHER_PUBLIC_KEY=\n",
            "RCONFIG_F02_RECEIPT_HMAC_KEY=\n",
            'RCONFIG_F02_RUNTIME_ENABLED=false',
            'RCONFIG_F02_QUEUE_ENABLED=false',
            'RCONFIG_F02_RECEIPT_ACCEPTANCE_ENABLED=false',
            'RCONFIG_F02_FINALIZATION_APPROVED=false',
            'RCONFIG_F02_TRUSTED_DELIVERY_REQUIRED=false',
        ], [
            "RCONFIG_EXTERNAL_BACKUP_INTAKE_ROOT=/run/rconfig-f02/published\n",
            "RCONFIG_F02_PUBLISHER_PUBLIC_KEY=<managed>\n",
            "RCONFIG_F02_RECEIPT_HMAC_KEY=<managed>\n",
            'RCONFIG_F02_RUNTIME_ENABLED=true',
            'RCONFIG_F02_QUEUE_ENABLED=true',
            'RCONFIG_F02_RECEIPT_ACCEPTANCE_ENABLED=true',
            'RCONFIG_F02_FINALIZATION_APPROVED=true',
            'RCONFIG_F02_TRUSTED_DELIVERY_REQUIRED=true',
        ], $expected);
    }
    $masked = preg_replace([
        '/^APP_KEY=base64:[A-Za-z0-9+\/]{43}=$/m',
        '/^DB_PASSWORD=[0-9a-f]{64}$/m',
        '/^REDIS_PASSWORD=[0-9a-f]{64}$/m',
        '/^APP_URL=[^\r\n]+$/m',
        '/^TIMEZONE=[^\r\n]+$/m',
    ], ['APP_KEY=<protected>', 'DB_PASSWORD=<protected>', 'REDIS_PASSWORD=<protected>', 'APP_URL=<origin>', 'TIMEZONE=<timezone>'], $dotenv, -1, $replacements);
    if ($managed) {
        foreach (['RCONFIG_F02_PUBLISHER_PUBLIC_KEY', 'RCONFIG_F02_RECEIPT_HMAC_KEY'] as $name) {
            productionRequire(preg_match('/^' . $name . '=([^\r\n]+)$/m', $dotenv, $match) === 1
                && productionManagedKey($match[1]), 'managed key format required');
            $masked = preg_replace('/^' . $name . '=[^\r\n]+$/m', $name . '=<managed>', $masked, -1, $count);
            productionRequire($count === 1, 'unexpected managed key layout');
        }
    }
    productionRequire($replacements === 5 && $masked === $expected . "\n", 'unexpected production dotenv layout');
    $envFingerprint = hash('sha256', $dotenv);
    unset($dotenv, $masked);

    return $envFingerprint;
}
