<?php

/**
 * Hosted-only real dedicated Redis stop/start and strict SQL recovery.
 * No shared CI Redis interruption, production hooks, provider calls or frozen clock.
 */

use App\Jobs\ExternalBackupStartObservationJob;
use App\Models\Device;
use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupFileReceipt;
use App\Models\ExternalBackupRule;
use App\Models\Task;
use App\Services\ExternalBackups\ExternalBackupFollowUpDispatch;
use App\Services\ExternalBackups\ExternalBackupInitialDispatch;
use App\Services\ExternalBackups\ExternalBackupScheduledDispatch;
use Carbon\CarbonImmutable;
use Illuminate\Contracts\Console\Kernel;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Queue;
use Symfony\Component\Process\Process;

function outageCheck(bool $ok, string $stage): void
{
    if (! $ok) {
        throw new RuntimeException('F02 Redis outage probe failed: ' . $stage);
    }
}

function outageFailure(Throwable $error): void
{
    fwrite(STDERR, ($error instanceof RuntimeException && str_starts_with($error->getMessage(), 'F02 Redis outage probe failed: ')
        ? $error->getMessage() : 'F02 Redis outage probe failed: ' . get_class($error)) . PHP_EOL);
}

if (getenv('GITHUB_ACTIONS') !== 'true' || getenv('RUNNER_ENVIRONMENT') !== 'github-hosted'
    || getenv('F02_SYNTHETIC_REDIS_OUTAGE') !== '1' || getenv('APP_ENV') !== 'testing'
    || getenv('DB_HOST') !== '127.0.0.1' || getenv('DB_DATABASE') !== 'v8core_test'
    || getenv('REDIS_HOST') !== '127.0.0.1' || getenv('REDIS_PORT') !== '16379'
    || getenv('REDIS_DB') !== '13' || getenv('REDIS_CACHE_DB') !== '14') {
    exit(2);
}
$fail = static function (Throwable $error): never {
    outageFailure($error);
    exit(1);
};
set_exception_handler($fail);
$root = dirname(__DIR__, 3);
require $root . '/vendor/autoload.php';
$app = require $root . '/bootstrap/app.php';
$app->loadEnvironmentFrom('.env.testing');
$kernel = $app->make(Kernel::class);
$kernel->bootstrap();
set_exception_handler($fail);

$inbox = config('external-backups.intake_root');
$runnerTemp = realpath((string) getenv('RUNNER_TEMP'));
$helper = config('external-backups.safe_digest_binary');
$container = getenv('F02_OUTAGE_CONTAINER');
outageCheck($app->environment('testing') && config('database.default') === 'mysql'
    && config('database.connections.mysql.host') === '127.0.0.1'
    && DB::connection()->getDatabaseName() === 'v8core_test' && DB::transactionLevel() === 0
    && config('database.redis.default.host') === '127.0.0.1'
    && config('database.redis.cache.host') === '127.0.0.1'
    && (int) config('database.redis.default.port') === 16379
    && (int) config('database.redis.cache.port') === 16379
    && (string) config('database.redis.default.database') === '13'
    && (string) config('database.redis.cache.database') === '14'
    && config('mail.default') === 'log' && config('app.timezone') === 'UTC'
    && ! config('rConfig.is_demo', false), 'disposable configuration');
outageCheck($runnerTemp !== false && is_string($inbox) && is_dir($inbox) && ! is_link($inbox)
    && realpath($inbox) === $inbox && dirname($inbox) === $runnerTemp
    && preg_match('/\Arconfig-f02-outage\.[A-Za-z0-9]+\z/D', basename($inbox)) === 1
    && fileowner($inbox) === posix_geteuid() && (fileperms($inbox) & 0777) === 0700
    && scandir($inbox) === ['.', '..'] && $helper === $runnerTemp . '/rconfig-f02-safe-digest'
    && is_file($helper) && is_executable($helper) && ! is_link($helper), 'private fixture and compiled verifier');
foreach (['runtime_enabled', 'queue_enabled', 'receipt_acceptance_enabled', 'finalization_approved'] as $flag) {
    outageCheck(config('external-backups.' . $flag) === true, 'synthetic strict gates');
}
outageCheck(config('external-backups.catchup_enabled') === false, 'ordinary strict reservation path');
foreach (['custom-backup-notifications.enabled', 'rconfig-native-backup-notifications.enabled', 'rconfig-telegram.enabled', 'rconfig-backup-email.enabled', 'rconfig-whatsapp.enabled'] as $flag) {
    outageCheck(config($flag) === false, 'notification gate off');
}

