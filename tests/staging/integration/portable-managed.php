<?php

// Disposable hosted CI fixture only, executed as application UID in the
// portable stack. No real device credentials, provider sends or direct
// insertion of receipts/admissions/check runs.
use App\Models\Device;
use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupRule;
use App\Models\Task;
use App\Services\ExternalBackups\ExternalBackupRuleActivation;
use Carbon\CarbonImmutable;
use Illuminate\Contracts\Console\Kernel;
use Illuminate\Support\Env;
use Illuminate\Support\Facades\DB;

function demand(bool $condition): void
{
    if (! $condition) {
        throw new RuntimeException('Managed portable fixture assertion failed');
    }
}

try {
    require 'vendor/autoload.php';
    Env::disablePutenv();
    $app = require 'bootstrap/app.php';
    $app->make(Kernel::class)->bootstrap();
    demand(posix_geteuid() === 1000 && posix_getegid() === 33
        && getenv('RCONFIG_PORTABLE_CONFIG') === 'portable-v1'
        && config('database.connections.mysql.database') === 'rconfig');
    $mode = $argv[1] ?? '';
    if ($mode === 'prepare') {
        demand(ExternalBackupRule::count() === 0 && ExternalBackupCheckRun::count() === 0
            && Device::count() === 0 && config('external-backups.runtime_enabled') === false);
        $device = Device::create([
            'device_name' => 'portable-managed-ci',
            'device_ip' => '192.0.2.1',
            'status' => Device::STATUS_DISABLED,
        ]);
        $task = Task::create([
            'task_name' => 'Managed portable CI',
            'task_desc' => 'Synthetic',
            'task_command' => 'rconfig:check-external-backup',
            'task_cron' => '0 0 1 1 *',
            'task_devices' => 1,
            'task_categories' => 0,
            'task_tags' => 0,
            'task_email_notify' => 0,
            'download_report_notify' => 0,
            'verbose_download_report_notify' => 0,
            'is_system' => 0,
            'is_paused' => 1,
        ]);
        $task->device()->attach($device->id);
        $rule = ExternalBackupRule::create([
            'task_id' => $task->id,
            'device_id' => $device->id,
            'pattern_mode' => 'glob',
            'filename_pattern' => 'backup-*.cfg',
            'minimum_bytes' => 1,
            'quiet_seconds' => 5,
            'deadline_seconds' => 240,
            'enabled' => false,
        ]);
        printf("%d %d\n", $device->id, $rule->id);
        exit(0);
    }
    $rule = ExternalBackupRule::sole();
    demand(config('external-backups.runtime_enabled') === true
        && config('external-backups.trusted_delivery_required') === true
        && config('external-backups.receipt_acceptance_enabled') === true
        && config('custom-backup-notifications.enabled') === false);
    $activation = app(ExternalBackupRuleActivation::class);
    if ($mode === 'activate') {
        demand(! $rule->enabled && ExternalBackupCheckRun::count() === 0);
        // Schedule exactly one near-future real scheduler occurrence; no
        // fabricated claim, clock manipulation or direct run insertion.
        $due = CarbonImmutable::now(config('app.timezone'))->startOfMinute()->addMinutes(2);
        $task = $rule->task;
        $task->task_cron = sprintf('%d %d %d %d *', $due->minute, $due->hour, $due->day, $due->month);
        $task->save();
        demand($activation->change($rule->id, true)->enabled);
        echo "PORTABLE_MANAGED_RULE_ACTIVATED=PASS\n";
        exit(0);
    }
    $run = ExternalBackupCheckRun::where('rule_id', $rule->id)->first();
    if ($mode === 'pending') {
        demand($run !== null && $run->status === 'pending'
            && DB::table('external_backup_delivery_admissions')->count() === 0
            && DB::table('external_backup_file_receipts')->count() === 0);
        echo "PORTABLE_MANAGED_INCOMPLETE_REFUSED=PASS\n";
        exit(0);
    }
    if ($run === null || $run->status === 'pending') {
        exit(10);
    }
    demand($run->status === 'success'
        && ExternalBackupCheckRun::count() === 1
        && DB::table('external_backup_delivery_admissions')->where('check_run_id', $run->id)->count() === 1
        && DB::table('external_backup_delivery_admissions')->count() === 1
        && DB::table('external_backup_file_receipts')->where('check_run_id', $run->id)->count() === 1
        && DB::table('external_backup_file_receipts')->count() === 1
        && DB::table('failed_jobs')->count() === 0);
    $path = '/run/rconfig-f02/published/' . $rule->device_id . '/backup-' . $run->id . '.cfg';
    demand(file_get_contents($path) === "hostname portable-ci\n! managed synthetic backup\n");
    demand(! is_writable($path) && ! is_writable(dirname($path)));
    if ($mode === 'finish') {
        demand(! $activation->change($rule->id, false)->enabled);
    } else {
        demand($mode === 'verify' && ! $rule->enabled);
    }
    $stat = stat($path);
    printf("RUN=%d DEV=%d INODE=%d SIZE=%d\n", $run->id, $stat['dev'], $stat['ino'], $stat['size']);
} catch (Throwable) {
    fwrite(STDERR, "PORTABLE_MANAGED_APP_FIXTURE=REFUSED\n");
    exit(1);
}
