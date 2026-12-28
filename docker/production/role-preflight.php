<?php

use App\Services\Staging\BootstrapProfile;
use App\Services\Staging\StagingBootstrapStateService;
use Illuminate\Contracts\Console\Kernel;
use Illuminate\Support\Env;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Redis;

function productionRequire(bool $ok, string $reason): void
{
    if (! $ok) {
        fwrite(STDERR, 'production role refused: ' . $reason . PHP_EOL);
        exit(1);
    }
}

ini_set('display_errors', '0');
ini_set('log_errors', '0');

$root = '/var/www/html/rconfig';
$role = $argv[1] ?? '';
$profile = getenv('RCONFIG_PRODUCTION_RUNTIME');
$managed = $profile === 'managed-v1';
productionRequire(PHP_SAPI === 'cli' && ($argv ?? []) === [__FILE__, $role]
    && in_array($role, ['app', 'horizon', 'scheduler'], true)
    && getcwd() === $root && posix_geteuid() === 1000 && posix_getegid() === 33
    && getenv('IS_DOCKER') === 'true'
    && in_array($profile, ['dormant-v1', 'managed-v1'], true), 'explicit unprivileged production identity required');

try {
    require __DIR__ . '/config-contract.php';
    $allowedAmbient = ['RCONFIG_PRODUCTION_RUNTIME'];
    $presence = getenv('RCONFIG_PRODUCTION_PRESENCE') === 'local-presence-v1';
    if ($presence) {
        $allowedAmbient[] = 'RCONFIG_PRODUCTION_PRESENCE';
    }
    $notifications = getenv('RCONFIG_PRODUCTION_NOTIFICATIONS') === 'notifications-v1';
    if ($notifications) {
        $allowedAmbient[] = 'RCONFIG_PRODUCTION_NOTIFICATIONS';
    }
    $https = getenv('RCONFIG_PRODUCTION_HTTPS');
    if ($https === 'direct-v1') {
        $bind = getenv('RCONFIG_HTTPS_BIND_IP');
        $port = getenv('RCONFIG_HTTPS_PORT');
        productionRequire($role === 'app' && is_string($bind)
            && filter_var($bind, FILTER_VALIDATE_IP, FILTER_FLAG_IPV4) !== false
            && (int) explode('.', $bind)[0] > 0 && (int) explode('.', $bind)[0] < 224
            && is_string($port) && preg_match('/\A[1-9][0-9]{0,4}\z/D', $port) === 1
            && (int) $port <= 65535, 'explicit HTTPS bind and port required');
        $allowedAmbient = array_merge($allowedAmbient, ['RCONFIG_PRODUCTION_HTTPS', 'RCONFIG_HTTPS_BIND_IP', 'RCONFIG_HTTPS_PORT']);
    }
    $envPath = productionEnvPath($root);
    $fingerprint = productionConfigFingerprint($root, $allowedAmbient, $managed);
    if ($managed) {
        $approval = getenv('RCONFIG_PORTABLE_CONFIG') === 'portable-v1'
            ? '/run/rconfig-config/managed_runtime_approval' : '/run/secrets/managed_runtime_approval';
        $expectedApproval = "managed-production-v1\n" . $fingerprint . "\n";
        productionRequire(is_file($approval) && ! is_link($approval) && fileowner($approval) === 0
            && filegroup($approval) === 0 && (fileperms($approval) & 0777) === 0444
            && filesize($approval) === strlen($expectedApproval)
            && file_get_contents($approval) === $expectedApproval, 'managed approval fingerprint mismatch');
    }

    $storage = $root . '/storage';
    $cache = $root . '/bootstrap/cache';
    productionRequire(is_dir($storage) && ! is_link($storage) && realpath($storage) === $storage
        && is_writable($storage) && is_dir($cache) && ! is_link($cache) && is_writable($cache)
        && ! file_exists($cache . '/config.php') && ! is_link($cache . '/config.php'), 'protected storage and uncached configuration required');

    // Verify the exact produced hard-link pair before booting Laravel. A
    // storage marker is an installation fence, not an attestation of the host.
    $attempt = $storage . '/.production-bootstrap-attempt';
    $marker = $storage . '/.production-bootstrap-complete';
    $prepared = $attempt . '/completion-marker.ready';
    productionRequire(is_dir($attempt) && ! is_link($attempt) && realpath($attempt) === $attempt
        && fileowner($attempt) === 1000 && filegroup($attempt) === 33
        && (fileperms($attempt) & 0777) === 0700, 'completed production bootstrap required');
    foreach ([$marker, $prepared] as $path) {
        productionRequire(is_file($path) && ! is_link($path) && fileowner($path) === 1000
            && filegroup($path) === 33 && (fileperms($path) & 0777) === 0640
            && filesize($path) === strlen('production-bootstrap-v1')
            && file_get_contents($path) === 'production-bootstrap-v1', 'completed production bootstrap required');
    }
    $markerStat = stat($marker);
    $preparedStat = stat($prepared);
    productionRequire(is_array($markerStat) && is_array($preparedStat)
        && $markerStat['dev'] === $preparedStat['dev'] && $markerStat['ino'] === $preparedStat['ino'], 'bootstrap marker identity mismatch');
    foreach (['.staging-bootstrap-attempt', '.staging-bootstrap-complete'] as $name) {
        productionRequire(! file_exists($storage . '/' . $name) && ! is_link($storage . '/' . $name), 'foreign staging marker forbidden');
    }
    $data = $storage . '/app/rconfig/data';
    productionRequire(is_dir($data) && ! is_link($data) && realpath($data) === $data
        && (fileperms($data) & 0777) === 0750, 'protected device configuration directory required');

    require $root . '/vendor/autoload.php';
    Env::disablePutenv();
    $app = require $root . '/bootstrap/app.php';
    $app->make(Kernel::class)->bootstrap();
    productionRequire(! $app->configurationIsCached() && $app->environmentFile() === '.env'
        && $app->environmentFilePath() === $envPath
        && hash_file('sha256', $envPath) === $fingerprint, 'protected dotenv selection');

    if ($https === 'direct-v1') {
        $origin = parse_url((string) config('app.url'));
        productionRequire(is_array($origin) && ($origin['scheme'] ?? null) === 'https'
            && (string) ($origin['port'] ?? 443) === $port, 'HTTPS published port must match APP_URL');
    }

    // Verify the effective configuration, not just its on-disk input.
    productionRequire(config('app.env') === 'production' && config('app.debug') === false
        && config('app.force_https') === true && config('session.secure') === true
        && config('database.default') === 'mysql'
        && config('database.connections.mysql.host') === 'db'
        && config('database.connections.mysql.database') === 'rconfig'
        && config('database.connections.mysql.username') === 'rconfig_app'
        && config('database.redis.default.host') === 'redis'
        && config('database.redis.cache.host') === 'redis'
        && (string) config('database.redis.default.database') === '0'
        && (string) config('database.redis.cache.database') === '1'
        && config('queue.default') === 'redis' && config('cache.default') === 'redis'
        && config('session.driver') === 'redis' && config('mail.default') === 'log', 'closed runtime configuration required');

    foreach ([
        'external-backups.runtime_enabled',
        'external-backups.queue_enabled',
        'external-backups.receipt_acceptance_enabled',
        'external-backups.finalization_approved',
        'external-backups.trusted_delivery_required',
    ] as $flag) {
        productionRequire(config($flag) === $managed, 'managed feature gate mismatch');
    }
    foreach ([
        'external-backups.catchup_enabled',
        'local-backup-presence.catchup_enabled',
    ] as $flag) {
        productionRequire(config($flag) === false, 'catchup must remain closed');
    }
    foreach ([
        'custom-backup-notifications.enabled',
        'custom-backup-notifications.local_presence_enabled',
        'rconfig-native-backup-notifications.enabled',
        'rconfig-telegram.enabled',
        'rconfig-backup-email.enabled',
        'rconfig-whatsapp.enabled',
        'rconfig-whatsapp.policy_approved',
        'rconfig-whatsapp.presence_policy_approved',
    ] as $flag) {
        productionRequire(is_bool(config($flag)) && ($notifications || config($flag) === false), 'external feature gate must remain closed');
    }
    if ($notifications) {
        require __DIR__ . '/notification-preflight.php';
        // A deliberately revoked portable profile is the sealed empty object,
        // never a missing pair. Legacy commissioning still requires a channel.
        if (getenv('RCONFIG_PORTABLE_CONFIG') === 'portable-v1' && productionNotificationProfile() === []) {
            productionRequire(config('custom-backup-notifications.enabled') === false
                && config('custom-backup-notifications.local_presence_enabled') === false
                && config('rconfig-native-backup-notifications.enabled') === false
                && config('rconfig-backup-email.enabled') === false
                && config('rconfig-telegram.enabled') === false
                && config('rconfig-whatsapp.enabled') === false
                && ! isset(config('horizon.environments.production')['HorizonBackupNotifications']), 'revoked notification profile must remain disabled');
        } else {
            productionNotificationPreflight($managed, $presence);
        }
    }
    foreach ([
        'local-backup-presence.runtime_enabled',
        'local-backup-presence.queue_enabled',
        'local-backup-presence.scheduler_enabled',
        'local-backup-presence.dispatch_enabled',
        'local-backup-presence.activation_api_enabled',
        'local-backup-presence.manual_probe_enabled',
        'local-backup-presence.manual_dispatch_enabled',
        'local-backup-presence.manual_api_enabled',
    ] as $flag) {
        productionRequire(config($flag) === $presence, 'presence approval or gate mismatch');
    }
    productionRequire(config('local-backup-presence.roots') === ($presence ? ['local_backups' => '/run/rconfig-local-presence'] : [])
        && config('external-backups.catchup_epoch') === '', 'presence mapping or catchup mismatch');
    if ($managed) {
        productionRequire(config('external-backups.intake_root') === '/run/rconfig-f02/published'
            && config('external-backups.safe_digest_binary') === '/usr/local/libexec/rconfig-f02-safe-digest'
            && config('external-backups.max_digest_bytes') === 104857600, 'managed intake configuration mismatch');
        $dotenv = file_get_contents($envPath);
        foreach ([
            'RCONFIG_F02_PUBLISHER_PUBLIC_KEY' => 'external-backups.publisher_public_key',
            'RCONFIG_F02_RECEIPT_HMAC_KEY' => 'external-backups.receipt_hmac_key',
        ] as $name => $setting) {
            productionRequire(preg_match('/^' . $name . '=([^\r\n]+)$/m', $dotenv, $match) === 1
                && is_string(config($setting)) && hash_equals($match[1], config($setting)), 'managed effective key mismatch');
        }
        unset($dotenv, $match);
    } else {
        productionRequire(config('external-backups.intake_root') === ''
            && config('external-backups.publisher_public_key') === ''
            && config('external-backups.receipt_hmac_key') === '', 'external intake must remain unconfigured');
    }

    $identity = DB::selectOne('SELECT DATABASE() AS schema_name, CURRENT_USER() AS account_name');
    productionRequire($identity !== null && $identity->schema_name === 'rconfig'
        && str_starts_with((string) $identity->account_name, 'rconfig_app@')
        && (new StagingBootstrapStateService(BootstrapProfile::Production))->hasCompleteMigrationLedger(), 'installed database identity or migration ledger mismatch');
    // Match the exact public Core seed hash checked by SealDefaultAdminService;
    // no password file is available here, and a rotated administrator is valid.
    $seedHash = '$2y$10$ZF3AXzM/N/xduWF0CQiswOaHYh6EwiNcWJ8AUp.7xv0qDcfLvVsGi';
    productionRequire(DB::table('users')->whereRaw('LOWER(`role`) = ?', ['admin'])->exists()
        && ! DB::table('users')->where('password', $seedHash)->exists(), 'unsealed Core administrator or no administrator');
    $settings = DB::table('settings')->where('id', 1)->first();
    productionRequire($settings !== null && $settings->mail_driver === 'log'
        && (int) $settings->phpDebugging === 0, 'mail and debugging seal required');

    // Authenticate to both Redis connections; a populated running instance is
    // expected on role recreation, unlike first-install bootstrap.
    Redis::connection('default')->dbsize();
    Redis::connection('cache')->dbsize();

    echo "PRODUCTION_ROLE_PREFLIGHT=PASS ($role)\n";
} catch (Throwable) {
    fwrite(STDERR, "production role refused: runtime preflight failed\n");
    exit(1);
}
