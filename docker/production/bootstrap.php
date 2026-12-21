<?php

use App\Services\Staging\BootstrapProfile;
use App\Services\Staging\LaravelStagingBootstrapStages;
use App\Services\Staging\SealDefaultAdminService;
use App\Services\Staging\StagingBootstrapContainerGate;
use App\Services\Staging\StagingBootstrapCoordinator;
use App\Services\Staging\StagingBootstrapStateService;
use Illuminate\Contracts\Console\Kernel;
use Illuminate\Support\Env;

// This first-install driver is inert unless explicitly selected as the
// unprivileged CLI entrypoint. Host, image, isolation and recovery review
// remain independent mandatory gates.
function productionRequire(bool $ok, string $reason): void
{
    if (! $ok) {
        fwrite(STDERR, 'production bootstrap refused: ' . $reason . PHP_EOL);
        exit(1);
    }
}

// Compare the named volume against the immutable storage skeleton BEFORE
// Laravel initialization. Refuse leftover data, unexpected entries or links.
function productionStorageInventory(string $directory): array
{
    productionRequire(is_dir($directory) && ! is_link($directory)
        && realpath($directory) === $directory, 'canonical storage directory required');
    $items = [];
    $iterator = new RecursiveIteratorIterator(
        new RecursiveDirectoryIterator($directory, FilesystemIterator::SKIP_DOTS),
        RecursiveIteratorIterator::SELF_FIRST
    );
    foreach ($iterator as $file) {
        productionRequire(count($items) < 1024 && ! $file->isLink()
            && ($file->isDir() || ($file->isFile() && $file->getSize() <= 1048576)), 'unexpected storage entry');
        $relative = substr($file->getPathname(), strlen($directory) + 1);
        $items[$relative] = [
            $file->isDir(), $file->getPerms() & 0777, $file->getOwner(), $file->getGroup(),
            $file->isFile() ? hash_file('sha256', $file->getPathname()) : null,
        ];
    }
    ksort($items);

    return $items;
}

ini_set('display_errors', '0');
ini_set('log_errors', '0');

$root = '/var/www/html/rconfig';
$action = $argv[1] ?? '';
productionRequire(PHP_SAPI === 'cli' && ($argv ?? []) === [__FILE__, $action]
    && in_array($action, ['--check', '--apply'], true)
    && getcwd() === $root && posix_geteuid() === 1000 && posix_getegid() === 33
    && getenv('IS_DOCKER') === 'true'
    && getenv('RCONFIG_PRODUCTION_BOOTSTRAP') === 'production-first-install-v1', 'explicit unprivileged production identity required');

productionRequire($action !== '--apply'
    || getenv('RCONFIG_PRODUCTION_BOOTSTRAP_APPROVAL') === 'operator-reviewed-v1', 'explicit operator approval required');

try {
    // Refuse ambient settings before Laravel loads any providers. The approved
    // dotenv has no arbitrary extension points at first installation.
    $keys = array_merge(array_keys(getenv()), array_keys($_ENV), array_keys($_SERVER));
    foreach ($keys as $key) {
        if (in_array($key, ['RCONFIG_PRODUCTION_BOOTSTRAP', 'RCONFIG_PRODUCTION_BOOTSTRAP_APPROVAL'], true)) {
            continue;
        }
        productionRequire(preg_match('/^(APP_|ASSET_|DB_|REDIS_|RCONFIG_|MAIL_|CACHE_|SESSION_|QUEUE_|HORIZON_|HEALTHCHECK_|SECURITY_CHECK_|BROADCAST_|LARAVEL_|LOG_|AUTH_|BCRYPT_|HASH_|FILESYSTEM_|TIMEZONE$)/', (string) $key) !== 1, 'ambient configuration override');
    }

    $envPath = $root . '/.env';
    $adminPath = '/run/secrets/admin_password';
    foreach ([$envPath, $adminPath] as $path) {
        productionRequire(is_file($path) && ! is_link($path) && is_readable($path)
            && fileowner($path) === 0 && filegroup($path) === 33
            && (fileperms($path) & 0777) === 0640 && filesize($path) <= 8192, 'protected configuration or credential missing');
    }
    $password = file_get_contents($adminPath);
    productionRequire(is_string($password) && preg_match('/\A[0-9a-f]{64}\n\z/D', $password) === 1, 'administrator credential format');
    unset($password);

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
    $masked = preg_replace([
        '/^APP_KEY=base64:[A-Za-z0-9+\/]{43}=$/m',
        '/^DB_PASSWORD=[0-9a-f]{64}$/m',
        '/^REDIS_PASSWORD=[0-9a-f]{64}$/m',
        '/^APP_URL=[^\r\n]+$/m',
        '/^TIMEZONE=[^\r\n]+$/m',
    ], ['APP_KEY=<protected>', 'DB_PASSWORD=<protected>', 'REDIS_PASSWORD=<protected>', 'APP_URL=<origin>', 'TIMEZONE=<timezone>'], $dotenv, -1, $replacements);
    productionRequire($replacements === 5 && $masked === $expected . "\n", 'unexpected production dotenv layout');
    $envFingerprint = hash('sha256', $dotenv);
    unset($dotenv, $masked);

    $profileStorage = $root . '/storage';
    // Check attempt first, including interrupted installs. Never unlink it.
    $attempt = $profileStorage . '/.production-bootstrap-attempt';
    productionRequire(! file_exists($attempt) && ! is_link($attempt), 'previous bootstrap attempt exists; recovery required');
    productionRequire(productionStorageInventory($profileStorage)
        === productionStorageInventory('/usr/local/share/rconfig/storage-skeleton'), 'storage is not the pristine image skeleton');

    $cache = $root . '/bootstrap/cache/config.php';
    productionRequire(! file_exists($cache) && ! is_link($cache), 'cached configuration forbidden');
    require $root . '/vendor/autoload.php';
    Env::disablePutenv();
    $app = require $root . '/bootstrap/app.php';
    $app->make(Kernel::class)->bootstrap();
    productionRequire(! $app->configurationIsCached() && $app->environmentFile() === '.env'
        && hash_file('sha256', $envPath) === $envFingerprint, 'protected dotenv selection');

    $profile = BootstrapProfile::Production;
    $gate = new StagingBootstrapContainerGate($profile);
    $state = new StagingBootstrapStateService($profile);
    productionRequire($gate->permitted() && $gate->postflightReady()
        && $gate->replacementPassword() !== null && $state->isFresh(), 'strict fresh-state gate');

    if ($action === '--check') {
        echo "PRODUCTION_BOOTSTRAP_PREFLIGHT (NO MIGRATIONS OR ACCOUNT CHANGES)\n";
        exit(0);
    }
    $stages = new LaravelStagingBootstrapStages($state, new SealDefaultAdminService($profile), $gate);
    productionRequire((new StagingBootstrapCoordinator($profile))->run(storage_path(), $stages), 'one-shot coordinator failed; preserve attempt and recover');
    echo "PRODUCTION_BOOTSTRAP_OK (NO APPLICATION ROLES STARTED)\n";
} catch (Throwable) {
    fwrite(STDERR, "production bootstrap failed; preserve state and review recovery\n");
    exit(1);
}
