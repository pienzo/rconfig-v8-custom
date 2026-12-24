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
    require __DIR__ . '/config-contract.php';
    foreach (['/run/secrets/presence_runtime_approval', '/run/rconfig-local-presence'] as $path) {
        productionRequire(! file_exists($path) && ! is_link($path), 'presence runtime forbidden during bootstrap');
    }
    foreach (['/run/secrets/notification_runtime_config', '/run/secrets/notification_runtime_approval'] as $path) {
        productionRequire(! file_exists($path) && ! is_link($path), 'notification runtime forbidden during bootstrap');
    }
    $envPath = productionEnvPath($root);
    $envFingerprint = productionConfigFingerprint($root, ['RCONFIG_PRODUCTION_BOOTSTRAP', 'RCONFIG_PRODUCTION_BOOTSTRAP_APPROVAL']);
    $adminPath = '/run/secrets/admin_password';
    productionRequire(is_file($adminPath) && ! is_link($adminPath) && is_readable($adminPath)
        && fileowner($adminPath) === 0 && filegroup($adminPath) === 33
        && (fileperms($adminPath) & 0777) === 0640 && filesize($adminPath) <= 8192, 'protected configuration or credential missing');
    $password = file_get_contents($adminPath);
    productionRequire(is_string($password) && preg_match('/\A[0-9a-f]{64}\n\z/D', $password) === 1, 'administrator credential format');
    unset($password);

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
        && $app->environmentFilePath() === $envPath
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
