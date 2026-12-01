<?php

/**
 * Hosted-only real process termination during the strict receipt transaction.
 * Runs the actual follow-up job and compiled verifier with synthetic files.
 * Test-local SQL event barriers only; no application crash hooks or real queue.
 */

use App\Jobs\ExternalBackupFollowUpObservationJob;
use App\Models\Device;
use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupFileReceipt;
use App\Models\ExternalBackupRule;
use App\Models\Task;
use App\Services\ExternalBackups\ExternalBackupDirectoryScanner;
use App\Services\ExternalBackups\ExternalBackupFollowUpDispatch;
use App\Services\ExternalBackups\ExternalBackupOccurrenceClaimService;
use App\Services\ExternalBackups\ExternalBackupReceiptTokenFactory;
use App\Services\ExternalBackups\ExternalBackupRunStateService;
use App\Services\ExternalBackups\ExternalBackupSafeDigestAdapter;
use Carbon\CarbonImmutable;
use Illuminate\Contracts\Console\Kernel;
use Illuminate\Database\Events\QueryExecuted;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Queue;
use Symfony\Component\Process\Process;

if (getenv('GITHUB_ACTIONS') !== 'true' || getenv('RUNNER_ENVIRONMENT') !== 'github-hosted'
    || getenv('F02_SYNTHETIC_ATOMIC_CRASH') !== '1' || getenv('APP_ENV') !== 'testing'
    || getenv('DB_HOST') !== '127.0.0.1' || getenv('DB_DATABASE') !== 'v8core_test') {
    exit(2);
}

function atomicCrashCheck(bool $ok, string $stage): void
{
    if (! $ok) {
        throw new RuntimeException('F02 atomic crash probe failed: ' . $stage);
    }
}

function atomicCrashFailure(Throwable $exception): void
{
    fwrite(STDERR, ($exception instanceof RuntimeException && str_starts_with($exception->getMessage(), 'F02 atomic crash probe failed: ')
        ? $exception->getMessage() : 'F02 atomic crash probe failed: ' . get_class($exception)) . PHP_EOL);
}

$fail = static function (Throwable $exception): never {
    atomicCrashFailure($exception);
    exit(1);
};
set_exception_handler($fail);

$root = dirname(__DIR__, 3);
require $root . '/vendor/autoload.php';
$app = require $root . '/bootstrap/app.php';
$app->loadEnvironmentFrom('.env.testing');
$app->make(Kernel::class)->bootstrap();
set_exception_handler($fail);

atomicCrashCheck($app->environment('testing') && config('database.default') === 'mysql'
    && config('database.connections.mysql.host') === '127.0.0.1'
    && DB::connection()->getDatabaseName() === 'v8core_test'
    && DB::transactionLevel() === 0, 'disposable MySQL configuration');
atomicCrashCheck(config('mail.default') === 'log', 'log-only mailer');
atomicCrashCheck(config('external-backups.intake_root') === ''
    && config('external-backups.runtime_enabled') === false
    && config('external-backups.queue_enabled') === false
    && config('external-backups.receipt_acceptance_enabled') === false
    && config('external-backups.finalization_approved') === false, 'strict intake and runtime gates initially off');
foreach (['custom-backup-notifications.enabled', 'rconfig-native-backup-notifications.enabled', 'rconfig-telegram.enabled', 'rconfig-backup-email.enabled', 'rconfig-whatsapp.enabled'] as $flag) {
    atomicCrashCheck(config($flag) === false, 'notification gate off');
}

$runnerTemp = realpath((string) getenv('RUNNER_TEMP'));
$binary = getenv('F02_NATIVE_E2E_BINARY');
atomicCrashCheck($runnerTemp !== false && is_string($binary) && $binary === $runnerTemp . '/rconfig-f02-safe-digest'
    && is_file($binary) && is_executable($binary) && ! is_link($binary), 'compiled hosted verifier');

function atomicCrashFolder(string $folder): bool
{
    return is_dir($folder) && ! is_link($folder) && realpath($folder) === $folder
        && dirname($folder) === realpath(sys_get_temp_dir())
        && preg_match('/\Arconfig_f02_atomic_crash_[a-f0-9]{16}\z/D', basename($folder)) === 1
        && (fileperms($folder) & 0777) === 0700;
}

