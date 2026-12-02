<?php

/**
 * Hosted-only independent SQL sessions and SIGKILL of owned child processes.
 * Actual strict recovery service; test-local SQL barriers, no runtime hooks.
 * Real wall clock, no checkpoint edits. Queue fake, no transport in this probe.
 */

use App\Models\Device;
use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupFileReceipt;
use App\Models\ExternalBackupRule;
use App\Models\Task;
use App\Services\ExternalBackups\ExternalBackupScheduleRecovery;
use Carbon\CarbonImmutable;
use Illuminate\Contracts\Console\Kernel;
use Illuminate\Database\Events\QueryExecuted;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Queue;
use Symfony\Component\Process\Process;

function checkpointCheck(bool $ok, string $stage): void
{
    if (! $ok) {
        throw new RuntimeException('F02 scheduler checkpoint crash probe failed: ' . $stage);
    }
}

function checkpointFailure(Throwable $error): void
{
    fwrite(STDERR, ($error instanceof RuntimeException && str_starts_with($error->getMessage(), 'F02 scheduler checkpoint crash probe failed: ')
        ? $error->getMessage() : 'F02 scheduler checkpoint crash probe failed: ' . get_class($error)) . PHP_EOL);
}

function checkpointFolder(string $folder): bool
{
    return is_dir($folder) && ! is_link($folder) && realpath($folder) === $folder
        && dirname($folder) === realpath(sys_get_temp_dir())
        && preg_match('/\Arconfig_f02_checkpoint_crash_[a-f0-9]{16}\z/D', basename($folder)) === 1
        && fileowner($folder) === posix_geteuid() && (fileperms($folder) & 0777) === 0700;
}

function checkpointMark(string $folder, string $name, int $connection): void
{
    checkpointCheck(! file_exists($folder . '/' . $name)
        && file_put_contents($folder . '/' . $name . '.tmp', (string) $connection, LOCK_EX) !== false
        && rename($folder . '/' . $name . '.tmp', $folder . '/' . $name), 'atomic process marker');
}

function checkpointBarrier(string $folder, string $phase, int $connection): never
{
    checkpointMark($folder, $phase . '.ready', $connection);
    usleep(15000000);
    throw new RuntimeException('F02 scheduler checkpoint crash probe failed: parent did not terminate child');
}

if (getenv('GITHUB_ACTIONS') !== 'true' || getenv('RUNNER_ENVIRONMENT') !== 'github-hosted'
    || getenv('F02_SYNTHETIC_CHECKPOINT_CRASH') !== '1' || getenv('APP_ENV') !== 'testing'
    || getenv('DB_HOST') !== '127.0.0.1' || getenv('DB_DATABASE') !== 'v8core_test') {
    exit(2);
}
$fail = static function (Throwable $error): never {
    checkpointFailure($error);
    exit(1);
};
set_exception_handler($fail);
$root = dirname(__DIR__, 3);
require $root . '/vendor/autoload.php';
$app = require $root . '/bootstrap/app.php';
$app->loadEnvironmentFrom('.env.testing');
$app->make(Kernel::class)->bootstrap();
set_exception_handler($fail);

checkpointCheck($app->environment('testing') && config('database.default') === 'mysql'
    && config('database.connections.mysql.host') === '127.0.0.1'
    && DB::connection()->getDatabaseName() === 'v8core_test' && DB::transactionLevel() === 0
    && config('mail.default') === 'log' && config('external-backups.intake_root') === ''
    && ! config('rConfig.is_demo', false), 'disposable configuration');
foreach (['runtime_enabled', 'queue_enabled', 'receipt_acceptance_enabled', 'finalization_approved', 'catchup_enabled'] as $flag) {
    checkpointCheck(config('external-backups.' . $flag) === false, 'initial strict gates off');
}
foreach (['custom-backup-notifications.enabled', 'rconfig-native-backup-notifications.enabled', 'rconfig-telegram.enabled', 'rconfig-backup-email.enabled', 'rconfig-whatsapp.enabled'] as $flag) {
    checkpointCheck(config($flag) === false, 'notification gate off');
}

config([
    'app.timezone' => 'UTC',
    'external-backups.runtime_enabled' => true,
    'external-backups.queue_enabled' => true,
    'external-backups.catchup_enabled' => true,
    'external-backups.catchup_epoch' => 'hosted-checkpoint-crash-v1',
]);
Queue::fake();
DB::statement('SET SESSION innodb_lock_wait_timeout = 10');
$connection = (int) DB::selectOne('SELECT CONNECTION_ID() AS id')->id;
$service = app(ExternalBackupScheduleRecovery::class);

