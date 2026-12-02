<?php

/**
 * Hosted-only real UTC missed tick and native receipt probe.
 * No application clock overrides, direct checkpoint edits or provider calls.
 */

use App\Models\Device;
use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupFileReceipt;
use App\Models\ExternalBackupRule;
use App\Models\Task;
use Carbon\CarbonImmutable;
use Illuminate\Contracts\Console\Kernel;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Queue;
use Symfony\Component\Process\Process;

function catchupCheck(bool $ok, string $stage): void
{
    if (! $ok) {
        throw new RuntimeException('F02 real catch-up probe failed: ' . $stage);
    }
}

function catchupFailure(Throwable $error): void
{
    fwrite(STDERR, ($error instanceof RuntimeException && str_starts_with($error->getMessage(), 'F02 real catch-up probe failed: ')
        ? $error->getMessage() : 'F02 real catch-up probe failed: ' . get_class($error)) . PHP_EOL);
}

if (getenv('GITHUB_ACTIONS') !== 'true' || getenv('RUNNER_ENVIRONMENT') !== 'github-hosted'
    || getenv('F02_SYNTHETIC_REAL_CATCHUP') !== '1' || getenv('APP_ENV') !== 'testing'
    || getenv('DB_HOST') !== '127.0.0.1' || getenv('DB_DATABASE') !== 'v8core_test'
    || getenv('REDIS_HOST') !== '127.0.0.1' || getenv('REDIS_DB') !== '13' || getenv('REDIS_CACHE_DB') !== '14') {
    exit(2);
}
$fail = static function (Throwable $error): never {
    catchupFailure($error);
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
catchupCheck($app->environment('testing') && config('database.default') === 'mysql'
    && config('database.connections.mysql.host') === '127.0.0.1'
    && DB::connection()->getDatabaseName() === 'v8core_test'
    && config('database.redis.default.host') === '127.0.0.1'
    && config('database.redis.cache.host') === '127.0.0.1'
    && (string) config('database.redis.default.database') === '13'
    && (string) config('database.redis.cache.database') === '14'
    && config('mail.default') === 'log' && config('app.timezone') === 'UTC'
    && ! config('rConfig.is_demo', false), 'disposable configuration');
catchupCheck($runnerTemp !== false && is_string($inbox) && is_dir($inbox) && ! is_link($inbox)
    && realpath($inbox) === $inbox && dirname($inbox) === $runnerTemp
    && preg_match('/\Arconfig-f02-catchup\.[A-Za-z0-9]+\z/D', basename($inbox)) === 1
    && fileowner($inbox) === posix_geteuid() && (fileperms($inbox) & 0777) === 0700
    && $helper === $runnerTemp . '/rconfig-f02-safe-digest'
    && is_file($helper) && is_executable($helper) && ! is_link($helper), 'private fixture and compiled verifier');
foreach (['runtime_enabled', 'queue_enabled', 'receipt_acceptance_enabled', 'finalization_approved', 'catchup_enabled'] as $flag) {
    catchupCheck(config('external-backups.' . $flag) === true, 'synthetic strict gates');
}
catchupCheck(config('external-backups.catchup_epoch') === 'hosted-real-catchup-v1', 'synthetic epoch');
foreach (['custom-backup-notifications.enabled', 'rconfig-native-backup-notifications.enabled', 'rconfig-telegram.enabled', 'rconfig-backup-email.enabled', 'rconfig-whatsapp.enabled'] as $flag) {
    catchupCheck(config($flag) === false, 'notification gate off');
}

$queue = Queue::connection('redis_external_backups');
if (($argv[1] ?? '') === 'tick') {
    catchupCheck(count($argv) === 5 && preg_match('/\A[1-9][0-9]*\z/D', $argv[3]) === 1
        && preg_match('/\A[1-9][0-9]*\z/D', $argv[4]) === 1 && $argv[3] !== $argv[4], 'child arguments');
    $expectedMinute = $argv[2];
    catchupCheck(CarbonImmutable::now('UTC')->startOfMinute()->format('Y-m-d H:i:s') === $expectedMinute, 'child actual UTC minute');
    $events = $kernel->resolveConsoleSchedule()->events();
    foreach ([$argv[3], $argv[4]] as $id) {
        $rule = ExternalBackupRule::with('device')->findOrFail((int) $id);
        catchupCheck($rule->enabled && str_starts_with($rule->device->device_name, 'F02-CATCHUP-CI-')
            && $rule->filename_pattern === 'synthetic.cfg'
            && is_dir($inbox . '/' . $rule->device_id), 'child owned fixture rule');
        $matches = array_values(array_filter($events, static fn ($event): bool => $event->description === 'f02-external-backup-' . $id));
        catchupCheck(count($matches) === 1 && $matches[0]->isDue($app) && $matches[0]->filtersPass($app), 'actual catch-up scheduler event');
        $matches[0]->run($app);
    }
    $matches = array_values(array_filter($events, static fn ($event): bool => $event->description === 'f02-reconcile-initial'));
    catchupCheck(count($matches) === 1 && $matches[0]->isDue($app), 'actual initial reconciler event');
    $matches[0]->run($app);
    catchupCheck(CarbonImmutable::now('UTC')->startOfMinute()->format('Y-m-d H:i:s') === $expectedMinute, 'child completed within tick');
    echo "F02_CATCHUP_CHILD_TICK_OK (SYNTHETIC_ONLY)\n";
    exit(0);
}

catchupCheck(count($argv) === 1 && scandir($inbox) === ['.', '..']
    && $queue->size('ExternalBackupChecks') === 0
    && ! ExternalBackupCheckRun::where('status', 'pending')->exists(), 'isolated empty queue and no unrelated pending strict run');
$counts = static fn (): array => [Device::count(), Task::count(), ExternalBackupRule::count(), ExternalBackupCheckRun::count(),
    ExternalBackupFileReceipt::count(), DB::table('custom_backup_notification_deliveries')->count(), DB::table('failed_jobs')->count()];
$before = $counts();
$devices = [];
$tasks = [];
$rules = [];
$folders = [];
$failed = false;
try {
    // Leave enough wall-clock budget for fixture creation and process bootstrap.
    $seed = CarbonImmutable::now('UTC')->addSeconds(25)->startOfMinute();
    $missed = $seed->addMinute();
    $restart = $seed->addMinutes(2);
    $cron = (int) $missed->format('i') . ' ' . (int) $missed->format('G') . ' * * *';
    foreach ([30, 240] as $seconds) {
        $device = Device::factory()->create(['device_name' => 'F02-CATCHUP-CI-' . $seconds]);
        $devices[] = $device;
        $task = Task::factory()->create([
            'task_command' => 'rconfig:check-external-backup', 'task_cron' => $cron,
            'task_devices' => true, 'task_categories' => false, 'task_tags' => false,
            'task_email_notify' => false, 'download_report_notify' => false, 'is_system' => false, 'is_paused' => 0,
        ]);
        $tasks[] = $task;
        $task->device()->attach($device->id);
        $rule = ExternalBackupRule::create([
            'task_id' => $task->id, 'device_id' => $device->id,
            'pattern_mode' => 'glob', 'filename_pattern' => 'synthetic.cfg',
            'minimum_bytes' => 1, 'quiet_seconds' => 2, 'deadline_seconds' => $seconds,
            'enabled' => true,
        ]);
        $rules[] = $rule;
        $rule->activated_at_utc = $seed->format('Y-m-d H:i:s');
        $rule->save();
        $folder = $inbox . '/' . $device->id;
        catchupCheck(mkdir($folder, 0700), 'private synthetic device directory');
        $folders[] = $folder;
    }

    $waitFor = static function (CarbonImmutable $target, int $limit): void {
        $end = hrtime(true) + $limit * 1_000_000_000;
        while (CarbonImmutable::now('UTC')->lessThan($target)) {
            catchupCheck(hrtime(true) < $end, 'bounded wall-clock wait');
            usleep(100000);
        }
    };
    $tick = static function (CarbonImmutable $minute) use ($root, $rules): void {
        $child = new Process([PHP_BINARY, __FILE__, 'tick', $minute->format('Y-m-d H:i:s'),
            (string) $rules[0]->id, (string) $rules[1]->id], $root, null, null, 20);
        $child->run();
        catchupCheck($child->isSuccessful() && in_array('F02_CATCHUP_CHILD_TICK_OK (SYNTHETIC_ONLY)', explode("\n", $child->getOutput()), true), 'independent scheduler subprocess');
    };

    $waitFor($seed, 60);
    $tick($seed);
    $seedSnapshots = array_map(static fn ($rule): array => $rule->fresh()->getRawOriginal(), $rules);
    foreach ($seedSnapshots as $snapshot) {
        catchupCheck($snapshot['scheduler_checked_minute_utc'] === $seed->format('Y-m-d H:i:s')
            && is_string($snapshot['scheduler_revision']) && strlen($snapshot['scheduler_revision']) === 64, 'real persisted seed checkpoint');
    }
    catchupCheck($counts() === [$before[0] + 2, $before[1] + 2, $before[2] + 2, $before[3], $before[4], $before[5], $before[6]]
        && $queue->size('ExternalBackupChecks') === 0, 'non-due seed no occurrence');
    echo "F02_STRICT_CATCHUP_REAL_SEED_OK (SYNTHETIC_ONLY)\n";

    // Deliberately do not run any scheduler process during this entire due minute.
    $waitFor($missed->addSeconds(2), 65);
    catchupCheck(CarbonImmutable::now('UTC')->startOfMinute()->equalTo($missed), 'actual skipped due minute');
    $file = $folders[1] . '/synthetic.cfg';
    $bytes = "synthetic closed backup during scheduler outage\n";
    catchupCheck(file_put_contents($folders[1] . '/upload.tmp', $bytes) === strlen($bytes)
        && rename($folders[1] . '/upload.tmp', $file) && chmod($file, 0600), 'closed file during gap');
    $waitFor($restart, 65);
    foreach ($rules as $index => $rule) {
        catchupCheck($rule->fresh()->getRawOriginal() === $seedSnapshots[$index] && ! $rule->runs()->exists(), 'durable untouched checkpoint across skipped tick');
    }
    catchupCheck($queue->size('ExternalBackupChecks') === 0, 'no dispatch during outage');
    echo "F02_STRICT_CATCHUP_REAL_GAP_OK (SYNTHETIC_ONLY)\n";

    $tick($restart);
    $expired = $rules[0]->runs()->sole();
    $open = $rules[1]->runs()->sole();
    foreach ([$expired, $open] as $index => $run) {
        $seconds = $index === 0 ? 30 : 240;
        $cursor = $rules[$index]->fresh();
        catchupCheck($run->getRawOriginal('scheduled_at_utc') === $missed->format('Y-m-d H:i:s')
            && $run->getRawOriginal('deadline_at_utc') === $missed->addSeconds($seconds)->format('Y-m-d H:i:s')
            && $run->getRawOriginal('first_observed_at_utc') === null
            && $run->getRawOriginal('last_observed_at_utc') === null
            && ! $run->receipt()->exists()
            && $cursor->getRawOriginal('scheduler_checked_minute_utc') === $restart->format('Y-m-d H:i:s')
            && $cursor->getRawOriginal('scheduler_revision') === $seedSnapshots[$index]['scheduler_revision'], 'original slots and exact cursor');
    }
    catchupCheck($expired->status === 'failed' && $expired->reason === 'scheduler_missed_deadline'
        && $expired->matched_filename === null && $expired->stability_baseline === null
        && $open->status === 'pending' && $open->getRawOriginal('initial_dispatch_not_before_utc') !== null
        && $queue->size('ExternalBackupChecks') === 1, 'expired unobserved, one live dispatch');
    echo "F02_STRICT_CATCHUP_REAL_RECOVERY_OK (SYNTHETIC_ONLY)\n";
    $expiredSnapshot = $expired->getRawOriginal();
    $openSnapshot = $open->getRawOriginal();
    $cursorSnapshots = array_map(static fn ($rule): array => $rule->fresh()->getRawOriginal(), $rules);
    $tick($restart);
    catchupCheck($expired->fresh()->getRawOriginal() === $expiredSnapshot
        && $open->fresh()->getRawOriginal() === $openSnapshot && $queue->size('ExternalBackupChecks') === 1
        && $rules[0]->runs()->count() === 1 && $rules[1]->runs()->count() === 1
        && array_map(static fn ($rule): array => $rule->fresh()->getRawOriginal(), $rules) === $cursorSnapshots, 'same-minute independent replay');
    echo "F02_STRICT_CATCHUP_REAL_REPLAY_OK (SYNTHETIC_ONLY)\n";

    // Real Redis consumers; existing Horizon probes remain separately mandatory.
    $worker = static function () use ($root): void {
        $process = new Process([PHP_BINARY, 'artisan', 'queue:work', 'redis_external_backups', '--queue=ExternalBackupChecks',
            '--once', '--tries=1', '--timeout=90'], $root, null, null, 25);
        $process->run();
        catchupCheck($process->isSuccessful(), 'real Redis worker exit');
    };
    $worker();
    $observed = $open->fresh();
    catchupCheck($observed->status === 'pending' && is_array($observed->stability_baseline)
        && $observed->getRawOriginal('first_observed_at_utc') !== null
        && $queue->size('ExternalBackupChecks') === 1, 'actual initial observation and delayed follow-up');
    $waitFor(CarbonImmutable::parse($observed->getRawOriginal('last_observed_at_utc'), 'UTC')->addSeconds(3), 8);
    $worker();
    $saved = $open->fresh();
    $receipt = $saved->receipt()->sole();
    catchupCheck($saved->status === 'success' && $saved->reason === 'verified_file_receipt'
        && $saved->matched_filename === 'synthetic.cfg'
        && $saved->getRawOriginal('scheduled_at_utc') === $openSnapshot['scheduled_at_utc']
        && $saved->getRawOriginal('deadline_at_utc') === $openSnapshot['deadline_at_utc']
        && $saved->getRawOriginal('first_observed_at_utc') >= $restart->format('Y-m-d H:i:s')
        && $receipt->getRawOriginal('accepted_at_utc') < $openSnapshot['deadline_at_utc']
        && (int) $receipt->device_id === (int) $devices[1]->id
        && $saved->stability_baseline === null && $saved->getRawOriginal('followup_dispatch_not_before_utc') === null
        && $expired->fresh()->getRawOriginal() === $expiredSnapshot && ! $expired->receipt()->exists()
        && $queue->size('ExternalBackupChecks') === 0
        && $counts() === [$before[0] + 2, $before[1] + 2, $before[2] + 2, $before[3] + 2, $before[4] + 1, $before[5], $before[6]], 'one native receipt, expired slot untouched');
    echo "F02_STRICT_CATCHUP_REAL_NATIVE_RECEIPT_OK (SYNTHETIC_ONLY)\n";
} catch (Throwable $error) {
    $failed = true;
    catchupFailure($error);
} finally {
    if ($failed) {
        // Only this preflight-empty isolated hosted queue, after subprocesses exit.
        $queue->clear('ExternalBackupChecks');
    }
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
                unlink($folder . '/' . $name);
            }
        }
        rmdir($folder);
    }
}
catchupCheck($counts() === $before && scandir($inbox) === ['.', '..']
    && $queue->size('ExternalBackupChecks') === 0, 'exact cleanup');
if (! $failed) {
    echo "F02_STRICT_CATCHUP_REAL_CLEANUP_OK (SYNTHETIC_ONLY)\n";
}
exit($failed ? 1 : 0);