function atomicCrashConfigure(string $folder, string $binary): void
{
    atomicCrashCheck(atomicCrashFolder($folder) && is_dir($folder . '/intake')
        && ! is_link($folder . '/intake') && realpath($folder . '/intake') === $folder . '/intake'
        && (fileperms($folder . '/intake') & 0777) === 0700, 'private synthetic intake');
    config([
        'external-backups.runtime_enabled' => true,
        'external-backups.queue_enabled' => true,
        'external-backups.receipt_acceptance_enabled' => true,
        'external-backups.finalization_approved' => true,
        'external-backups.intake_root' => $folder . '/intake',
        'external-backups.safe_digest_binary' => $binary,
        'external-backups.receipt_hmac_key' => 'base64:' . base64_encode(str_repeat('C', 32)),
    ]);
    // This probe tests the real handler/SQL transaction, not Redis transport.
    Queue::fake();
    DB::statement('SET SESSION innodb_lock_wait_timeout = 10');
}

function atomicCrashBarrier(string $folder, string $phase): never
{
    atomicCrashCheck(file_put_contents($folder . '/ready.tmp', $phase . PHP_EOL, LOCK_EX) !== false
        && rename($folder . '/ready.tmp', $folder . '/ready'), 'atomic process barrier');
    // Bounded wait: an orphan cannot hold a SQL transaction indefinitely.
    usleep(15000000);
    throw new RuntimeException('F02 atomic crash probe failed: parent did not terminate child');
}

if ($argc === 5 && $argv[1] === 'child') {
    $folder = $argv[2];
    $phase = $argv[3];
    $runId = filter_var($argv[4], FILTER_VALIDATE_INT, ['options' => ['min_range' => 1]]);
    atomicCrashCheck(in_array($phase, ['insert', 'update', 'postcommit'], true) && $runId !== false
        && atomicCrashFolder($folder) && ! file_exists($folder . '/ready'), 'child invocation');
    atomicCrashConfigure($folder, $binary);
    $run = ExternalBackupCheckRun::with('rule', 'device')->findOrFail($runId);
    atomicCrashCheck($run->status === 'pending' && $run->device?->device_name === 'F02-ATOMIC-CRASH-CI'
        && $run->rule?->filename_pattern === 'synthetic.cfg'
        && is_file($folder . '/intake/' . $run->device_id . '/synthetic.cfg')
        && $run->stability_baseline !== null && ! $run->receipt()->exists(), 'child fixture scope');
    $generation = $run->getRawOriginal('last_observed_at_utc');
    atomicCrashCheck(is_string($generation), 'child generation');

    if ($phase !== 'postcommit') {
        DB::listen(static function (QueryExecuted $event) use ($folder, $phase, $runId): void {
            $sql = strtolower($event->sql);
            $matches = $phase === 'insert'
                ? str_contains($sql, 'insert into') && str_contains($sql, 'external_backup_file_receipts')
                : str_contains($sql, 'update ') && str_contains($sql, 'external_backup_check_runs');
            if ($matches && $event->connection->transactionLevel() > 0) {
                // Prove this is the receipt transaction, not an unrelated
                // pending observation update or an early error path.
                $inside = ExternalBackupCheckRun::query()->findOrFail($runId);
                atomicCrashCheck($event->connection->transactionLevel() === 1
                    && $inside->receipt()->count() === 1
                    && ($phase === 'insert'
                        ? $inside->status === 'pending' && $inside->stability_baseline !== null
                        : $inside->status === 'success' && $inside->stability_baseline === null
                            && $inside->getRawOriginal('followup_dispatch_not_before_utc') === null), 'exact uncommitted receipt state');
                atomicCrashBarrier($folder, $phase);
            }
        });
    }

    $app->call([new ExternalBackupFollowUpObservationJob($runId, [], $generation), 'handle']);
    atomicCrashCheck($phase === 'postcommit' && DB::transactionLevel() === 0
        && $run->fresh()->status === 'success' && $run->receipt()->count() === 1, 'actual handler committed');
    atomicCrashBarrier($folder, $phase);
}

atomicCrashCheck($argc === 1, 'parent invocation');
$folder = realpath(sys_get_temp_dir()) . '/rconfig_f02_atomic_crash_' . bin2hex(random_bytes(8));
$device = null;
$task = null;
$rule = null;
$file = null;
$deviceFolder = null;
$failed = false;
$integrity = static fn (): array => [
    Device::count(), Task::count(), ExternalBackupRule::count(), ExternalBackupCheckRun::count(),
    ExternalBackupFileReceipt::count(), DB::table('custom_backup_notification_deliveries')->count(),
];