outageCheck(is_string($container) && preg_match('/\A[a-f0-9]{64}\z/D', $container) === 1, 'owned container identifier');
$docker = static function (array $args) use ($root): string {
    $process = new Process(['docker', ...$args], $root, null, null, 15);
    $process->run();
    outageCheck($process->isSuccessful(), 'dedicated container operation');

    return trim($process->getOutput());
};
$inspect = static function () use ($docker, $container, $inbox): array {
    $data = json_decode($docker(['inspect', $container]), true, flags: JSON_THROW_ON_ERROR);
    $info = $data[0] ?? [];
    outageCheck(count($data) === 1 && ($info['Id'] ?? null) === $container
        && ($info['Config']['Image'] ?? null) === 'redis:7-alpine'
        && ($info['Config']['Labels']['rconfig.f02.synthetic-outage'] ?? null) === basename($inbox)
        && ($info['HostConfig']['PortBindings']['6379/tcp'] ?? null) === [['HostIp' => '127.0.0.1', 'HostPort' => '16379']]
        && ($info['HostConfig']['Privileged'] ?? true) === false
        && empty($info['HostConfig']['Binds']), 'dedicated container identity and loopback binding');

    return $info;
};
$ready = static function () use ($docker, $container): void {
    $limit = hrtime(true) + 10_000_000_000;
    do {
        $ping = new Process(['docker', 'exec', $container, 'redis-cli', 'ping'], null, null, null, 3);
        $ping->run();
        if ($ping->isSuccessful() && trim($ping->getOutput()) === 'PONG') {
            return;
        }
        usleep(100000);
    } while (hrtime(true) < $limit);
    outageCheck(false, 'dedicated Redis startup');
};
outageCheck($inspect()['State']['Running'] === true, 'owned daemon initially running');
$ready();
$queue = Queue::connection('redis_external_backups');
outageCheck($queue->size('ExternalBackupChecks') === 0
    && ! ExternalBackupCheckRun::where('status', 'pending')->exists(), 'isolated queue and no unrelated pending strict run');
$integrity = static fn (): array => [Device::count(), Task::count(), ExternalBackupRule::count(), ExternalBackupCheckRun::count(),
    ExternalBackupFileReceipt::count(), DB::table('custom_backup_notification_deliveries')->count(), DB::table('failed_jobs')->count()];
