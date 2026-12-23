<?php

use App\Models\Device;
use App\Models\LocalBackupPresenceRule;
use App\Models\LocalBackupPresenceRun;
use App\Services\ExternalBackups\LocalBackupPresenceRuleActivation;
use App\Services\ExternalBackups\LocalBackupPresenceRuleLifecycle;
use App\Services\Notifications\LocalPresenceNotificationReconciler;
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
        fwrite(STDERR, 'PRODUCTION_NOTIFICATIONS_FAILED: ' . $label . PHP_EOL);
        exit(1);
    }
}

$mode = $argv[1] ?? '';
demand(config('custom-backup-notifications.enabled') === true
    && config('custom-backup-notifications.local_presence_enabled') === true
    && config('rconfig-backup-email.enabled') === true
    && config('rconfig-telegram.enabled') === false
    && config('rconfig-whatsapp.enabled') === false
    && config('custom-backup-notifications.f02_from_utc') === ''
    && config('rconfig-native-backup-notifications.enabled') === false, 'email-only synthetic runtime');

$deliveries = DB::table('custom_backup_notification_deliveries');
if ($mode === 'seed') {
    demand($deliveries->count() === 0 && LocalBackupPresenceRun::count() === 2, 'historical rows intact');
    foreach (LocalBackupPresenceRun::all() as $old) {
        demand(! app(LocalPresenceNotificationReconciler::class)->eligible($old->id, 'email'), 'historical run excluded');
    }
    $device = Device::where('device_name', 'native-ci-device')->sole();
    $due = CarbonImmutable::now(config('app.timezone'))->startOfMinute()->addMinutes(2);
    $rule = app(LocalBackupPresenceRuleLifecycle::class)->create($device->id, 'Production CI notification presence',
        $due->minute . ' ' . $due->hour . ' * * *', [
            'directory_alias' => 'local_backups', 'relative_directory' => 'positive',
            'pattern_mode' => 'glob', 'filename_pattern' => 'backup_*.cfg',
            'minimum_bytes' => 1, 'maximum_age_seconds' => 3600, 'quiet_seconds' => null,
            'deadline_seconds' => 180, 'max_entries' => 100, 'max_matches' => 10, 'max_scan_millis' => 2000,
        ]);
    app(LocalBackupPresenceRuleActivation::class)->change($rule->id, true);
    echo "PRODUCTION_NOTIFICATION_PROSPECTIVE_FLOOR=PASS\n";

    exit(0);
}

demand(LocalBackupPresenceRule::count() === 4, 'bounded rule set');
$rule = LocalBackupPresenceRule::query()->orderByDesc('id')->firstOrFail();
$run = $rule->runs()->first();
demand(DB::table('failed_jobs')->count() === 0 && $deliveries->count() <= 1, 'bounded delivery ledger');
if ($run === null || $run->status === 'pending' || $deliveries->count() === 0) {
    exit(10);
}
$delivery = $deliveries->sole();
demand($run->status === 'present' && $delivery->source_type === 'local-presence'
    && (int) $delivery->source_id === $run->id && $delivery->event_type === 'presence.present'
    && $delivery->channel === 'email', 'exact source delivery');
if (in_array($delivery->status, ['pending', 'sending'], true)) {
    exit(10);
}
demand($delivery->status === 'uncertain', 'closed local SMTP endpoint must not claim success');
if ($mode === 'verify') {
    app(LocalBackupPresenceRuleActivation::class)->change($rule->id, false);
    echo "PRODUCTION_NOTIFICATION_REAL_WORKER_UNCERTAIN=PASS\n";

    exit(0);
}
demand($mode === 'drain' && ! $rule->enabled
    && ! app(LocalPresenceNotificationReconciler::class)->eligible($run->id, 'email'), 'no retry of uncertain delivery');
foreach (config('horizon.environments.production', []) as $supervisor) {
    foreach ($supervisor['queue'] as $queue) {
        if (Queue::connection($supervisor['connection'])->size($queue) !== 0) {
            exit(10);
        }
    }
}
echo "PRODUCTION_NOTIFICATION_NO_REPLAY=PASS\n";
