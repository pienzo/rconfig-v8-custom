<?php

/**
 * Hosted CI only: real scheduler callbacks and Horizon, synthetic files.
 * No production access, providers, native downloads or verified receipts.
 */

use App\Jobs\LocalBackupPresenceManualObserveJob;
use App\Jobs\LocalBackupPresenceObserveJob;
use App\Models\Device;
use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupFileReceipt;
use App\Models\LocalBackupPresenceManualSession;
use App\Models\LocalBackupPresenceRule;
use App\Models\LocalBackupPresenceRun;
use App\Models\Task;
use App\Services\ExternalBackups\LocalBackupPresenceManualSessions;
use App\Services\ExternalBackups\LocalBackupPresenceOccurrenceClaim;
use Carbon\CarbonImmutable;
use Illuminate\Contracts\Console\Kernel;
use Illuminate\Support\Facades\Bus;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Queue;
use Illuminate\Support\Facades\Redis;
use Symfony\Component\Process\Process;

function presenceCheck(bool $ok, string $stage): void
{
    if (! $ok) {
        throw new RuntimeException('F02 presence probe failed: ' . $stage);
    }
}

/**
 * Kill only an owned child after its real Redis reservation, with the rule
 * locked by a separate DB connection. Then observe actual lease expiration
 * and force simultaneous duplicate delivery without altering retry_after.
 */
function presenceCrashProbe(string $root, LocalBackupPresenceRule $rule, LocalBackupPresenceRun $run, $dispatch, $app): void
{
    $queue = Queue::connection('redis_local_backup_presence');
    $redis = Redis::connection('default');
    $reservedKey = 'queues:LocalBackupPresence:reserved';
    $failedBefore = DB::table('failed_jobs')->count();
    presenceCheck(config('queue.connections.redis_local_backup_presence.retry_after') === 120
        && config('queue.connections.redis_local_backup_presence.connection') === 'default'
        && $queue->size('LocalBackupPresence') === 1, 'real retry configuration');

    $workers = [];
    $command = [PHP_BINARY, 'artisan', 'queue:work', 'redis_local_backup_presence',
        '--queue=LocalBackupPresence', '--once', '--sleep=0', '--timeout=30', '--tries=2', '--no-interaction'];
    $lock = static function () use ($rule): void {
        DB::beginTransaction();
        LocalBackupPresenceRule::query()->whereKey($rule->id)->lockForUpdate()->firstOrFail();
    };
    $waitReserved = static function (int $expected, array $children) use ($redis, $reservedKey): array {
        $until = microtime(true) + 15;
        do {
            foreach ($children as $child) {
                presenceCheck($child->isRunning(), 'owned worker running at reservation barrier');
            }
            $payloads = $redis->zrange($reservedKey, 0, -1);
            if (count($payloads) === $expected) {
                return $payloads;
            }
            presenceCheck(microtime(true) < $until, 'real Redis reservation barrier');
            usleep(100000);
        } while (true);
    };

    try {
        $before = $run->fresh()->getRawOriginal();
        $lock();
        $first = new Process($command, $root, null, null, 40);
        $workers[] = $first;
        $first->start();
        $payload = $waitReserved(1, [$first])[0];
        $original = json_decode($payload, true, 512, JSON_THROW_ON_ERROR);
        $lease = $redis->zscore($reservedKey, $payload);
        presenceCheck(is_string($original['uuid'] ?? null) && ($original['attempts'] ?? null) === 1
            && is_numeric($lease) && (int) $lease > time() && (int) $lease <= time() + 120, 'original reserved job and lease');

        // No scan can commit while this rule is locked by the parent.
        $first->signal(SIGKILL);
        $first->wait();
        presenceCheck(! $first->isSuccessful(), 'owned child interrupted');
        DB::rollBack();
        presenceCheck($run->fresh()->getRawOriginal() === $before
            && $redis->zcard($reservedKey) === 1 && $queue->size('LocalBackupPresence') === 1, 'unobserved state and reserved message survive crash');
        echo "F02_PRESENCE_PREOBSERVATION_CRASH_OK (SYNTHETIC_ONLY)\n";

        $until = microtime(true) + 125;
        while (time() <= (int) $lease) {
            presenceCheck(microtime(true) < $until, 'actual retry lease elapsed');
            usleep(200000);
        }
        // Intentionally duplicate the same immutable occurrence IDs in this
        // isolated queue. No new occurrence or synthetic scanner evidence.
        Bus::dispatch(new LocalBackupPresenceObserveJob((int) $rule->id, (int) $run->id));
        presenceCheck($queue->size('LocalBackupPresence') === 2, 'duplicate and recoverable reservation');
        $lock();
        $second = new Process($command, $root, null, null, 40);
        $third = new Process($command, $root, null, null, 40);
        $workers[] = $second;
        $workers[] = $third;
        $second->start();
        $third->start();
        presenceCheck($second->getPid() !== null && $third->getPid() !== null
            && $second->getPid() !== $third->getPid(), 'independent worker processes');
        $payloads = $waitReserved(2, [$second, $third]);
        $attempts = [];
        foreach ($payloads as $item) {
            $decoded = json_decode($item, true, 512, JSON_THROW_ON_ERROR);
            presenceCheck(is_string($decoded['uuid'] ?? null) && is_int($decoded['attempts'] ?? null), 'actual concurrent reserved payload');
            $attempts[$decoded['uuid']] = $decoded['attempts'];
        }
        presenceCheck(count($attempts) === 2 && ($attempts[$original['uuid']] ?? null) === 2
            && in_array(1, $attempts, true), 'original attempt two and distinct duplicate attempt one');
        echo "F02_PRESENCE_REAL_REDELIVERY_CONCURRENT_RESERVATIONS_OK (SYNTHETIC_ONLY)\n";
        DB::commit();
        foreach ([$second, $third] as $worker) {
            $worker->wait();
            presenceCheck($worker->isSuccessful(), 'replacement worker completed');
        }

        $final = $run->fresh();
        presenceCheck($final->status === 'present' && $final->reason === 'matching_file_observed'
            && $final->matched_filename === 'backup_final.cfg'
            && $final->getRawOriginal('first_observed_at_utc') !== null
            && $final->getRawOriginal('first_observed_at_utc') === $final->getRawOriginal('last_observed_at_utc')
            && $final->getRawOriginal('last_observed_at_utc') < $final->getRawOriginal('deadline_at_utc')
            && $final->stability_baseline === null
            && $rule->runs()->count() === 1 && $queue->size('LocalBackupPresence') === 0
            && DB::table('failed_jobs')->count() === $failedBefore, 'single terminal result and both acknowledgements');

        $snapshot = $final->getRawOriginal();
        $dispatch->run($app);
        presenceCheck($queue->size('LocalBackupPresence') === 0 && $run->fresh()->getRawOriginal() === $snapshot, 'crash terminal replay unchanged');
        echo "F02_PRESENCE_CRASH_CONCURRENCY_TERMINAL_OK (SYNTHETIC_ONLY)\n";
    } finally {
        foreach ($workers as $worker) {
            if ($worker->isRunning()) {
                $worker->stop(1, SIGKILL);
            }
        }
        while (DB::transactionLevel() > 0) {
            DB::rollBack();
        }
    }
}

/**
 * Test actual job SQL transaction and queue acknowledgement boundaries.
 * The child installs test-only listeners; application code is untouched.
 */