$before = $integrity();
$devices = [];
$tasks = [];
$rules = [];
$folders = [];
$failed = false;
try {
    $minute = CarbonImmutable::now('UTC')->startOfMinute();
    foreach (['INITIAL', 'FOLLOWUP'] as $kind) {
        $device = Device::factory()->create(['device_name' => 'F02-OUTAGE-CI-' . $kind]);
        $devices[] = $device;
        $task = Task::factory()->create([
            'task_command' => 'rconfig:check-external-backup', 'task_cron' => '* * * * *',
            'task_devices' => true, 'task_categories' => false, 'task_tags' => false,
            'task_email_notify' => false, 'download_report_notify' => false, 'is_system' => false, 'is_paused' => 0,
        ]);
        $tasks[] = $task;
        $task->device()->attach($device->id);
        $rule = ExternalBackupRule::create([
            'task_id' => $task->id, 'device_id' => $device->id,
            'pattern_mode' => 'glob', 'filename_pattern' => 'synthetic.cfg',
            'minimum_bytes' => 1, 'quiet_seconds' => 2, 'deadline_seconds' => 300,
            'clock_skew_seconds' => 5, 'enabled' => true,
        ]);
        $rules[] = $rule;
        $folder = $inbox . '/' . $device->id;
        outageCheck(mkdir($folder, 0700), 'private synthetic device directory');
        $folders[] = $folder;
        $bytes = "synthetic closed backup " . $kind . "\n";
        outageCheck(file_put_contents($folder . '/upload.tmp', $bytes) === strlen($bytes)
            && rename($folder . '/upload.tmp', $folder . '/synthetic.cfg')
            && chmod($folder . '/synthetic.cfg', 0600), 'synthetic closed file');
    }

    // Stop only the independently created, inspected container. The ordinary
    // CI Redis service on 6379 is never stopped or used by this probe.
    outageCheck($inspect()['State']['Running'] === true, 'owned daemon before stop');
    $docker(['stop', '-t', '1', $container]);
    outageCheck($inspect()['State']['Running'] === false, 'actual stopped daemon');
    $socket = @fsockopen('127.0.0.1', 16379, $errno, $errstr, 1);
    if (is_resource($socket)) {
        fclose($socket);
        outageCheck(false, 'loopback Redis endpoint still reachable');
    }
    app('redis')->purge('default');
    $unavailable = false;
    try {
        $queue->size('ExternalBackupChecks');
    } catch (Exception) {
        $unavailable = true;
    }
    outageCheck($unavailable, 'actual Laravel Redis transport unavailable');
    echo "F02_STRICT_REDIS_DAEMON_DOWN_OK (SYNTHETIC_ONLY)\n";

    // Real scheduler reservation path, and actual initial observation handler
    // invoked directly to model a worker already holding its job at outage.
    // Both publish attempts must reach SQL CAS, then fail at real Redis IO.
    $expectFailure = static function (callable $action, string $expected): void {
        try {
            $action();
        } catch (RuntimeException $error) {
            outageCheck($error->getMessage() === $expected, 'expected sanitized dispatch failure');

            return;
        }
        outageCheck(false, 'dispatch unexpectedly succeeded during outage');
    };
    $expectFailure(
        static fn () => app(ExternalBackupScheduledDispatch::class)->reserveAndDispatch((int) $rules[0]->id, $minute),
        'F02 initial queue dispatch failed after occurrence reservation.'
    );
    $expectFailure(
        static fn () => app()->call([new ExternalBackupStartObservationJob((int) $rules[1]->id, $minute->format('Y-m-d H:i:s')), 'handle']),
        'F02 follow-up queue dispatch failed after generation reservation.'
    );
    $initial = $rules[0]->runs()->sole();
    $followup = $rules[1]->runs()->sole();
    $initialSnapshot = $initial->getRawOriginal();
    $followupSnapshot = $followup->getRawOriginal();
    foreach ([$initial, $followup] as $run) {
        outageCheck($run->status === 'pending' && $run->getRawOriginal('scheduled_at_utc') === $minute->format('Y-m-d H:i:s')
            && $run->getRawOriginal('deadline_at_utc') === $minute->addSeconds(300)->format('Y-m-d H:i:s')
            && ! $run->receipt()->exists(), 'original pending occurrence window');
    }
    outageCheck($initial->getRawOriginal('first_observed_at_utc') === null
        && $initial->getRawOriginal('last_observed_at_utc') === null
        && is_string($initialSnapshot['initial_dispatch_not_before_utc'])
        && $followup->getRawOriginal('first_observed_at_utc') !== null
        && is_array($followup->stability_baseline)
        && $followup->stability_baseline['scan']['files'][0]['filename'] === 'synthetic.cfg'
        && is_string($followupSnapshot['followup_dispatch_not_before_utc']), 'durable initial lease and actual follow-up baseline');
    echo "F02_STRICT_REDIS_DAEMON_SQL_RETAINED_OK (SYNTHETIC_ONLY)\n";
    app(ExternalBackupInitialDispatch::class)->reconcile();
    app(ExternalBackupFollowUpDispatch::class)->reconcile();
    outageCheck($initial->fresh()->getRawOriginal() === $initialSnapshot
        && $followup->fresh()->getRawOriginal() === $followupSnapshot, 'unavailable reconciler leaves SQL unchanged');
    echo "F02_STRICT_REDIS_DAEMON_RECONCILE_DOWN_OK (SYNTHETIC_ONLY)\n";

    outageCheck($inspect()['State']['Running'] === false, 'owned daemon before restart');
    $docker(['start', $container]);
    $ready();
    outageCheck($inspect()['State']['Running'] === true, 'actual daemon restarted');
    app('redis')->purge('default');
    app('redis')->purge('cache');
    outageCheck($queue->size('ExternalBackupChecks') === 0, 'real empty restarted Redis');
    $leases = [
        CarbonImmutable::parse($initialSnapshot['initial_dispatch_not_before_utc'], 'UTC'),
        CarbonImmutable::parse($followupSnapshot['followup_dispatch_not_before_utc'], 'UTC'),
    ];
    $events = $kernel->resolveConsoleSchedule()->events();
    $reconcile = static function () use ($events, $app): void {
        foreach (['f02-reconcile-initial', 'f02-reconcile-followup'] as $name) {
            $matches = array_values(array_filter($events, static fn ($event): bool => $event->description === $name));
            outageCheck(count($matches) === 1 && $matches[0]->isDue($app) && $matches[0]->filtersPass($app), 'actual due reconciliation event');
            $matches[0]->run($app);
        }
    };
    // Prove the original durable cooldowns prevent early re-publication.
    outageCheck($leases[0]->isFuture() && $leases[1]->isFuture(), 'restart before both cooldowns');
    $reconcile();
    outageCheck($queue->size('ExternalBackupChecks') === 0
        && $initial->fresh()->getRawOriginal() === $initialSnapshot
        && $followup->fresh()->getRawOriginal() === $followupSnapshot, 'restart preserves cooldown and generation');
    $limit = hrtime(true) + 65_000_000_000;
    while (CarbonImmutable::now('UTC')->lessThan($leases[0]) || CarbonImmutable::now('UTC')->lessThan($leases[1])) {
        outageCheck(hrtime(true) < $limit, 'bounded real cooldown wait');
        usleep(100000);
    }
    $reconcile();
    $initialRecovered = $initial->fresh()->getRawOriginal();
    $followupRecovered = $followup->fresh()->getRawOriginal();
    outageCheck($queue->size('ExternalBackupChecks') === 2
        && $initialRecovered['initial_dispatch_not_before_utc'] > $initialSnapshot['initial_dispatch_not_before_utc']
        && $followupRecovered['followup_dispatch_not_before_utc'] > $followupSnapshot['followup_dispatch_not_before_utc']
        && $initialRecovered['last_observed_at_utc'] === null
        && $followupRecovered['last_observed_at_utc'] === $followupSnapshot['last_observed_at_utc']
        && $followupRecovered['stability_baseline'] === $followupSnapshot['stability_baseline'], 'exactly two recovered publications, original generation');
    $reconcile();
    outageCheck($queue->size('ExternalBackupChecks') === 2
        && $initial->fresh()->getRawOriginal() === $initialRecovered
        && $followup->fresh()->getRawOriginal() === $followupRecovered, 'reconcile replay no duplicate');
    echo "F02_STRICT_REDIS_DAEMON_RECOVERED_OK (SYNTHETIC_ONLY)\n";

    // Consume real Redis jobs. The first occurrence needs two observations,
    // the second only its already persisted follow-up generation.
    for ($i = 0; $i < 5 && $queue->size('ExternalBackupChecks') > 0; $i++) {
        $worker = new Process([PHP_BINARY, 'artisan', 'queue:work', 'redis_external_backups',
            '--queue=ExternalBackupChecks', '--once', '--tries=1', '--timeout=90'], $root, null, null, 20);
        $worker->run();
        outageCheck($worker->isSuccessful(), 'real Redis worker exit');
        usleep(2100000);
    }
    $terminal = [];
    foreach ([$initial, $followup] as $index => $run) {
        $saved = $run->fresh();
        $receipt = $saved->receipt()->sole();
        outageCheck($saved->status === 'success' && $saved->reason === 'verified_file_receipt'
            && $saved->matched_filename === 'synthetic.cfg'
            && $saved->getRawOriginal('scheduled_at_utc') === $minute->format('Y-m-d H:i:s')
            && $saved->getRawOriginal('deadline_at_utc') === $minute->addSeconds(300)->format('Y-m-d H:i:s')
            && $receipt->getRawOriginal('accepted_at_utc') < $saved->getRawOriginal('deadline_at_utc')
            && (int) $receipt->device_id === (int) $devices[$index]->id
            && $saved->stability_baseline === null && $saved->getRawOriginal('followup_dispatch_not_before_utc') === null, 'real independent verified receipt');
        $terminal[] = [$saved->getRawOriginal(), $receipt->getRawOriginal()];
    }
    outageCheck($queue->size('ExternalBackupChecks') === 0
        && $integrity() === [$before[0] + 2, $before[1] + 2, $before[2] + 2, $before[3] + 2, $before[4] + 2, $before[5], $before[6]], 'two receipts no unrelated effects');
    $reconcile();
    foreach ([$initial, $followup] as $index => $run) {
        outageCheck([$run->fresh()->getRawOriginal(), $run->receipt()->sole()->getRawOriginal()] === $terminal[$index], 'terminal replay unchanged');
    }
    outageCheck($queue->size('ExternalBackupChecks') === 0, 'terminal replay no queue effects');
    echo "F02_STRICT_REDIS_DAEMON_NATIVE_RECEIPTS_OK (SYNTHETIC_ONLY)\n";
} catch (Throwable $error) {
    $failed = true;
    outageFailure($error);
} finally {
    try {
        // Outer CI trap owns and removes the dedicated container even on failure.
        foreach ($rules as $rule) {
            ExternalBackupFileReceipt::whereIn('check_run_id', $rule->runs()->pluck('id'))->delete();
            $rule->runs()->delete();
            $rule->delete();
        }
        foreach ($tasks as $task) {
            $task->device()->detach();
            $task->delete();
        }
        foreach ($devices as $device) {
            $device->delete();
        }
        foreach ($folders as $folder) {
            foreach (['upload.tmp', 'synthetic.cfg'] as $name) {
                if (is_file($folder . '/' . $name)) {
                    outageCheck(unlink($folder . '/' . $name), 'synthetic file cleanup');
                }
            }
            outageCheck(rmdir($folder), 'synthetic directory cleanup');
        }
        outageCheck($integrity() === $before && scandir($inbox) === ['.', '..'], 'exact fixture cleanup');
    } catch (Throwable $error) {
        $failed = true;
        outageFailure($error);
    }
}
if (! $failed) {
    echo "F02_STRICT_REDIS_DAEMON_CLEANUP_OK (SYNTHETIC_ONLY)\n";
}
exit($failed ? 1 : 0);
