<?php

use App\Http\Controllers\Api\LocalBackupPresenceManualController;
use App\Models\Device;
use App\Models\LocalBackupPresenceManualSession;
use App\Models\LocalBackupPresenceRule;
use App\Models\LocalBackupPresenceRun;
use App\Services\ExternalBackups\LocalBackupPresenceManualSessions;
use App\Services\ExternalBackups\LocalBackupPresenceRuleActivation;
use App\Services\ExternalBackups\LocalBackupPresenceRuleLifecycle;
use Carbon\CarbonImmutable;
use Illuminate\Contracts\Console\Kernel;
use Illuminate\Support\Env;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Queue;

require 'vendor/autoload.php';
Env::disablePutenv();
$app = require 'bootstrap/app.php';
$app->make(Kernel::class)->bootstrap();

function demand(bool $ok, string $label): void
{
    if (! $ok) {
        fwrite(STDERR, 'PRODUCTION_PRESENCE_FAILED: ' . $label . PHP_EOL);
        exit(1);
    }
}

$mode = $argv[1] ?? '';
demand(config('local-backup-presence.roots') === ['local_backups' => '/run/rconfig-local-presence'], 'approved root map');
demand(LocalBackupPresenceManualController::available()
    && app(LocalBackupPresenceRuleActivation::class)->available()
    && config('local-backup-presence.activation_api_enabled') === true
    && config('local-backup-presence.catchup_enabled') === false, 'manual and scheduled gates');
demand(config('external-backups.runtime_enabled') === true
    && config('custom-backup-notifications.enabled') === false
    && config('custom-backup-notifications.local_presence_enabled') === false, 'independent gates');

if ($mode === 'ledger') {
    $state = [];
    foreach (['external_backup_rules', 'external_backup_check_runs', 'external_backup_delivery_admissions',
        'external_backup_file_receipts', 'custom_backup_notification_deliveries', 'configs'] as $table) {
        $state[$table] = DB::select('CHECKSUM TABLE ' . $table);
    }
    echo hash('sha256', json_encode($state, JSON_THROW_ON_ERROR));

    exit(0);
}

if ($mode === 'seed') {
    demand(! file_exists('/run/rconfig-local-presence'), 'app has no source mount');
    demand(LocalBackupPresenceRule::count() === 0 && LocalBackupPresenceRun::count() === 0
        && LocalBackupPresenceManualSession::count() === 0, 'fresh presence fixture');
    $device = Device::where('device_name', 'native-ci-device')->sole();
    $criteria = [
        'directory_alias' => 'local_backups', 'relative_directory' => 'positive',
        'pattern_mode' => 'glob', 'filename_pattern' => 'backup_*.cfg',
        'minimum_bytes' => 1, 'maximum_age_seconds' => 3600, 'quiet_seconds' => null,
        'deadline_seconds' => 180, 'max_entries' => 100, 'max_matches' => 10, 'max_scan_millis' => 2000,
    ];
    $lifecycle = app(LocalBackupPresenceRuleLifecycle::class);
    $activation = app(LocalBackupPresenceRuleActivation::class);
    $due = CarbonImmutable::now(config('app.timezone'))->startOfMinute()->addMinutes(2);
    $cron = $due->minute . ' ' . $due->hour . ' * * *';
    $manual = $lifecycle->create($device->id, 'Production CI manual presence', $cron, [
        ...$criteria, 'deadline_seconds' => 600,
    ]);
    $present = $lifecycle->create($device->id, 'Production CI scheduled present', $cron, $criteria);
    $absent = $lifecycle->create($device->id, 'Production CI scheduled absent', $cron, [
        ...$criteria, 'relative_directory' => 'negative',
    ]);
    demand(! $manual->enabled && ! $present->enabled && ! $absent->enabled
        && LocalBackupPresenceRun::count() === 0, 'drafts do not dispatch');
    app(LocalBackupPresenceManualSessions::class)->start($manual->id);
    $activation->change($present->id, true);
    $activation->change($absent->id, true);
    echo "PRODUCTION_PRESENCE_ADMISSION=PASS\n";

    exit(0);
}

if ($mode === 'verify') {
    demand(LocalBackupPresenceRule::count() === 3 && LocalBackupPresenceRun::count() <= 2, 'bounded occurrence set');
    demand(DB::table('failed_jobs')->count() === 0, 'no failed jobs');
    $manual = LocalBackupPresenceManualSession::query()->sole();
    demand(in_array($manual->status, ['queued', 'pending', 'present'], true), 'expected manual progression');
    if ($manual->status !== 'present' || LocalBackupPresenceRun::count() !== 2
        || LocalBackupPresenceRun::where('status', 'pending')->exists()) {
        exit(10);
    }
    demand($manual->result['filename'] === 'backup_ci.cfg'
        && (int) $manual->rule_id > 0, 'manual matching name');
    $present = LocalBackupPresenceRule::where('relative_directory', 'positive')->where('enabled', true)->sole();
    $absent = LocalBackupPresenceRule::where('relative_directory', 'negative')->sole();
    $good = $present->runs()->sole();
    $missing = $absent->runs()->sole();
    demand($good->status === 'present' && $good->matched_filename === 'backup_ci.cfg'
        && $missing->status === 'absent' && $missing->matched_filename === null
        && LocalBackupPresenceRule::findOrFail($manual->rule_id)->runs()->count() === 0, 'metadata only and separate manual history');
    $activation = app(LocalBackupPresenceRuleActivation::class);
    $activation->change($present->id, false);
    $activation->change($absent->id, false);
    demand(LocalBackupPresenceRule::where('enabled', true)->count() === 0, 'suspended scheduled rules');
    echo "PRODUCTION_PRESENCE_MANUAL_AND_SCHEDULED=PASS\n";

    exit(0);
}

if ($mode === 'drain') {
    foreach (config('horizon.environments.production', []) as $supervisor) {
        foreach ($supervisor['queue'] as $queue) {
            if (Queue::connection($supervisor['connection'])->size($queue) !== 0) {
                exit(10);
            }
        }
    }
    demand(DB::table('failed_jobs')->count() === 0, 'no failed jobs after drain');
    echo "PRODUCTION_PRESENCE_QUEUES_EMPTY=PASS\n";

    exit(0);
}

demand(false, 'unknown fixture mode');