function presenceTransactionCrashProbe(string $root, string $fixture, string $phase, LocalBackupPresenceRule $rule, LocalBackupPresenceRun $run, $dispatch, $app): void
{
    $queue = Queue::connection('redis_local_backup_presence');
    $redis = Redis::connection('default');
    $reservedKey = 'queues:LocalBackupPresence:reserved';
    $marker = $fixture . '/transaction-barrier';
    $timeoutMarker = $fixture . '/timeout-event';
    $failedBefore = DB::table('failed_jobs')->count();
    $before = $run->fresh()->getRawOriginal();
    presenceCheck(config('queue.connections.redis_local_backup_presence.retry_after') === 120
        && $queue->size('LocalBackupPresence') === 1 && ! file_exists($marker) && ! file_exists($timeoutMarker), 'transaction crash preflight');

    $workers = [];
    $command = [PHP_BINARY, $root . '/tools/f02/queue/presence_transaction_worker.php'];
    try {
        $child = new Process([...$command, $phase, (string) $run->id], $root, null, null, 40);
        $workers[] = $child;
        $started = hrtime(true);
        $child->start();
        $until = microtime(true) + 15;
        while (! is_file($marker) || trim((string) file_get_contents($marker)) !== $phase) {
            presenceCheck($child->isRunning() && microtime(true) < $until, 'actual SQL boundary barrier');
            usleep(100000);
        }
        presenceCheck($child->isRunning(), 'owned transaction worker at barrier');
        $reserved = $redis->zrange($reservedKey, 0, -1);
        presenceCheck(count($reserved) === 1, 'job reserved before acknowledgement');
        $original = json_decode($reserved[0], true, 512, JSON_THROW_ON_ERROR);
        $lease = $redis->zscore($reservedKey, $reserved[0]);
        presenceCheck(is_string($original['uuid'] ?? null) && ($original['attempts'] ?? null) === 1
            && is_numeric($lease) && (int) $lease > time() && (int) $lease <= time() + 120, 'original retry lease');

        $visible = $run->fresh();
        if (in_array($phase, ['precommit', 'timeout'], true)) {
            presenceCheck($visible->getRawOriginal() === $before, 'uncommitted observation not visible to separate connection');
        } else {
            presenceCheck($visible->status === 'present' && $visible->reason === 'matching_file_observed'
                && $visible->matched_filename === 'backup_final.cfg'
                && $visible->getRawOriginal('last_observed_at_utc') !== null, 'committed evidence visible before acknowledgement');
        }

        $snapshot = $visible->getRawOriginal();
        if ($phase === 'timeout') {
            // The worker's own Laravel alarm must fire; never signal it here.
            while ($child->isRunning()) {
                presenceCheck((hrtime(true) - $started) / 1000000000 < 40, 'worker self-termination deadline');
                usleep(100000);
            }
            $elapsed = (hrtime(true) - $started) / 1000000000;
            presenceCheck(! $child->isSuccessful() && $elapsed >= 29 && $elapsed < 40
                && is_file($timeoutMarker)
                && trim((string) file_get_contents($timeoutMarker)) === $original['uuid'] . ':1', 'real JobTimedOut and autonomous worker exit');
            printf("F02_PRESENCE_TIMEOUT_METRICS elapsed_seconds=%.3f\n", $elapsed);
        } else {
            $child->signal(SIGKILL);
            $child->wait();
            presenceCheck(! $child->isSuccessful(), 'owned transaction worker interrupted');
        }
        presenceCheck($run->fresh()->getRawOriginal() === $snapshot
            && $queue->size('LocalBackupPresence') === 1 && count($redis->zrange($reservedKey, 0, -1)) === 1, 'database and reserved job survive interruption');
        echo match ($phase) {
            'precommit' => "F02_PRESENCE_PRECOMMIT_ROLLBACK_OK (SYNTHETIC_ONLY)\n",
            'timeout' => "F02_PRESENCE_WORKER_TIMEOUT_ROLLBACK_OK (SYNTHETIC_ONLY)\n",
            default => "F02_PRESENCE_POSTCOMMIT_PREACK_OK (SYNTHETIC_ONLY)\n",
        };

        presenceCheck(unlink($marker), 'remove owned barrier');
        $until = microtime(true) + 125;
        while (time() <= (int) $lease) {
            presenceCheck(microtime(true) < $until, 'actual transaction retry lease elapsed');
            usleep(200000);
        }
        $retry = new Process([...$command, 'replay', (string) $run->id], $root, null, null, 40);
        $workers[] = $retry;
        $retry->run();
        presenceCheck($retry->isSuccessful() && is_file($marker)
            && trim((string) file_get_contents($marker)) === $original['uuid'] . ':2', 'same Redis message redelivered at attempt two');
        $final = $run->fresh();
        presenceCheck($final->status === 'present' && $final->reason === 'matching_file_observed'
            && $final->matched_filename === 'backup_final.cfg'
            && $final->getRawOriginal('first_observed_at_utc') !== null
            && $final->getRawOriginal('first_observed_at_utc') === $final->getRawOriginal('last_observed_at_utc')
            && $final->getRawOriginal('last_observed_at_utc') < $final->getRawOriginal('deadline_at_utc')
            && $final->stability_baseline === null && $rule->runs()->count() === 1
            && $queue->size('LocalBackupPresence') === 0 && DB::table('failed_jobs')->count() === $failedBefore, 'transaction crash recovered exact result');
        if ($phase === 'postcommit') {
            presenceCheck($final->getRawOriginal() === $snapshot, 'committed terminal evidence unchanged by redelivery');
        }
        $snapshot = $final->getRawOriginal();
        $dispatch->run($app);
        presenceCheck($queue->size('LocalBackupPresence') === 0 && $run->fresh()->getRawOriginal() === $snapshot, 'transaction crash terminal replay unchanged');
        echo match ($phase) {
            'precommit' => "F02_PRESENCE_PRECOMMIT_REDELIVERY_OK (SYNTHETIC_ONLY)\n",
            'timeout' => "F02_PRESENCE_WORKER_TIMEOUT_REDELIVERY_OK (SYNTHETIC_ONLY)\n",
            default => "F02_PRESENCE_POSTCOMMIT_REDELIVERY_OK (SYNTHETIC_ONLY)\n",
        };
    } finally {
        foreach ($workers as $worker) {
            if ($worker->isRunning()) {
                $worker->stop(1, SIGKILL);
            }
        }
        foreach ([$marker, $timeoutMarker] as $ownedMarker) {
            if (is_file($ownedMarker)) {
                unlink($ownedMarker);
            }
        }
    }
}

if (getenv('GITHUB_ACTIONS') !== 'true' || getenv('RUNNER_ENVIRONMENT') !== 'github-hosted'
    || getenv('F02_SYNTHETIC_PRESENCE_HORIZON') !== '1' || getenv('APP_ENV') !== 'testing'
    || getenv('DB_HOST') !== '127.0.0.1' || getenv('DB_DATABASE') !== 'v8core_test'
    || getenv('REDIS_HOST') !== '127.0.0.1' || getenv('REDIS_DB') !== '5' || getenv('REDIS_CACHE_DB') !== '6') {
    exit(2);
}

$mode = getenv('F02_PRESENCE_LOAD');
if ($mode !== false && ! in_array($mode, ['0', '1', '2', '3', '4', '5', '6', '9', '12', '13', '14', '15', '16', '17', '18', '19', '20'], true)) {
    exit(2);
}
$sftpAbort = $mode === '13';
$sftpDeadline = $mode === '15';
$sftpLive = $mode === '16';
$sftpEligibility = $mode === '17';
$sftpIsolation = $mode === '18';
$ftps = $mode === '20';
$ftp = $mode === '19' || $ftps;
$sftpRewrite = $mode === '14' || $sftpDeadline || $sftpLive;
$sftp = $mode === '12' || $sftpAbort || $sftpRewrite || $sftpEligibility || $sftpIsolation;
$protocolArrival = $sftp || $ftp;
$mixedLoad = $mode === '9';
$manual = $mode === '6' || $mixedLoad;
$load = $mode === '1' || $mixedLoad;
$crash = $mode === '2';
$transactionCrash = in_array($mode, ['3', '4', '5'], true);
$count = $load ? 100 : ($crash || $transactionCrash ? 1 : ($sftpEligibility ? 5 : 2));