try {
    $before = $integrity();
    atomicCrashCheck(mkdir($folder, 0700) && mkdir($folder . '/intake', 0700), 'private fixture');
    atomicCrashConfigure($folder, $binary);
    $device = Device::factory()->create(['device_name' => 'F02-ATOMIC-CRASH-CI', 'device_ip' => '192.0.2.109']);
    $task = Task::factory()->create(['task_command' => 'rconfig:check-external-backup', 'is_paused' => 0, 'is_system' => false]);
    $task->device()->attach($device->id);
    $rule = ExternalBackupRule::create([
        'task_id' => $task->id, 'device_id' => $device->id, 'pattern_mode' => 'glob',
        'filename_pattern' => 'synthetic.cfg', 'minimum_bytes' => 1,
        'quiet_seconds' => 2, 'deadline_seconds' => 180, 'enabled' => true,
    ]);
    $scheduled = CarbonImmutable::now('UTC')->startOfSecond()->subSeconds(5);
    $run = app(ExternalBackupOccurrenceClaimService::class)->claim($rule->id, $scheduled);
    $deviceFolder = $folder . '/intake/' . $device->id;
    $file = $deviceFolder . '/synthetic.cfg';
    atomicCrashCheck(mkdir($deviceFolder, 0700)
        && file_put_contents($file, "synthetic atomic receipt crash fixture\n") !== false
        && chmod($file, 0600), 'synthetic file');
    $scan = app(ExternalBackupDirectoryScanner::class)->scan(
        $folder . '/intake', (int) $device->id, $rule->filename_pattern, $rule->pattern_mode
    );
    atomicCrashCheck(count($scan['files']) === 1 && $scan['files'][0]['filename'] === 'synthetic.cfg', 'real initial scan');
    $observed = CarbonImmutable::now('UTC')->startOfSecond();
    app(ExternalBackupRunStateService::class)->recordInitialPending($run->id, $observed, 'unstable', 'synthetic.cfg', $scan);
    $generation = $observed->format('Y-m-d H:i:s');
    app(ExternalBackupFollowUpDispatch::class)->publish($run->id, $generation);
    $snapshot = $run->fresh()->getRawOriginal();
    atomicCrashCheck($snapshot['followup_dispatch_not_before_utc'] !== null && $snapshot['stability_baseline'] !== null
        && $snapshot['last_observed_at_utc'] === $generation && ! $run->receipt()->exists(), 'durable generation and cooldown');
    $waitUntil = microtime(true) + 6;
    while (CarbonImmutable::now('UTC')->lessThan($observed->addSeconds(3))) {
        atomicCrashCheck(microtime(true) < $waitUntil, 'real quiet interval');
        usleep(100000);
    }

    $crash = static function (string $phase) use ($root, $folder, $run, $snapshot, $before): void {
        $child = new Process([PHP_BINARY, __FILE__, 'child', $folder, $phase, (string) $run->id], $root, null, null, 30);
        try {
            $child->start();
            $end = microtime(true) + 10;
            while (! is_file($folder . '/ready')) {
                atomicCrashCheck($child->isRunning() && microtime(true) < $end, 'child reached ' . $phase);
                usleep(10000);
            }
            atomicCrashCheck($child->isRunning() && trim((string) file_get_contents($folder . '/ready')) === $phase, 'exact crash boundary');
            // Independent, nonlocking reads must not observe uncommitted writes.
            $visible = $run->fresh();
            if ($phase === 'postcommit') {
                atomicCrashCheck($visible->status === 'success' && $visible->receipt()->count() === 1
                    && ExternalBackupFileReceipt::count() === $before[4] + 1, 'committed state visible');
            } else {
                atomicCrashCheck($visible->getRawOriginal() === $snapshot && ! $visible->receipt()->exists()
                    && ExternalBackupFileReceipt::count() === $before[4], 'uncommitted state invisible');
            }

            // Only our independently spawned, guarded PHP child is terminated.
            $child->signal(9);
            $child->wait();
            atomicCrashCheck(! $child->isSuccessful() && $child->hasBeenSignaled() && $child->getTermSignal() === 9, 'actual SIGKILL');

            // Locking read waits for MySQL disconnect rollback, with bounded lock wait.
            $saved = DB::transaction(static fn () => ExternalBackupCheckRun::query()->whereKey($run->id)->lockForUpdate()->firstOrFail());
            if ($phase !== 'postcommit') {
                atomicCrashCheck($saved->getRawOriginal() === $snapshot && ! $saved->receipt()->exists()
                    && ExternalBackupFileReceipt::count() === $before[4], 'rollback preserved original generation');
            } else {
                atomicCrashCheck($saved->getRawOriginal() === $visible->getRawOriginal()
                    && $saved->receipt()->count() === 1, 'postcommit state survived');
            }
        } finally {
            if ($child->isRunning()) {
                $child->stop(1, 9);
            }
            foreach (['ready', 'ready.tmp'] as $name) {
                if (is_file($folder . '/' . $name)) {
                    unlink($folder . '/' . $name);
                }
            }
        }
    };

    $crash('insert');
    echo "F02_STRICT_ATOMIC_INSERT_SIGKILL_ROLLBACK_OK (SYNTHETIC_ONLY)\n";
    $crash('update');
    echo "F02_STRICT_ATOMIC_UPDATE_SIGKILL_ROLLBACK_OK (SYNTHETIC_ONLY)\n";
    // Each subprocess actually scans and invokes the compiled verifier again.
    $crash('postcommit');
    $saved = $run->fresh();
    $receipt = $saved->receipt()->sole();
    $expectedEvidence = app(ExternalBackupSafeDigestAdapter::class)->inspect($rule, $scan['files'][0]);
    $expectedToken = app(ExternalBackupReceiptTokenFactory::class)->fromDescriptorEvidence((int) $device->id, 'synthetic.cfg', $expectedEvidence);
    $accepted = CarbonImmutable::parse($receipt->getRawOriginal('accepted_at_utc'), 'UTC');
    atomicCrashCheck($saved->status === 'success' && $saved->reason === 'verified_file_receipt'
        && $saved->matched_filename === 'synthetic.cfg' && $saved->stability_baseline === null
        && $saved->getRawOriginal('followup_dispatch_not_before_utc') === null
        && $saved->getRawOriginal('scheduled_at_utc') === $snapshot['scheduled_at_utc']
        && $saved->getRawOriginal('deadline_at_utc') === $snapshot['deadline_at_utc']
        && $saved->getRawOriginal('first_observed_at_utc') === $snapshot['first_observed_at_utc']
        && $accepted->greaterThanOrEqualTo($observed->addSeconds(2))
        && $accepted->lessThan(CarbonImmutable::parse($snapshot['deadline_at_utc'], 'UTC'))
        && $saved->getRawOriginal('last_observed_at_utc') === $receipt->getRawOriginal('accepted_at_utc')
        && hash_equals($expectedToken, (string) $receipt->verified_file_token)
        && ExternalBackupFileReceipt::count() === $before[4] + 1, 'fresh finalization after rollback');
    $runOriginal = $saved->getRawOriginal();
    $receiptOriginal = $receipt->getRawOriginal();
    $app->call([new ExternalBackupFollowUpObservationJob($run->id, [], $generation), 'handle']);
    atomicCrashCheck($run->fresh()->getRawOriginal() === $runOriginal
        && $run->receipt()->sole()->getRawOriginal() === $receiptOriginal
        && ExternalBackupCheckRun::where('rule_id', $rule->id)->count() === 1
        && ExternalBackupFileReceipt::count() === $before[4] + 1
        && $integrity()[5] === $before[5], 'immutable replay and no notifications');
    echo "F02_STRICT_ATOMIC_POSTCOMMIT_SIGKILL_REPLAY_OK (SYNTHETIC_ONLY)\n";
} catch (Throwable $exception) {
    $failed = true;
    atomicCrashFailure($exception);
} finally {
    try {
        if (DB::transactionLevel() > 0) {
            DB::rollBack();
        }
        if ($rule !== null) {
            $ids = ExternalBackupCheckRun::where('rule_id', $rule->id)->pluck('id');
            ExternalBackupFileReceipt::whereIn('check_run_id', $ids)->delete();
            ExternalBackupCheckRun::whereIn('id', $ids)->delete();
            $rule->delete();
        }
        if ($task !== null) {
            DB::table('device_task')->where('task_id', $task->id)->delete();
            $task->delete();
        }
        if ($device !== null) {
            $device->delete();
        }
        if ($file !== null && is_file($file)) {
            atomicCrashCheck(unlink($file), 'file cleanup');
        }
        foreach ([$deviceFolder, $folder . '/intake', $folder] as $directory) {
            if ($directory !== null && is_dir($directory)) {
                atomicCrashCheck(rmdir($directory), 'directory cleanup');
            }
        }
        atomicCrashCheck(isset($before) && $integrity() === $before, 'fixture cleanup integrity');
    } catch (Throwable $exception) {
        $failed = true;
        atomicCrashFailure($exception);
    }
}
if (! $failed) {
    echo "F02_STRICT_ATOMIC_SIGKILL_CLEANUP_OK (SYNTHETIC_ONLY)\n";
}
exit($failed ? 1 : 0);
