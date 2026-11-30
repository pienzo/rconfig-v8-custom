<?php

/**
 * Hosted-only receipt transaction regression. No file ingestion, scheduler,
 * production publisher or external provider. Real MySQL row lock and UTC clock.
 */

use App\Models\Device;
use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupFileReceipt;
use App\Models\ExternalBackupRule;
use App\Models\Task;
use App\Services\ExternalBackups\ExternalBackupOccurrenceClaimService;
use App\Services\ExternalBackups\ExternalBackupReceiptAcceptanceService;
use App\Services\ExternalBackups\ExternalBackupRunStateService;
use Carbon\CarbonImmutable;
use Illuminate\Contracts\Console\Kernel;
use Illuminate\Support\Facades\DB;
use Symfony\Component\Process\Process;

if (getenv('GITHUB_ACTIONS') !== 'true' || getenv('RUNNER_ENVIRONMENT') !== 'github-hosted'
    || getenv('F02_SYNTHETIC_RECEIPT_LOCK') !== '1' || getenv('APP_ENV') !== 'testing'
    || getenv('DB_HOST') !== '127.0.0.1' || getenv('DB_DATABASE') !== 'v8core_test') {
    exit(2);
}
$root = dirname(__DIR__, 3);
require $root . '/vendor/autoload.php';
$app = require $root . '/bootstrap/app.php';
$app->loadEnvironmentFrom('.env.testing');
$app->make(Kernel::class)->bootstrap();

if (! $app->environment('testing') || config('database.default') !== 'mysql'
    || config('database.connections.mysql.host') !== '127.0.0.1'
    || DB::connection()->getDatabaseName() !== 'v8core_test'
    || config('mail.default') !== 'log'
    || config('external-backups.intake_root') !== ''
    || config('external-backups.runtime_enabled') !== false
    || config('external-backups.queue_enabled') !== false
    || config('external-backups.receipt_acceptance_enabled') !== false
    || config('external-backups.finalization_approved') !== false) {
    exit(2);
}
config([
    'external-backups.receipt_acceptance_enabled' => true,
    'external-backups.finalization_approved' => true,
    'external-backups.receipt_hmac_key' => 'base64:' . base64_encode(str_repeat('R', 32)),
]);

function receiptLockCheck(bool $ok, string $stage): void
{
    if (! $ok) {
        throw new RuntimeException('F02 receipt lock probe failed: ' . $stage);
    }
}

function receiptLockNow(): CarbonImmutable
{
    return CarbonImmutable::now('UTC')->startOfSecond();
}

function receiptLockConnection(): int
{
    return (int) DB::selectOne('SELECT CONNECTION_ID() AS connection_id')->connection_id;
}

function receiptLockMark(string $path, array $value): void
{
    receiptLockCheck(file_put_contents($path . '.tmp', json_encode($value, JSON_THROW_ON_ERROR), LOCK_EX) !== false
        && rename($path . '.tmp', $path), 'atomic barrier');
}

function receiptLockEvidence(int $runId, int $scheduled): array
{
    return [
        'state' => 'descriptor_checked_only',
        'sha256' => hash('sha256', 'synthetic receipt lock ' . $runId),
        'size' => 24,
        'device' => 12345,
        'inode' => $runId,
        'mtime' => $scheduled + 1,
        'ctime' => $scheduled + 1,
        'mtime_ns' => 123,
        'ctime_ns' => 456,
    ];
}

function receiptLockRead(string $path): array
{
    return json_decode((string) file_get_contents($path), true, 8, JSON_THROW_ON_ERROR);
}

$fail = static function (Throwable $e): never {
    fwrite(STDERR, ($e instanceof RuntimeException && str_starts_with($e->getMessage(), 'F02 receipt lock probe failed: ')
        ? $e->getMessage() : 'F02 receipt lock probe failed: ' . get_class($e)) . PHP_EOL);
    exit(1);
};
set_exception_handler($fail);