$failClosed = static function (Throwable $exception): never {
    $message = $exception->getMessage();
    fwrite(STDERR, ($exception instanceof RuntimeException && str_starts_with($message, 'F02 presence probe failed: ')
        ? $message : 'F02 presence probe failed: ' . get_class($exception)) . PHP_EOL);
    exit(1);
};
set_exception_handler($failClosed);
$root = dirname(__DIR__, 3);
require $root . '/vendor/autoload.php';
$app = require $root . '/bootstrap/app.php';
$app->loadEnvironmentFrom('.env.testing');
$kernel = $app->make(Kernel::class);
$kernel->bootstrap();
set_exception_handler($failClosed);

$fixture = getenv('F02_PRESENCE_FIXTURE');
presenceCheck($app->environment('testing') && config('database.default') === 'mysql'
    && config('database.connections.mysql.host') === '127.0.0.1'
    && DB::connection()->getDatabaseName() === 'v8core_test'
    && config('database.redis.default.host') === '127.0.0.1'
    && (string) config('database.redis.default.database') === '5'
    && (string) config('database.redis.cache.database') === '6'
    && config('mail.default') === 'log' && config('rConfig.is_demo', false) === false, 'disposable configuration');
presenceCheck(is_string($fixture) && is_dir($fixture) && ! is_link($fixture)
    && realpath($fixture) === $fixture && str_starts_with(basename($fixture), 'rconfig-f02-presence.')
    && (fileperms($fixture) & 0777) === 0700
    && config('local-backup-presence.roots') === ['synthetic' => $fixture], 'private mapped fixture');
foreach (['runtime_enabled', 'queue_enabled', 'scheduler_enabled', 'dispatch_enabled'] as $flag) {
    presenceCheck(config('local-backup-presence.' . $flag) === true, 'local presence gate');
}
foreach (['manual_probe_enabled', 'manual_dispatch_enabled'] as $flag) {
    presenceCheck(config('local-backup-presence.' . $flag) === $manual, 'manual presence gate matches test mode');
}
presenceCheck(LocalBackupPresenceManualSession::count() === 0, 'no preexisting manual diagnostics');
foreach (['local-backup-presence.catchup_enabled', 'external-backups.runtime_enabled', 'external-backups.queue_enabled',
    'custom-backup-notifications.enabled', 'rconfig-native-backup-notifications.enabled', 'rconfig-telegram.enabled',
    'rconfig-backup-email.enabled', 'rconfig-whatsapp.enabled'] as $flag) {
    presenceCheck(config($flag) === false, 'unrelated gate off');
}
presenceCheck((config('horizon.environments.production.HorizonLocalBackupPresence.queue') ?? []) === ['LocalBackupPresence'], 'actual supervisor configuration');
$queue = Queue::connection('redis_local_backup_presence');
presenceCheck($queue->size('LocalBackupPresence') === 0, 'isolated presence queue empty');
presenceCheck(LocalBackupPresenceRule::where('enabled', true)->count() === 0, 'no other active presence rules');
$nativeQueues = ['PolicyCompliance', 'rConfigDefault', 'TaskDownloadQueue', 'TaskSnippetQueue', 'ManualDownloadQueue'];
foreach ($nativeQueues as $nativeQueue) {
    presenceCheck(Queue::connection('redis')->size($nativeQueue) === 0, 'native queue empty');
}
$before = [ExternalBackupCheckRun::count(), ExternalBackupFileReceipt::count(), DB::table('custom_backup_notification_deliveries')->count()];
$failedJobsBefore = DB::table('failed_jobs')->count();
$devices = [];
$tasks = [];
$rules = [];
$folders = [];
$manualRules = [];
$manualTasks = [];
$manualSessions = [];
$master = null;
$liveWriter = null;
$failed = false;