if (($argv[1] ?? '') === 'child') {
    checkpointCheck(count($argv) === 7, 'child argument count');
    [, , $folder, $phase, $id, $seed, $tick] = $argv;
    checkpointCheck(checkpointFolder($folder) && in_array($phase, ['insert', 'update', 'survivor', 'replay'], true)
        && preg_match('/\A[1-9][0-9]*\z/D', $id) === 1
        && CarbonImmutable::now('UTC')->startOfMinute()->format('Y-m-d H:i:s') === $tick, 'child invocation and real minute');
    $rule = ExternalBackupRule::with('device')->findOrFail((int) $id);
    checkpointCheck($rule->enabled && $rule->device?->device_name === 'F02-CHECKPOINT-CRASH-CI'
        && $rule->filename_pattern === 'synthetic.cfg'
        && $rule->getRawOriginal('scheduler_checked_minute_utc') === ($phase === 'replay' ? $tick : $seed), 'child fixture scope');

    if (in_array($phase, ['insert', 'update'], true)) {
        DB::listen(static function (QueryExecuted $event) use ($folder, $phase, $rule, $seed, $tick, $connection): void {
            $sql = strtolower($event->sql);
            $matches = $phase === 'insert'
                ? str_contains($sql, 'insert into') && str_contains($sql, 'external_backup_check_runs')
                : str_contains($sql, 'update ') && str_contains($sql, 'external_backup_rules')
                    && str_contains($sql, 'scheduler_checked_minute_utc');
            if ($matches && $event->connection->transactionLevel() > 0) {
                $cursor = $rule->fresh()->getRawOriginal('scheduler_checked_minute_utc');
                checkpointCheck($event->connection->transactionLevel() === ($phase === 'insert' ? 2 : 1)
                    && $rule->runs()->count() === ($phase === 'insert' ? 2 : 3)
                    && $cursor === ($phase === 'insert' ? $seed : $tick), 'exact uncommitted claim and cursor state');
                checkpointBarrier($folder, $phase, $connection);
            }
        });
    }

    checkpointMark($folder, $phase . '.attempt', $connection);
    $service->reserve((int) $id);
    checkpointCheck(in_array($phase, ['survivor', 'replay'], true) && DB::transactionLevel() === 0
        && $rule->fresh()->getRawOriginal('scheduler_checked_minute_utc') === $tick
        && $rule->runs()->count() === 3, 'actual committed checkpoint');
    Queue::assertNothingPushed();
    if ($phase === 'survivor') {
        checkpointBarrier($folder, $phase, $connection);
    }
    echo "F02_CHECKPOINT_REPLAY_CHILD_OK (SYNTHETIC_ONLY)\n";
    exit(0);
}

checkpointCheck(count($argv) === 1, 'parent invocation');
$folder = realpath(sys_get_temp_dir()) . '/rconfig_f02_checkpoint_crash_' . bin2hex(random_bytes(8));
$device = null;
$task = null;
$rule = null;
$children = [];
$failed = false;
$integrity = static fn (): array => [Device::count(), Task::count(), ExternalBackupRule::count(), ExternalBackupCheckRun::count(),
    ExternalBackupFileReceipt::count(), DB::table('custom_backup_notification_deliveries')->count()];