if ($argc === 3 && $argv[1] === 'child') {
    $folder = $argv[2];
    receiptLockCheck(is_dir($folder) && ! is_link($folder) && realpath($folder) === $folder
        && dirname($folder) === realpath(sys_get_temp_dir())
        && preg_match('/\Arconfig_f02_receipt_lock_[a-f0-9]{16}\z/D', basename($folder)) === 1
        && (fileperms($folder) & 0777) === 0700, 'child barrier');
    DB::statement('SET SESSION innodb_lock_wait_timeout = 20');
    receiptLockMark($folder . '/ready', ['connection' => receiptLockConnection()]);
    $end = microtime(true) + 10;
    while (! is_file($folder . '/request')) {
        receiptLockCheck(microtime(true) < $end, 'child request timeout');
        usleep(10000);
    }
    $request = receiptLockRead($folder . '/request');
    $id = $request['id'];
    $scheduled = $request['scheduled'];
    receiptLockCheck(is_int($id) && $id > 0 && is_int($scheduled), 'child request shape');
    $requested = receiptLockNow();
    receiptLockMark($folder . '/attempt', ['requested' => $requested->getTimestamp()]);
    $service = app(ExternalBackupReceiptAcceptanceService::class);
    try {
        $result = $service->accept($id, $requested, 'synthetic.cfg', receiptLockEvidence($id, $scheduled));
        receiptLockMark($folder . '/result', ['status' => $result->status]);
    } catch (DomainException $e) {
        receiptLockCheck($e->getMessage() === 'F02 receipt transaction is outside its deadline or clock moved backwards.', 'exact deadline refusal');
        receiptLockMark($folder . '/result', ['status' => 'refused']);
    }
    exit(0);
}
receiptLockCheck($argc === 1 && DB::transactionLevel() === 0, 'parent invocation');
$device = null;
$task = null;
$rule = null;
$children = [];
$folders = [];
$failed = false;
$integrity = static fn (): array => [
    Device::count(), Task::count(), ExternalBackupRule::count(), ExternalBackupCheckRun::count(),
    ExternalBackupFileReceipt::count(), DB::table('custom_backup_notification_deliveries')->count(),
];
try {
    $before = $integrity();
    $device = Device::factory()->create(['device_name' => 'F02-RECEIPT-LOCK-CI', 'device_ip' => '192.0.2.104']);
    $task = Task::factory()->create(['task_command' => 'rconfig:check-external-backup', 'is_paused' => 0]);
    $task->device()->attach($device->id);
    $rule = ExternalBackupRule::create([
        'task_id' => $task->id, 'device_id' => $device->id, 'pattern_mode' => 'glob',
        'filename_pattern' => 'synthetic.cfg', 'minimum_bytes' => 1,
        'quiet_seconds' => 2, 'deadline_seconds' => 120, 'enabled' => true,
    ]);
    $holder = receiptLockConnection();
    $states = app(ExternalBackupRunStateService::class);
    $service = app(ExternalBackupReceiptAcceptanceService::class);
    $wait = static function (callable $condition, Process $child, string $stage): void {
        $end = microtime(true) + 10;
        while (! $condition()) {
            receiptLockCheck($child->isRunning() && microtime(true) < $end, $stage);
            usleep(10000);
        }
    };
    foreach ([false, true] as $late) {
        $folder = sys_get_temp_dir() . '/rconfig_f02_receipt_lock_' . bin2hex(random_bytes(8));
        receiptLockCheck(mkdir($folder, 0700), 'private barrier');
        $folders[] = $folder;
        $child = new Process([PHP_BINARY, __FILE__, 'child', $folder], $root, null, null, 35);
        $children[] = $child;
        $child->start();
        $wait(static fn (): bool => is_file($folder . '/ready'), $child, 'child ready');
        $follower = receiptLockRead($folder . '/ready')['connection'];
        receiptLockCheck(is_int($follower) && $follower !== $holder, 'independent connections');

        // Give each scenario a distinct past scheduled instant and a short,
        // real future deadline. Create committed rows before taking the lock.
        $now = receiptLockNow();
        $scheduled = $now->subSeconds($late ? 40 : 30);
        $deadline = $now->addSeconds($late ? 5 : 20);
        $rule->update(['deadline_seconds' => $deadline->getTimestamp() - $scheduled->getTimestamp()]);
        $run = app(ExternalBackupOccurrenceClaimService::class)->claim($rule->id, $scheduled);
        $states->recordPending($run->id, $scheduled->addSeconds(3), 'unstable', 'synthetic.cfg');
        $states->recordPending($run->id, $scheduled->addSeconds(6), 'requires_safe_open', 'synthetic.cfg');
        $snapshot = $run->fresh()->getRawOriginal();
        $receiptCount = ExternalBackupFileReceipt::count();
        DB::beginTransaction();
        try {
            ExternalBackupCheckRun::whereKey($run->id)->lockForUpdate()->firstOrFail();
            receiptLockMark($folder . '/request', ['id' => (int) $run->id, 'scheduled' => $scheduled->getTimestamp()]);
            $wait(static fn (): bool => is_file($folder . '/attempt'), $child, 'child attempt');
            $requested = receiptLockRead($folder . '/attempt')['requested'];
            receiptLockCheck(is_int($requested) && $requested < $deadline->getTimestamp(), 'request before deadline');
            $wait(static fn (): bool => DB::selectOne(
                "SELECT 1 AS waiting FROM performance_schema.data_lock_waits w
                 JOIN performance_schema.data_locks l ON l.ENGINE = w.ENGINE AND l.ENGINE_LOCK_ID = w.REQUESTING_ENGINE_LOCK_ID
                 JOIN performance_schema.threads r ON r.THREAD_ID = w.REQUESTING_THREAD_ID
                 JOIN performance_schema.threads b ON b.THREAD_ID = w.BLOCKING_THREAD_ID
                 WHERE r.PROCESSLIST_ID = ? AND b.PROCESSLIST_ID = ?
                   AND l.OBJECT_SCHEMA = 'v8core_test' AND l.OBJECT_NAME = 'external_backup_check_runs'
                   AND l.LOCK_TYPE = 'RECORD' LIMIT 1",
                [$follower, $holder]
            ) !== null, $child, 'actual receipt row lock wait');
            receiptLockCheck(! is_file($folder . '/result') && receiptLockNow()->lessThan($deadline), 'blocked before deadline');
            if ($late) {
                while (receiptLockNow()->lessThan($deadline->addSecond())) {
                    receiptLockCheck($child->isRunning() && ! is_file($folder . '/result'), 'held across deadline');
                    usleep(20000);
                }
            }
            $released = receiptLockNow();
            receiptLockCheck($late ? $released->greaterThanOrEqualTo($deadline) : $released->lessThan($deadline), 'release side of deadline');
            DB::commit();
        } finally {
            if (DB::transactionLevel() > 0) {
                DB::rollBack();
            }
        }
        $child->wait();
        receiptLockCheck($child->isSuccessful() && is_file($folder . '/result'), 'child completed');
        $result = receiptLockRead($folder . '/result');
        $saved = $run->fresh();
        if ($late) {
            receiptLockCheck($result['status'] === 'refused' && $saved->getRawOriginal() === $snapshot
                && ExternalBackupFileReceipt::count() === $receiptCount, 'late refusal no writes');
            $expired = $states->expire($run->id, receiptLockNow(), 'deadline_elapsed', 'synthetic.cfg');
            receiptLockCheck($expired->status === 'failed' && $expired->reason === 'deadline_elapsed'
                && ! $expired->receipt()->exists(), 'late occurrence expires');
            echo "F02_RECEIPT_REAL_LOCK_DEADLINE_REFUSED_OK (SYNTHETIC_ONLY)\n";
        } else {
            $receipt = $saved->receipt()->firstOrFail();
            $accepted = CarbonImmutable::parse($receipt->getRawOriginal('accepted_at_utc'), 'UTC');
            receiptLockCheck($result['status'] === 'success' && $saved->status === 'success'
                && $saved->reason === 'verified_file_receipt' && $accepted->greaterThanOrEqualTo($released)
                && $accepted->lessThan($deadline)
                && $saved->getRawOriginal('last_observed_at_utc') === $receipt->getRawOriginal('accepted_at_utc')
                && ExternalBackupFileReceipt::count() === $receiptCount + 1, 'one timely receipt');
            $original = $saved->getRawOriginal();
            $receiptOriginal = $receipt->getRawOriginal();
            $repeat = $service->accept($run->id, receiptLockNow(), 'synthetic.cfg', receiptLockEvidence((int) $run->id, $scheduled->getTimestamp()));
            receiptLockCheck($repeat->getRawOriginal() === $original
                && $repeat->receipt()->firstOrFail()->getRawOriginal() === $receiptOriginal, 'immutable replay');
            echo "F02_RECEIPT_REAL_LOCK_BEFORE_DEADLINE_OK (SYNTHETIC_ONLY)\n";
        }
    }
    receiptLockCheck(ExternalBackupCheckRun::where('rule_id', $rule->id)->count() === 2
        && ExternalBackupFileReceipt::where('device_id', $device->id)->count() === 1
        && $integrity()[5] === $before[5], 'exact outcomes and no notification deliveries');
} catch (Throwable $e) {
    $failed = true;
    fwrite(STDERR, ($e instanceof RuntimeException && str_starts_with($e->getMessage(), 'F02 receipt lock probe failed: ')
        ? $e->getMessage() : 'F02 receipt lock probe failed: ' . get_class($e)) . PHP_EOL);
} finally {
    try {
        if (DB::transactionLevel() > 0) {
            DB::rollBack();
        }
        foreach ($children as $child) {
            if ($child->isRunning()) {
                $child->stop(1);
            }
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
        foreach ($folders as $folder) {
            foreach (['ready', 'request', 'attempt', 'result'] as $name) {
                foreach ([$name, $name . '.tmp'] as $file) {
                    if (is_file($folder . '/' . $file)) {
                        unlink($folder . '/' . $file);
                    }
                }
            }
            receiptLockCheck(rmdir($folder), 'barrier cleanup');
        }
        if (isset($before)) {
            receiptLockCheck($integrity() === $before, 'fixture cleanup integrity');
        }
    } catch (Throwable $e) {
        $failed = true;
        fwrite(STDERR, 'F02 receipt lock cleanup failed: ' . get_class($e) . PHP_EOL);
    }
}
if (! $failed) {
    echo "F02_RECEIPT_REAL_LOCK_INTEGRITY_OK (SYNTHETIC_ONLY)\n";
}
exit($failed ? 1 : 0);