try {
    foreach (range(1, $count) as $index) {
        $folders[$index] = $fixture . '/device-' . $index;
        presenceCheck(mkdir($folders[$index], 0700), 'synthetic directory');
        $devices[$index] = Device::factory()->create($load ? [
            'device_name' => 'F02-PRESENCE-CI-' . $index,
            'device_ip' => '192.0.2.' . $index,
        ] : []);
        $tasks[$index] = Task::factory()->create([
            'task_command' => LocalBackupPresenceOccurrenceClaim::TASK_COMMAND,
            'task_cron' => '* * * * *',
            'task_devices' => true,
            'task_categories' => false,
            'task_tags' => false,
            'task_email_notify' => false,
            'download_report_notify' => false,
            'verbose_download_report_notify' => false,
            'is_system' => false,
            'is_paused' => 0,
        ]);
        $tasks[$index]->device()->attach($devices[$index]->id);
        $rules[$index] = LocalBackupPresenceRule::create([
            'task_id' => $tasks[$index]->id,
            'device_id' => $devices[$index]->id,
            'directory_alias' => 'synthetic',
            'relative_directory' => 'device-' . $index,
            'pattern_mode' => 'glob',
            'filename_pattern' => 'backup_*.cfg',
            'minimum_bytes' => $sftpEligibility ? 8 : 1,
            'maximum_age_seconds' => $sftpEligibility ? 600 : null,
            'quiet_seconds' => ! $load && ! $crash && ! $transactionCrash && $index === 1 ? 2 : null,
            'deadline_seconds' => $crash || $transactionCrash ? 300 : ($load || $index === 1 ? 180 : 60),
        ]);
        $rules[$index]->enabled = true;
        $rules[$index]->activated_at_utc = CarbonImmutable::now('UTC')->subMinute()->startOfMinute()->format('Y-m-d H:i:s');
        $rules[$index]->save();
    }
    $bytes = $sftpAbort ? 'syntheti' : "synthetic presence fixture\n";
    $files = [];
    $eligibilityBytes = [1 => '12345678', 2 => '', 3 => '1234567', 4 => '12345678', 5 => '12345678'];
    $eligibilityTimes = [];
    // A disposable loopback SSH server writes into ordinary mapped directories.
    $sftpProcess = static function (string $fixtureMode) use ($fixture, $root): Process {
        $options = $fixtureMode === 'live' ? ['--cidfile', $fixture . '/live.cid'] : [];

        return new Process([
            'docker', 'run', '--rm', '--network', 'none', ...$options,
            '--mount', 'type=bind,src=' . $fixture . ',dst=/sandbox/incoming',
            '--mount', 'type=bind,src=' . $root . '/tests/staging/f02-sftp/presence-arrival.sh,dst=/probe.sh,readonly',
            '--env', 'F02_PRESENCE_DISPOSABLE=1',
            '--entrypoint', '/bin/bash', 'rconfig-f02-sftp-ci', '/probe.sh',
            (string) fileowner($fixture), (string) filegroup($fixture), $fixtureMode,
        ], $root, null, null, $fixtureMode === 'live' ? 300 : 60);
    };
    $writeSftp = static function (string $fixtureMode, string $marker) use ($sftpProcess): void {
        $writer = $sftpProcess($fixtureMode);
        $writer->run();
        presenceCheck($writer->isSuccessful() && in_array($marker, explode("\n", trim($writer->getOutput())), true), 'actual SFTP fixture completion');
        echo $marker . "\n";
    };
    $awaitLiveMarker = static function (Process $writer, string $marker): void {
        $until = microtime(true) + 35;
        while (! in_array($marker, explode("\n", trim($writer->getOutput())), true)) {
            presenceCheck($writer->isRunning() && microtime(true) < $until, 'live SFTP marker: ' . $marker);
            usleep(100000);
        }
        presenceCheck($writer->isRunning(), 'owned SFTP client container remains running');
        echo $marker . "\n";
    };
    if ($ftp) {
        $writer = new Process([
            'docker', 'run', '--rm', '--network', 'none',
            '--user', fileowner($fixture) . ':' . filegroup($fixture),
            '--mount', 'type=bind,src=' . $fixture . ',dst=/incoming',
            '--env', 'F02_PRESENCE_DISPOSABLE=1',
            '--env', 'F02_FTP_MODE=' . ($ftps ? 'ftps' : 'ftp'),
            'rconfig-f02-ftp-ci',
        ], $root, null, null, 60);
        $writer->run();
        if (! $writer->isSuccessful()) {
            foreach (explode("\n", $writer->getErrorOutput()) as $diagnostic) {
                if (preg_match('/\AF02_FTP_FAILURE stage=[a-z_]+ type=[A-Za-z_]+\z/', $diagnostic) === 1) {
                    fwrite(STDERR, $diagnostic . "\n");
                }
            }
        }
        $uploadMarker = $ftps ? 'F02_LOCAL_PRESENCE_REAL_FTPS_UPLOAD_OK (SYNTHETIC_ONLY)' : 'F02_LOCAL_PRESENCE_REAL_FTP_UPLOAD_OK (SYNTHETIC_ONLY)';
        $ftpMarkers = explode("\n", trim($writer->getOutput()));
        presenceCheck($writer->isSuccessful() && in_array($uploadMarker, $ftpMarkers, true), 'actual FTP or FTPS arrival and access isolation');
        if ($ftps) {
            presenceCheck(in_array('F02_LOCAL_PRESENCE_FTPS_TLS_POLICY_OK (SYNTHETIC_ONLY)', $ftpMarkers, true), 'actual FTPS certificate and data policy');
            echo "F02_LOCAL_PRESENCE_FTPS_TLS_POLICY_OK (SYNTHETIC_ONLY)\n";
        }
        presenceCheck(file_get_contents($folders[1] . '/backup_final.cfg') === $bytes
            && file_get_contents($folders[2] . '/backup_upload.part') === $bytes
            && ! file_exists($folders[1] . '/backup_upload.part')
            && ! file_exists($folders[2] . '/backup_final.cfg'), 'exact FTP arrivals and partial isolation');
        echo $uploadMarker . "\n";
    } elseif ($sftp) {
        if ($sftpIsolation) {
            $isolated = new Process([
                'docker', 'run', '--rm', '--network', 'none',
                '--mount', 'type=bind,src=' . $folders[1] . ',dst=/sandbox/jails/presencea/incoming',
                '--mount', 'type=bind,src=' . $folders[2] . ',dst=/sandbox/jails/presenceb/incoming',
                '--mount', 'type=bind,src=' . $root . '/tests/staging/f02-sftp/presence-isolation.sh,dst=/probe.sh,readonly',
                '--env', 'F02_PRESENCE_DISPOSABLE=1',
                '--entrypoint', '/bin/bash', 'rconfig-f02-sftp-ci', '/probe.sh',
                (string) fileowner($fixture), (string) filegroup($fixture),
            ], $root, null, null, 60);
            $isolated->run();
            if (! $isolated->isSuccessful()) {
                // Emit only bounded fixture stage diagnostics, never raw SSH output.
                foreach (explode("\n", $isolated->getErrorOutput()) as $diagnostic) {
                    if (preg_match('/\AF02_SFTP_ISOLATION_FAILURE stage=[a-z_]+ line=[0-9]+\z/', $diagnostic) === 1) {
                        fwrite(STDERR, $diagnostic . "\n");
                    }
                }
            }
            presenceCheck($isolated->isSuccessful() && in_array('F02_LOCAL_PRESENCE_SFTP_DISTINCT_JAILS_OK (SYNTHETIC_ONLY)', explode("\n", trim($isolated->getOutput())), true), 'actual SFTP identity isolation');
            foreach ($folders as $folder) {
                clearstatcache(true, $folder);
                presenceCheck(fileowner($folder) === fileowner($fixture) && filegroup($folder) === filegroup($fixture)
                    && (fileperms($folder) & 07777) === 0700, 'synthetic directory permissions restored');
            }
            echo "F02_LOCAL_PRESENCE_SFTP_DISTINCT_JAILS_OK (SYNTHETIC_ONLY)\n";
        } elseif ($sftpEligibility) {
            $writeSftp('eligibility', 'F02_LOCAL_PRESENCE_SFTP_ELIGIBILITY_UPLOAD_OK (SYNTHETIC_ONLY)');
            foreach ($eligibilityBytes as $index => $expected) {
                $file = $folders[$index] . '/backup_final.cfg';
                presenceCheck(file_get_contents($file) === $expected, 'exact eligibility bytes');
                $eligibilityTimes[$index] = filemtime($file);
                presenceCheck(is_int($eligibilityTimes[$index]), 'actual SFTP mtime');
            }
            presenceCheck($eligibilityTimes[4] === 946684800 && $eligibilityTimes[5] === 1893456000
                && $eligibilityTimes[5] > time()
                && time() - $eligibilityTimes[1] >= 0 && time() - $eligibilityTimes[1] < 60, 'preserved stale and future mtime');
        } elseif ($sftpLive) {
            $liveWriter = $sftpProcess('live');
            $liveWriter->start();
            $awaitLiveMarker($liveWriter, 'F02_LOCAL_PRESENCE_SFTP_OPEN_READY_OK (SYNTHETIC_ONLY)');
        } else {
            $uploadMarker = $sftpAbort
                ? 'F02_LOCAL_PRESENCE_SFTP_ABORT_BEFORE_CLOSE_OK (SYNTHETIC_ONLY)'
                : 'F02_LOCAL_PRESENCE_REAL_SFTP_UPLOAD_OK (SYNTHETIC_ONLY)';
            $writeSftp($sftpAbort ? 'abort' : 'complete', $uploadMarker);
        }
        if (! $sftpEligibility) {
            presenceCheck(file_get_contents($folders[1] . '/backup_final.cfg') === $bytes
                && file_get_contents($folders[2] . '/backup_upload.part') === $bytes
                && ! file_exists($folders[1] . '/backup_upload.part')
                && ! file_exists($folders[2] . '/backup_final.cfg'), 'exact SFTP arrivals and partial isolation');
        }
    }
    foreach ($load || $sftpEligibility ? $folders : [1 => $folders[1]] as $index => $folder) {
        $files[$index] = $folder . '/backup_final.cfg';
        if (! $protocolArrival) {
            presenceCheck(file_put_contents($files[$index], $bytes) === strlen($bytes), 'synthetic file');
        }
        if ($load) {
            foreach (range(1, 24) as $noise) {
                presenceCheck(file_put_contents($folder . '/noise-' . $noise . '.txt', $bytes) === strlen($bytes), 'nonmatching synthetic file');
            }
        }
    }

    if ($manual) {
        // Separate dormant rules, sharing only the approved fixture folders.
        foreach ($mixedLoad ? range(1, 10) : [1, 2] as $index) {
            $manualTasks[$index] = Task::factory()->create([
                'task_command' => LocalBackupPresenceOccurrenceClaim::TASK_COMMAND,
                'task_cron' => '* * * * *',
                'task_devices' => true,
                'task_categories' => false,
                'task_tags' => false,
                'task_email_notify' => false,
                'download_report_notify' => false,
                'verbose_download_report_notify' => false,
                'is_system' => false,
                'is_paused' => 1,
            ]);
            $manualTasks[$index]->device()->attach($devices[$index]->id);
            $manualRules[$index] = LocalBackupPresenceRule::create([
                'task_id' => $manualTasks[$index]->id,
                'device_id' => $devices[$index]->id,
                'directory_alias' => 'synthetic',
                'relative_directory' => 'device-' . $index,
                'pattern_mode' => 'glob',
                'filename_pattern' => $mixedLoad && $index % 2 === 0 ? 'missing_*.cfg' : 'backup_*.cfg',
                'quiet_seconds' => ! $mixedLoad && $index === 1 ? 2 : null,
                'deadline_seconds' => $mixedLoad ? 600 : 180,
            ]);
        }
    }

    $schedule = $kernel->resolveConsoleSchedule();
    $find = static function (string $name) use ($schedule, $app) {
        $events = array_values(array_filter($schedule->events(), static fn ($event): bool => $event->description === $name));
        presenceCheck(count($events) === 1 && $events[0]->isDue($app), 'actual named due event');

        return $events[0];
    };
    $reserve = $find('f02-local-presence-reserve-due');
    $dispatch = $find('f02-local-presence-reconcile-pending');
    $manualDispatch = $manual ? $find('f02-local-presence-reconcile-manual') : null;

    // Start close to a real minute boundary, leaving time for the first
    // observation before the shorter 60-second deadline. No frozen clock.
    $until = microtime(true) + 65;
    while (CarbonImmutable::now('UTC')->second > 3) {
        presenceCheck(microtime(true) < $until, 'wait for real minute boundary');
        usleep(100000);
    }
    $start = hrtime(true);
    $reserve->run($app);
    $reservationMillis = (hrtime(true) - $start) / 1000000;
    $runs = [];
    foreach ($rules as $index => $rule) {
        $runs[$index] = $rule->runs()->sole();
        presenceCheck($runs[$index]->status === 'pending'
            && $runs[$index]->getRawOriginal('scheduled_at_utc') === $runs[1]->getRawOriginal('scheduled_at_utc')
            && $runs[$index]->getRawOriginal('last_observed_at_utc') === null
            && (int) $runs[$index]->device_id === (int) $devices[$index]->id, 'durable unobserved occurrence');
    }
    presenceCheck($queue->size('LocalBackupPresence') === 0, 'same tick before queue handoff');
    $reserve->run($app);
    foreach ($rules as $rule) {
        presenceCheck($rule->runs()->count() === 1, 'reservation replay');
    }
    $start = hrtime(true);
    $dispatch->run($app);
    $dispatchMillis = (hrtime(true) - $start) / 1000000;
    $dispatch->run($app);
    presenceCheck($queue->size('LocalBackupPresence') === $count, 'exact jobs and cooldown replay');
    echo "F02_PRESENCE_DURABLE_SCHEDULE_OK (SYNTHETIC_ONLY)\n";

    if ($manual) {
        $sessions = app(LocalBackupPresenceManualSessions::class);
        foreach ($manualRules as $index => $rule) {
            $manualSessions[$index] = $sessions->start((int) $rule->id);
            presenceCheck($manualSessions[$index]->status === 'queued'
                && $sessions->start((int) $rule->id)->id === $manualSessions[$index]->id, 'manual admission replay');
        }
        if ($mixedLoad) {
            $manualDispatch->run($app);
            presenceCheck($queue->size('LocalBackupPresence') === 100, 'scheduled backlog blocks manual dispatch');
            foreach ($manualSessions as $session) {
                presenceCheck($session->fresh()->getRawOriginal() === $session->getRawOriginal(), 'manual session unchanged under backlog');
            }
            echo "F02_MANUAL_LOAD_BACKPRESSURE_OK (SYNTHETIC_ONLY)\n";
        } else {
            $manualDispatch->run($app);
            $manualDispatch->run($app);
            presenceCheck($queue->size('LocalBackupPresence') === $count + 2, 'exact mixed queue and cooldown');
            foreach ($manualSessions as $session) {
                presenceCheck($session->fresh()->dispatch_not_before !== null
                    && $session->fresh()->next_observation_at === $session->requested_at, 'manual dispatch reservation preserves due time');
            }
            echo "F02_MANUAL_MIXED_DISPATCH_OK (SYNTHETIC_ONLY)\n";
        }
    }

    if ($crash) {
        presenceCrashProbe($root, $rules[1], $runs[1], $dispatch, $app);
    } elseif ($transactionCrash) {
        $phase = match ($mode) {
            '3' => 'precommit',
            '4' => 'postcommit',
            default => 'timeout',
        };
        presenceTransactionCrashProbe($root, $fixture, $phase, $rules[1], $runs[1], $dispatch, $app);
    } else {
        $master = new Process([PHP_BINARY, 'artisan', 'horizon', '--environment=production'], $root, null, null, $mixedLoad ? 430 : ($sftpDeadline ? 240 : 150));
        $workerStart = hrtime(true);
        $master->start();
        $await = static function (Closure $condition, string $label, int $timeout = 40) use ($master): void {
            $until = microtime(true) + $timeout;
            while (! $condition()) {
                presenceCheck($master->isRunning() && microtime(true) < $until, $label);
                usleep(200000);
            }
        };
        if ($load) {
            $ids = array_map(static fn ($run): int => (int) $run->id, $runs);
            $await(static fn (): bool => LocalBackupPresenceRun::whereIn('id', $ids)->where('status', 'present')->count() === $count
                && $queue->size('LocalBackupPresence') === 0, '100-rule queue drain', 50);
            $drainMillis = (hrtime(true) - $workerStart) / 1000000;
            presenceCheck($drainMillis <= 50000, '50-second candidate drain budget');
            $terminal = [];
            foreach ($runs as $index => $run) {
                $final = $run->fresh();
                presenceCheck($final->status === 'present'
                    && $final->reason === 'matching_file_observed'
                    && $final->matched_filename === 'backup_final.cfg'
                    && (int) $final->device_id === (int) $devices[$index]->id
                    && $final->getRawOriginal('last_observed_at_utc') < $final->getRawOriginal('deadline_at_utc')
                    && $final->stability_baseline === null, 'exact per-device load evidence');
                $terminal[$index] = $final->getRawOriginal();
            }
            $dispatch->run($app);
            presenceCheck($queue->size('LocalBackupPresence') === 0, 'load terminal replay queue empty');
            foreach ($runs as $index => $run) {
                presenceCheck($run->fresh()->getRawOriginal() === $terminal[$index], 'load terminal replay unchanged');
            }
            printf("F02_PRESENCE_LOAD_METRICS rules=%d files=%d reserve_ms=%.2f dispatch_ms=%.2f drain_ms=%.2f\n",
                $count, $count * 25, $reservationMillis, $dispatchMillis, $drainMillis);
            echo "F02_PRESENCE_100_RULE_HORIZON_OK (SYNTHETIC_ONLY)\n";
            if ($mixedLoad) {
                $manualIds = array_map(static fn ($session): string => $session->id, $manualSessions);
                $completed = static fn (): int => LocalBackupPresenceManualSession::whereIn('id', $manualIds)
                    ->whereIn('status', ['present', 'absent'])->count();
                $reservedCount = static fn (): int => LocalBackupPresenceManualSession::whereIn('id', $manualIds)
                    ->whereNotNull('dispatch_not_before')->count();
                $manualStart = hrtime(true);
                $lastTick = intdiv(time(), 60);
                for ($batch = 1; $batch <= 5; $batch++) {
                    // Real minute boundaries, no clock, lease or cooldown overrides.
                    $await(static fn (): bool => intdiv(time(), 60) > $lastTick, 'next real manual scheduler minute', 65);
                    $lastTick = intdiv(time(), 60);
                    presenceCheck($manualDispatch->isDue($app)
                        && $queue->size('LocalBackupPresence') === 0
                        && $reservedCount() === ($batch - 1) * 2, 'manual batch preflight');
                    $manualDispatch->run($app);
                    presenceCheck($reservedCount() === $batch * 2, 'exact two new manual dispatch reservations');
                    $await(static fn (): bool => $completed() === $batch * 2
                        && $queue->size('LocalBackupPresence') === 0, 'manual batch terminal drain', 40);
                }
                $manualMillis = (hrtime(true) - $manualStart) / 1000000;
                presenceCheck($manualMillis <= 360000 && LocalBackupPresenceManualSession::count() === 10, 'bounded manual load completion');
                $manualTerminal = [];
                foreach ($manualSessions as $index => $session) {
                    $final = $session->fresh();
                    $positive = $index % 2 !== 0;
                    presenceCheck($final->status === ($positive ? 'present' : 'absent')
                        && $final->result['reason'] === ($positive ? 'matching_file_observed' : 'no_matching_file')
                        && ($final->result['filename'] ?? null) === ($positive ? 'backup_final.cfg' : null)
                        && $final->result['verified_success'] === false
                        && $final->result['persistent_check_run'] === false
                        && $final->continuation === null && $final->next_observation_at === null
                        && $final->expires_at === $session->expires_at
                        && time() < $final->expires_at, 'exact manual load evidence');
                    $manualTerminal[$index] = $final->getRawOriginal();
                    Bus::dispatch(new LocalBackupPresenceManualObserveJob((int) $manualRules[$index]->id, $session->id));
                }
                $await(static fn (): bool => $queue->size('LocalBackupPresence') === 0, 'manual load duplicate drain');
                $manualDispatch->run($app);
                $dispatch->run($app);
                presenceCheck($queue->size('LocalBackupPresence') === 0, 'mixed load terminal replay queue empty');
                foreach ($manualSessions as $index => $session) {
                    presenceCheck($session->fresh()->getRawOriginal() === $manualTerminal[$index], 'manual load terminal replay unchanged');
                }
                foreach ($runs as $index => $run) {
                    presenceCheck($run->fresh()->getRawOriginal() === $terminal[$index], 'scheduled terminal unchanged during manual batches');
                }
                printf("F02_MANUAL_LOAD_METRICS sessions=10 batches=5 manual_ms=%.2f\n", $manualMillis);
                echo "F02_MANUAL_LOAD_BOUNDED_BATCHES_OK (SYNTHETIC_ONLY)\n";
                echo "F02_MANUAL_LOAD_TERMINAL_REPLAY_OK (SYNTHETIC_ONLY)\n";
            }
        } elseif ($sftpEligibility) {
            $negativeIds = array_map(static fn ($run): int => (int) $run->id, array_slice($runs, 1));
            $ineligible = static fn (): int => LocalBackupPresenceRun::whereIn('id', $negativeIds)->where('reason', 'no_eligible_file')->where('status', 'pending')->count();
            $await(static fn (): bool => $runs[1]->fresh()->reason === 'stability_wait'
                && $ineligible() === 4 && $queue->size('LocalBackupPresence') === 0, 'actual SFTP eligibility initial observations');
            foreach ($runs as $index => $run) {
                $observed = $run->fresh();
                presenceCheck($observed->status === 'pending' && $observed->criteria_snapshot['minimum_bytes'] === 8
                    && $observed->criteria_snapshot['maximum_age_seconds'] === 600
                    && $observed->getRawOriginal('last_observed_at_utc') !== null
                    && ($index === 1 ? $observed->matched_filename === 'backup_final.cfg' : $observed->matched_filename === null), 'exact initial size/freshness evidence');
            }
            echo "F02_LOCAL_PRESENCE_SFTP_ELIGIBILITY_PENDING_OK (SYNTHETIC_ONLY)\n";
            $deadline = CarbonImmutable::parse($runs[2]->getRawOriginal('deadline_at_utc'), 'UTC');
            $await(static fn (): bool => CarbonImmutable::now('UTC')->greaterThanOrEqualTo($deadline->addSecond()), 'real eligibility deadline', 70);
            $dispatch->run($app);
            $await(static fn (): bool => $runs[1]->fresh()->status === 'present'
                && LocalBackupPresenceRun::whereIn('id', $negativeIds)->where('status', 'absent')->count() === 4
                && $queue->size('LocalBackupPresence') === 0, 'actual eligibility terminal outcomes');
            $terminal = [];
            foreach ($runs as $index => $run) {
                $final = $run->fresh();
                presenceCheck($final->reason === ($index === 1 ? 'stable_matching_file_observed' : 'no_eligible_file')
                    && $final->matched_filename === ($index === 1 ? 'backup_final.cfg' : null)
                    && $final->stability_baseline === null && $final->directory_identity === null, 'exact terminal size/freshness evidence');
                $terminal[$index] = $final->getRawOriginal();
            }
            $dispatch->run($app);
            presenceCheck($queue->size('LocalBackupPresence') === 0, 'eligibility replay queue empty');
            foreach ($runs as $index => $run) {
                presenceCheck($run->fresh()->getRawOriginal() === $terminal[$index], 'eligibility terminal replay unchanged');
            }
            echo "F02_LOCAL_PRESENCE_SFTP_ELIGIBILITY_OUTCOMES_OK (METADATA_ONLY)\n";
        } else {
            $await(static fn (): bool => $runs[1]->fresh()->reason === 'stability_wait'
                && $runs[2]->fresh()->reason === 'no_matching_file'
                && $queue->size('LocalBackupPresence') === 0, 'actual initial worker observations');
            presenceCheck($runs[1]->fresh()->status === 'pending' && $runs[2]->fresh()->status === 'pending', 'initial outcomes pending');
            if ($sftpRewrite) {
                $first = $runs[1]->fresh()->stability_baseline;
                presenceCheck(is_array($first) && count($first['scan']['files']) === 1
                    && $first['scan']['files'][0]['size'] === strlen($bytes), 'original persisted SFTP baseline');
                if ($sftpLive) {
                    presenceCheck($liveWriter->isRunning() && file_put_contents($fixture . '/live-append', "go\n") === 3, 'release same-handle append');
                    $awaitLiveMarker($liveWriter, 'F02_LOCAL_PRESENCE_SFTP_OPEN_APPEND_OK (SYNTHETIC_ONLY)');
                } else {
                    $writeSftp('rewrite', 'F02_LOCAL_PRESENCE_SFTP_REWRITE_OK (SYNTHETIC_ONLY)');
                }
                presenceCheck(file_get_contents($folders[1] . '/backup_final.cfg') === $bytes . "updated\n"
                    && $runs[1]->fresh()->stability_baseline === $first, 'changed bytes before next observation');
            }
            if ($manual) {
                $await(static fn (): bool => $manualSessions[1]->fresh()->status === 'pending'
                    && $manualSessions[2]->fresh()->status === 'absent'
                    && $queue->size('LocalBackupPresence') === 0, 'actual initial manual observations');
                $pending = $manualSessions[1]->fresh();
                $negative = $manualSessions[2]->fresh();
                presenceCheck($pending->result['reason'] === 'stability_wait'
                    && is_array($pending->continuation)
                    && $pending->next_observation_at !== null
                    && $negative->result['reason'] === 'no_matching_file'
                    && $negative->continuation === null
                    && $negative->next_observation_at === null, 'manual pending and immediate absence');
                echo "F02_MANUAL_INITIAL_OBSERVATIONS_OK (SYNTHETIC_ONLY)\n";
            }
            $deadline = CarbonImmutable::parse($runs[2]->getRawOriginal('deadline_at_utc'), 'UTC');
            $await(static fn (): bool => CarbonImmutable::now('UTC')->greaterThanOrEqualTo($deadline->addSecond()), 'real deadline elapsed', 70);
            $dispatch->run($app);
            if ($sftpRewrite) {
                $await(static fn (): bool => $runs[1]->fresh()->stability_baseline !== $first
                    && $runs[2]->fresh()->status === 'absent'
                    && $queue->size('LocalBackupPresence') === 0, 'real second observation after SFTP rewrite');
                $changed = $runs[1]->fresh();
                $second = $changed->stability_baseline;
                presenceCheck($changed->status === 'pending' && $changed->reason === 'stability_wait'
                    && is_array($second) && $second['observed_at'] > $first['observed_at']
                    && count($second['scan']['files']) === 1
                    && $second['scan']['files'][0]['size'] === strlen($bytes . "updated\n"), 'changed file reset persisted quiet baseline');
                echo "F02_LOCAL_PRESENCE_SFTP_BASELINE_RESET_OK (SYNTHETIC_ONLY)\n";
                if ($sftpDeadline) {
                    $writeSftp('rewrite-again', 'F02_LOCAL_PRESENCE_SFTP_SECOND_REWRITE_OK (SYNTHETIC_ONLY)');
                    presenceCheck(file_get_contents($folders[1] . '/backup_final.cfg') === $bytes . "updated\nagain\n"
                        && $runs[1]->fresh()->stability_baseline === $second, 'second rewrite before third observation');
                }
                $tick = $deadline->addMinute()->addSecond();
                $await(static fn (): bool => CarbonImmutable::now('UTC')->greaterThanOrEqualTo($tick)
                    && CarbonImmutable::now('UTC')->greaterThanOrEqualTo(CarbonImmutable::parse($changed->getRawOriginal('dispatch_not_before_utc'), 'UTC')), 'next real dispatch after reset', 70);
                $dispatch->run($app);
                if ($sftpDeadline) {
                    $await(static fn (): bool => $runs[1]->fresh()->stability_baseline !== $second
                        && $queue->size('LocalBackupPresence') === 0, 'third observation after second rewrite');
                    $thirdRun = $runs[1]->fresh();
                    $third = $thirdRun->stability_baseline;
                    $expires = CarbonImmutable::parse($thirdRun->getRawOriginal('deadline_at_utc'), 'UTC');
                    $lastObserved = CarbonImmutable::parse($thirdRun->getRawOriginal('last_observed_at_utc'), 'UTC');
                    presenceCheck($thirdRun->status === 'pending' && $thirdRun->reason === 'stability_wait'
                        && is_array($third) && $third['observed_at'] > $second['observed_at']
                        && count($third['scan']['files']) === 1
                        && $third['scan']['files'][0]['size'] === strlen($bytes . "updated\nagain\n")
                        && $lastObserved->lessThan($expires)
                        && $expires->getTimestamp() - $lastObserved->getTimestamp() <= 60, 'second baseline reset in final minute');
                    echo "F02_LOCAL_PRESENCE_SFTP_SECOND_RESET_OK (SYNTHETIC_ONLY)\n";
                    $await(static fn (): bool => CarbonImmutable::now('UTC')->greaterThanOrEqualTo($expires->addSecond())
                        && CarbonImmutable::now('UTC')->greaterThanOrEqualTo(CarbonImmutable::parse($thirdRun->getRawOriginal('dispatch_not_before_utc'), 'UTC')), 'real stability deadline elapsed', 70);
                    $dispatch->run($app);
                }
            }
            if ($manual) {
                // Real quiet interval and cooldown; no clock or DB manipulation.
                $await(static fn (): bool => time() >= max($pending->next_observation_at, $pending->dispatch_not_before), 'real manual continuation due', 65);
                $manualDispatch->run($app);
                $manualDispatch->run($app);
                $await(static fn (): bool => $manualSessions[1]->fresh()->status === 'present'
                    && $queue->size('LocalBackupPresence') === 0, 'actual manual stable completion');
                $positive = $manualSessions[1]->fresh();
                presenceCheck($positive->result['reason'] === 'stable_matching_file_observed'
                    && $positive->result['filename'] === 'backup_final.cfg'
                    && $positive->result['verified_success'] === false
                    && $positive->result['persistent_check_run'] === false
                    && $positive->continuation === null
                    && $positive->next_observation_at === null
                    && $positive->expires_at === $pending->expires_at
                    && $negative->fresh()->getRawOriginal() === $negative->getRawOriginal(), 'exact manual terminal evidence');
                echo "F02_MANUAL_REAL_HORIZON_STABILITY_OK (SYNTHETIC_ONLY)\n";

                Bus::dispatch(new LocalBackupPresenceManualObserveJob((int) $manualRules[1]->id, $positive->id));
                Bus::dispatch(new LocalBackupPresenceManualObserveJob((int) $manualRules[2]->id, $negative->id));
                $await(static fn (): bool => $queue->size('LocalBackupPresence') === 0, 'actual terminal duplicate drain');
                $manualDispatch->run($app);
                presenceCheck($queue->size('LocalBackupPresence') === 0
                    && $positive->fresh()->getRawOriginal() === $positive->getRawOriginal()
                    && $negative->fresh()->getRawOriginal() === $negative->getRawOriginal(), 'manual terminal replay unchanged');
                echo "F02_MANUAL_TERMINAL_REPLAY_OK (SYNTHETIC_ONLY)\n";
            }
            $expectedStatus = $sftpDeadline ? 'absent' : 'present';
            $await(static fn (): bool => $runs[1]->fresh()->status === $expectedStatus
                && $runs[2]->fresh()->status === 'absent' && $queue->size('LocalBackupPresence') === 0, 'actual terminal outcomes');
            $present = $runs[1]->fresh();
            $absent = $runs[2]->fresh();
            $expectedReason = $sftpDeadline ? 'stability_deadline_elapsed' : 'stable_matching_file_observed';
            presenceCheck($present->reason === $expectedReason && $present->matched_filename === 'backup_final.cfg'
                && $absent->reason === 'no_matching_file' && $absent->matched_filename === null
                && $present->stability_baseline === null && $absent->stability_baseline === null, 'exact terminal evidence');
            if ($sftpDeadline) {
                presenceCheck($present->getRawOriginal('last_observed_at_utc') === $thirdRun->getRawOriginal('last_observed_at_utc')
                    && $present->getRawOriginal('first_observed_at_utc') === $thirdRun->getRawOriginal('first_observed_at_utc')
                    && $present->directory_identity === null
                    && file_get_contents($folders[1] . '/backup_final.cfg') === $bytes . "updated\nagain\n", 'expiry preserves observation and actual file');
                echo "F02_LOCAL_PRESENCE_SFTP_STABILITY_DEADLINE_OK (METADATA_ONLY)\n";
            } else {
                echo "F02_PRESENCE_REAL_HORIZON_MIXED_OUTCOMES_OK (SYNTHETIC_ONLY)\n";
            }

            $dispatch->run($app);
            presenceCheck($queue->size('LocalBackupPresence') === 0
                && $present->fresh()->getRawOriginal() === $present->getRawOriginal()
                && $absent->fresh()->getRawOriginal() === $absent->getRawOriginal(), 'terminal reconciliation replay');
        }
    }
    foreach ($rules as $rule) {
        presenceCheck($rule->runs()->count() === 1, 'no extra occurrence');
    }
    foreach ($manualRules as $rule) {
        presenceCheck($rule->runs()->count() === 0 && $rule->fresh()->enabled === false, 'no scheduled manual occurrence or activation');
    }
    foreach ($nativeQueues as $nativeQueue) {
        presenceCheck(Queue::connection('redis')->size($nativeQueue) === 0, 'no native work');
    }
    presenceCheck([ExternalBackupCheckRun::count(), ExternalBackupFileReceipt::count(), DB::table('custom_backup_notification_deliveries')->count()] === $before, 'no receipt or notification');
    foreach ($files as $index => $file) {
        if ($sftpEligibility) {
            clearstatcache(true, $file);
            presenceCheck(file_get_contents($file) === $eligibilityBytes[$index]
                && filemtime($file) === $eligibilityTimes[$index], 'SFTP eligibility content and mtime unchanged');
            continue;
        }
        $expectedBytes = $sftpDeadline ? $bytes . "updated\nagain\n" : ($sftpRewrite ? $bytes . "updated\n" : $bytes);
        presenceCheck(file_get_contents($file) === $expectedBytes, 'no matching file mutation');
    }
    if ($ftp) {
        presenceCheck(file_get_contents($folders[2] . '/backup_upload.part') === $bytes
            && ! file_exists($folders[2] . '/backup_final.cfg')
            && $runs[1]->fresh()->status === 'present'
            && $runs[1]->fresh()->reason === 'stable_matching_file_observed'
            && $runs[2]->fresh()->status === 'absent'
            && $runs[2]->fresh()->reason === 'no_matching_file', 'FTP metadata-only outcomes and unchanged partial');
        echo $ftps ? "F02_LOCAL_PRESENCE_REAL_FTPS_HORIZON_OK (METADATA_ONLY)\n" : "F02_LOCAL_PRESENCE_REAL_FTP_HORIZON_OK (METADATA_ONLY)\n";
    } elseif ($sftpEligibility) {
        echo "F02_LOCAL_PRESENCE_SFTP_ELIGIBILITY_INTEGRITY_OK (METADATA_ONLY)\n";
    } elseif ($sftp) {
        presenceCheck(file_get_contents($folders[2] . '/backup_upload.part') === $bytes
            && ! file_exists($folders[2] . '/backup_final.cfg'), 'nonmatching SFTP file unchanged');
        if ($sftpDeadline) {
            presenceCheck($runs[1]->fresh()->status === 'absent'
                && $runs[1]->fresh()->reason === 'stability_deadline_elapsed'
                && $runs[2]->fresh()->status === 'absent'
                && $runs[2]->fresh()->reason === 'no_matching_file', 'distinct terminal absence reasons');
            echo "F02_LOCAL_PRESENCE_SFTP_DEADLINE_INTEGRITY_OK (METADATA_ONLY)\n";
        } elseif ($sftpRewrite) {
            presenceCheck($runs[1]->fresh()->status === 'present'
                && $runs[1]->fresh()->reason === 'stable_matching_file_observed'
                && $runs[1]->fresh()->getRawOriginal('last_observed_at_utc') > $changed->getRawOriginal('last_observed_at_utc'), 'third observation stable after rewrite');
            if ($sftpLive) {
                presenceCheck($liveWriter->isRunning() && ! file_exists($fixture . '/live-close'), 'terminal presence before permitted SFTP close');
                echo "F02_LOCAL_PRESENCE_SFTP_OPEN_PRESENT_BEFORE_CLOSE_OK (METADATA_ONLY)\n";
                presenceCheck(file_put_contents($fixture . '/live-close', "go\n") === 3, 'release same-handle close');
                $liveWriter->wait();
                presenceCheck($liveWriter->isSuccessful() && in_array('F02_LOCAL_PRESENCE_SFTP_OPEN_CLOSE_ACK_OK (SYNTHETIC_ONLY)', explode("\n", trim($liveWriter->getOutput())), true), 'actual FSTAT and CLOSE acknowledged on same handle');
                presenceCheck(file_get_contents($folders[1] . '/backup_final.cfg') === $bytes . "updated\n", 'final bytes after SFTP close');
                echo "F02_LOCAL_PRESENCE_SFTP_OPEN_CLOSE_ACK_OK (SYNTHETIC_ONLY)\n";
            } else {
                echo "F02_LOCAL_PRESENCE_SFTP_REWRITE_STABLE_OK (METADATA_ONLY)\n";
            }
        } elseif ($sftpIsolation) {
            presenceCheck($runs[1]->fresh()->status === 'present'
                && $runs[1]->fresh()->reason === 'stable_matching_file_observed'
                && $runs[2]->fresh()->status === 'absent'
                && $runs[2]->fresh()->reason === 'no_matching_file', 'isolated uploader observations');
            echo "F02_LOCAL_PRESENCE_SFTP_DISTINCT_JAILS_HORIZON_OK (METADATA_ONLY)\n";
        } elseif ($sftpAbort) {
            presenceCheck($runs[1]->fresh()->status === 'present'
                && $runs[1]->fresh()->reason === 'stable_matching_file_observed'
                && $runs[2]->fresh()->status === 'absent'
                && $runs[2]->fresh()->reason === 'no_matching_file', 'interrupted SFTP metadata-only boundary');
            echo "F02_LOCAL_PRESENCE_SFTP_ABORT_BOUNDARY_OK (METADATA_ONLY_NOT_VERIFIED)\n";
        } else {
            echo "F02_LOCAL_PRESENCE_REAL_SFTP_HORIZON_OK (METADATA_ONLY)\n";
        }
    }
    if ($load) {
        foreach ($folders as $folder) {
            foreach (range(1, 24) as $noise) {
                presenceCheck(file_get_contents($folder . '/noise-' . $noise . '.txt') === $bytes, 'no nonmatching file mutation');
            }
        }
        echo "F02_PRESENCE_100_RULE_INTEGRITY_OK (SYNTHETIC_ONLY)\n";
    }
    if ($crash) {
        echo "F02_PRESENCE_CRASH_CONCURRENCY_INTEGRITY_OK (SYNTHETIC_ONLY)\n";
    }
    if ($transactionCrash) {
        echo "F02_PRESENCE_TRANSACTION_CRASH_INTEGRITY_OK (SYNTHETIC_ONLY)\n";
    }
    if ($manual) {
        echo "F02_MANUAL_MIXED_INTEGRITY_OK (SYNTHETIC_ONLY)\n";
    }
    if ($mixedLoad) {
        presenceCheck(DB::table('failed_jobs')->count() === $failedJobsBefore
            && LocalBackupPresenceManualSession::count() === 10, 'mixed load no failed jobs or extra sessions');
        echo "F02_MANUAL_LOAD_INTEGRITY_OK (SYNTHETIC_ONLY)\n";
    }
    echo "F02_PRESENCE_TERMINAL_REPLAY_OK (SYNTHETIC_ONLY)\n";
} catch (Throwable $exception) {
    $failed = true;
    $message = $exception->getMessage();
    fwrite(STDERR, ($exception instanceof RuntimeException && str_starts_with($message, 'F02 presence probe failed: ')
        ? $message : 'F02 presence probe failed: ' . get_class($exception)) . PHP_EOL);
} finally {
    if ($liveWriter !== null) {
        if ($liveWriter->isRunning()) {
            $failed = true;
            $liveWriter->stop(2);
        }
        // Only a container ID generated by Docker for this disposable run.
        $cidPath = $fixture . '/live.cid';
        if (is_file($cidPath)) {
            $cid = trim((string) file_get_contents($cidPath));
            if (preg_match('/\A[0-9a-f]{64}\z/', $cid) === 1) {
                $inspect = new Process(['docker', 'container', 'inspect', $cid], $root, null, null, 10);
                $inspect->run();
                if ($inspect->isSuccessful()) {
                    $remove = new Process(['docker', 'container', 'rm', '-f', $cid], $root, null, null, 15);
                    $remove->run();
                    $failed = $failed || ! $remove->isSuccessful();
                }
            } else {
                $failed = true;
            }
        }
        foreach (['live.cid', 'live-append', 'live-close'] as $control) {
            $controlPath = $fixture . '/' . $control;
            if (is_file($controlPath)) {
                unlink($controlPath);
            }
        }
    }
    if ($master !== null && $master->isRunning()) {
        $master->signal(SIGINT);
        $until = microtime(true) + 15;
        while ($master->isRunning() && microtime(true) < $until) {
            usleep(200000);
        }
        if ($master->isRunning()) {
            $master->stop(2);
            $failed = true;
        }
    }
    foreach ($rules as $rule) {
        LocalBackupPresenceRun::where('rule_id', $rule->id)->delete();
        $rule->delete();
    }
    foreach ($tasks as $task) {
        $task->device()->detach();
        $task->delete();
    }
    foreach ($manualRules as $rule) {
        $rule->delete();
    }
    foreach ($manualTasks as $task) {
        $task->device()->detach();
        $task->delete();
    }
    foreach ($devices as $device) {
        $device->delete();
    }
    foreach ($folders as $folder) {
        if (is_file($folder . '/backup_final.cfg')) {
            unlink($folder . '/backup_final.cfg');
        }
        if ($load) {
            foreach (range(1, 24) as $noise) {
                $path = $folder . '/noise-' . $noise . '.txt';
                if (is_file($path)) {
                    unlink($path);
                }
            }
        }
        if ($protocolArrival && is_file($folder . '/backup_upload.part')) {
            unlink($folder . '/backup_upload.part');
        }
        if (is_dir($folder)) {
            rmdir($folder);
        }
    }
}

if ($mixedLoad && LocalBackupPresenceManualSession::count() !== 0) {
    $failed = true;
}

exit($failed ? 1 : 0);