$before = $integrity();
try {
    checkpointCheck(mkdir($folder, 0700) && checkpointFolder($folder), 'private fixture barrier directory');
    $seed = CarbonImmutable::now('UTC')->addSeconds(25)->startOfMinute();
    $tick = $seed->addMinutes(2);
    $device = Device::factory()->create(['device_name' => 'F02-CHECKPOINT-CRASH-CI', 'device_ip' => '192.0.2.110']);
    $task = Task::factory()->create([
        'task_command' => 'rconfig:check-external-backup', 'task_cron' => '* * * * *',
        'is_paused' => 0, 'is_system' => false,
    ]);
    $task->device()->attach($device->id);
    $rule = ExternalBackupRule::create([
        'task_id' => $task->id, 'device_id' => $device->id, 'pattern_mode' => 'glob',
        'filename_pattern' => 'synthetic.cfg', 'deadline_seconds' => 600, 'enabled' => true,
    ]);
    $rule->activated_at_utc = $seed->format('Y-m-d H:i:s');
    $rule->save();

    $waitUntil = static function (CarbonImmutable $target, int $seconds): void {
        $limit = hrtime(true) + $seconds * 1_000_000_000;
        while (CarbonImmutable::now('UTC')->lessThan($target)) {
            checkpointCheck(hrtime(true) < $limit, 'bounded real minute wait');
            usleep(100000);
        }
    };
    $wait = static function (callable $condition, Process $child, string $stage): void {
        $limit = hrtime(true) + 8_000_000_000;
        while (! $condition()) {
            checkpointCheck($child->isRunning() && hrtime(true) < $limit, $stage);
            usleep(10000);
        }
    };
    $marker = static function (string $name, Process $child) use ($folder, $wait, $connection): int {
        $wait(static fn (): bool => is_file($folder . '/' . $name), $child, 'owned child marker ' . $name);
        $id = filter_var(file_get_contents($folder . '/' . $name), FILTER_VALIDATE_INT, ['options' => ['min_range' => 1]]);
        checkpointCheck($id !== false && $id !== $connection && $child->isRunning(), 'independent live child connection');

        return $id;
    };
    $spawn = static function (string $phase) use ($root, $folder, $rule, $seed, $tick, &$children): Process {
        $child = new Process([PHP_BINARY, __FILE__, 'child', $folder, $phase, (string) $rule->id,
            $seed->format('Y-m-d H:i:s'), $tick->format('Y-m-d H:i:s')], $root, null, null, 30);
        $children[] = $child;
        $child->start();

        return $child;
    };
    $kill = static function (Process $child): void {
        checkpointCheck($child->isRunning(), 'own child alive before SIGKILL');
        $child->signal(9);
        $child->wait();
        checkpointCheck(! $child->isSuccessful() && ! $child->isRunning(), 'owned child terminated');
    };

    $waitUntil($seed, 60);
    checkpointCheck(CarbonImmutable::now('UTC')->startOfMinute()->equalTo($seed), 'real seed minute');
    $service->reserve((int) $rule->id);
    $seedRow = $rule->runs()->sole()->getRawOriginal();
    $seedCursor = $rule->fresh()->getRawOriginal();
    checkpointCheck($seedCursor['scheduler_checked_minute_utc'] === $seed->format('Y-m-d H:i:s')
        && is_string($seedCursor['scheduler_revision']) && strlen($seedCursor['scheduler_revision']) === 64, 'real seed committed');
    $waitUntil($tick, 125);
    $original = static function () use ($rule, $seedRow, $seedCursor): bool {
        return $rule->fresh()->getRawOriginal() === $seedCursor && $rule->runs()->count() === 1
            && $rule->runs()->sole()->getRawOriginal() === $seedRow;
    };
    checkpointCheck($original(), 'gap preserves seed');
    $insert = $spawn('insert');
    $marker('insert.ready', $insert);
    checkpointCheck($original(), 'uncommitted insert invisible');
    $kill($insert);
    checkpointCheck($original(), 'first insert SIGKILL rollback');
    echo "F02_STRICT_CHECKPOINT_INSERT_SIGKILL_OK (SYNTHETIC_ONLY)\n";

    $update = $spawn('update');
    $holder = $marker('update.ready', $update);
    checkpointCheck($original(), 'uncommitted cursor and both claims invisible');
    $survivor = $spawn('survivor');
    $waiter = $marker('survivor.attempt', $survivor);
    checkpointCheck($holder !== $waiter, 'distinct scheduler SQL sessions');
    $wait(static fn (): bool => DB::selectOne(
        "SELECT 1 AS waiting FROM performance_schema.data_lock_waits w
         JOIN performance_schema.data_locks l ON l.ENGINE = w.ENGINE AND l.ENGINE_LOCK_ID = w.REQUESTING_ENGINE_LOCK_ID
         JOIN performance_schema.threads r ON r.THREAD_ID = w.REQUESTING_THREAD_ID
         JOIN performance_schema.threads b ON b.THREAD_ID = w.BLOCKING_THREAD_ID
         WHERE r.PROCESSLIST_ID = ? AND b.PROCESSLIST_ID = ?
           AND l.OBJECT_SCHEMA = 'v8core_test' AND l.OBJECT_NAME = 'external_backup_rules'
           AND l.LOCK_TYPE = 'RECORD' LIMIT 1",
        [$waiter, $holder]
    ) !== null, $survivor, 'actual strict rule row lock wait');
    checkpointCheck($update->isRunning() && $original() && ! is_file($folder . '/survivor.ready'), 'actual blocked competing scheduler');
    echo "F02_STRICT_CHECKPOINT_REAL_CONTENTION_OK (SYNTHETIC_ONLY)\n";
    $kill($update);
    checkpointCheck($marker('survivor.ready', $survivor) === $waiter, 'blocked survivor committed after SIGKILL');

    $cursor = $rule->fresh()->getRawOriginal();
    $runs = $rule->runs()->orderBy('scheduled_at_utc')->get();
    checkpointCheck($runs->count() === 3 && $runs[0]->getRawOriginal() === $seedRow
        && $cursor['scheduler_checked_minute_utc'] === $tick->format('Y-m-d H:i:s')
        && $cursor['scheduler_revision'] === $seedCursor['scheduler_revision']
        && $cursor['updated_at'] === $seedCursor['updated_at'], 'exact survivor cursor and preserved original row');
    foreach ($runs as $index => $run) {
        $scheduled = $seed->addMinutes($index);
        checkpointCheck($run->status === 'pending' && $run->getRawOriginal('scheduled_at_utc') === $scheduled->format('Y-m-d H:i:s')
            && $run->getRawOriginal('deadline_at_utc') === $scheduled->addSeconds(600)->format('Y-m-d H:i:s')
            && $run->getRawOriginal('first_observed_at_utc') === null && $run->getRawOriginal('last_observed_at_utc') === null
            && $run->getRawOriginal('initial_dispatch_not_before_utc') === null && ! $run->receipt()->exists(), 'exact original pending slot');
    }
    checkpointCheck($integrity() === [$before[0] + 1, $before[1] + 1, $before[2] + 1, $before[3] + 3, $before[4], $before[5]], 'no other ledger effects');
    echo "F02_STRICT_CHECKPOINT_UPDATE_SIGKILL_SURVIVOR_OK (SYNTHETIC_ONLY)\n";

    $snapshot = $runs->map(static fn (ExternalBackupCheckRun $run): array => $run->getRawOriginal())->all();
    $kill($survivor);
    $replay = $spawn('replay');
    $replay->wait();
    checkpointCheck($replay->isSuccessful() && in_array('F02_CHECKPOINT_REPLAY_CHILD_OK (SYNTHETIC_ONLY)', explode("\n", $replay->getOutput()), true)
        && $rule->fresh()->getRawOriginal() === $cursor
        && $rule->runs()->orderBy('scheduled_at_utc')->get()->map(static fn (ExternalBackupCheckRun $run): array => $run->getRawOriginal())->all() === $snapshot, 'postcommit SIGKILL immutable replay');
    Queue::assertNothingPushed();
    echo "F02_STRICT_CHECKPOINT_POSTCOMMIT_SIGKILL_REPLAY_OK (SYNTHETIC_ONLY)\n";
} catch (Throwable $error) {
    $failed = true;
    checkpointFailure($error);
} finally {
    try {
        foreach ($children as $child) {
            if ($child->isRunning()) {
                $child->stop(1, 9);
            }
        }
        if ($rule !== null) {
            ExternalBackupFileReceipt::whereIn('check_run_id', $rule->runs()->pluck('id'))->delete();
            $rule->runs()->delete();
            $rule->delete();
        }
        if ($task !== null) {
            $task->device()->detach();
            $task->delete();
        }
        if ($device !== null) {
            $device->delete();
        }
        if (checkpointFolder($folder)) {
            foreach (['insert', 'update', 'survivor', 'replay'] as $phase) {
                foreach (['.attempt', '.attempt.tmp', '.ready', '.ready.tmp'] as $suffix) {
                    if (is_file($folder . '/' . $phase . $suffix)) {
                        checkpointCheck(unlink($folder . '/' . $phase . $suffix), 'marker cleanup');
                    }
                }
            }
            checkpointCheck(rmdir($folder), 'private directory cleanup');
        }
        checkpointCheck($integrity() === $before, 'exact fixture cleanup');
    } catch (Throwable $error) {
        $failed = true;
        checkpointFailure($error);
    }
}
if (! $failed) {
    echo "F02_STRICT_CHECKPOINT_SIGKILL_CLEANUP_OK (SYNTHETIC_ONLY)\n";
}
exit($failed ? 1 : 0);
