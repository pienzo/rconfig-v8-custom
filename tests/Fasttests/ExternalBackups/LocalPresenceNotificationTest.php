<?php

use App\Jobs\LocalPresenceNotificationJob;
use App\Models\Device;
use App\Models\LocalBackupPresenceRule;
use App\Models\Task;
use App\Services\ExternalBackups\LocalBackupPresenceOccurrenceClaim;
use App\Services\ExternalBackups\LocalBackupPresenceRunState;
use App\Services\Notifications\LocalPresenceNotificationDispatcher;
use App\Services\Notifications\LocalPresenceNotificationMessage;
use App\Services\Notifications\LocalPresenceNotificationReconciler;
use Carbon\CarbonImmutable;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Queue;

beforeEach(function () {
    config([
        'cache.default' => 'array',
        'rConfig.is_demo' => false,
        'app.timezone' => 'UTC',
        'local-backup-presence.runtime_enabled' => true,
        'local-backup-presence.queue_enabled' => true,
        'custom-backup-notifications.enabled' => true,
        'custom-backup-notifications.local_presence_enabled' => true,
        'custom-backup-notifications.local_presence_from_utc' => '2026-01-01 00:00:00',
        'custom-backup-notifications.local_presence_events_telegram' => 'presence.present,presence.absent,presence.error',
        'custom-backup-notifications.local_presence_events_email' => '',
        'custom-backup-notifications.local_presence_events_whatsapp' => '',
        'rconfig-telegram.enabled' => true,
        'rconfig-telegram.bot_token' => '123456:' . str_repeat('x', 35),
        'rconfig-telegram.chat_id' => '-1001234567890',
        'rconfig-backup-email.enabled' => false,
        'rconfig-whatsapp.enabled' => false,
        'rconfig-whatsapp.presence_policy_approved' => false,
    ]);
    Http::preventStrayRequests();
    Http::fake([
        'https://api.telegram.org/*' => Http::response(['ok' => true]),
        'https://graph.facebook.com/*' => Http::response(['messages' => [['id' => 'wamid.SYNTHETIC']]]),
    ]);
    $this->device = Device::factory()->create(['device_name' => 'Demo <presence>']);
    $this->task = Task::factory()->create([
        'task_command' => LocalBackupPresenceOccurrenceClaim::TASK_COMMAND,
        'task_devices' => 1,
        'task_categories' => 0,
        'task_tags' => 0,
        'task_email_notify' => false,
        'download_report_notify' => false,
        'verbose_download_report_notify' => false,
        'is_system' => 0,
        'is_paused' => 0,
        'task_cron' => '0 6 * * *',
    ]);
    $this->task->device()->attach($this->device->id);
    $this->rule = LocalBackupPresenceRule::create([
        'task_id' => $this->task->id,
        'device_id' => $this->device->id,
        'directory_alias' => 'synthetic',
        'relative_directory' => 'private-test',
        'pattern_mode' => 'glob',
        'filename_pattern' => 'backup_*.cfg',
    ]);
    $this->rule->enabled = true;
    $this->rule->activated_at_utc = '2026-01-01 05:00:00';
    $this->rule->save();

    $claim = app(LocalBackupPresenceOccurrenceClaim::class);
    $state = app(LocalBackupPresenceRunState::class);
    $instant = CarbonImmutable::parse('2026-01-01 06:00:00', 'UTC');
    $present = $claim->claim($this->rule->id, $instant);
    $this->present = $state->record($this->rule->id, $present->id, $instant->addMinute(), [
        'status' => 'present', 'reason' => 'stable_matching_file_observed', 'filename' => 'backup_a.cfg',
    ]);

    $instant = $instant->addDay();
    $absent = $claim->claim($this->rule->id, $instant);
    $state->record($this->rule->id, $absent->id, $instant->addMinutes(59), [
        'status' => 'absent', 'reason' => 'no_matching_file', 'filename' => null,
    ]);
    $this->absent = $state->expire($this->rule->id, $absent->id, $instant->addHour());

    $instant = $instant->addDay();
    $error = $claim->claim($this->rule->id, $instant);
    $this->errorRun = $state->expire($this->rule->id, $error->id, $instant->addHour());
    $this->pending = $claim->claim($this->rule->id, $instant->addDay());
});

afterEach(function () {
    if (isset($this->rule)) {
        $runs = DB::table('local_backup_presence_runs')->where('rule_id', $this->rule->id);
        DB::table('custom_backup_notification_deliveries')->where('source_type', 'local-presence')
            ->whereIn('source_id', (clone $runs)->pluck('id'))->delete();
        $runs->delete();
        DB::table('local_backup_presence_rules')->where('id', $this->rule->id)->delete();
    }
    if (isset($this->task)) {
        $this->task->device()->detach();
        DB::table('tasks')->where('id', $this->task->id)->delete();
    }
    if (isset($this->device)) {
        DB::table('devices')->where('id', $this->device->id)->delete();
    }
    config([
        'custom-backup-notifications.enabled' => false,
        'custom-backup-notifications.local_presence_enabled' => false,
        'rconfig-telegram.enabled' => false,
        'rconfig-whatsapp.enabled' => false,
        'rconfig-whatsapp.policy_approved' => false,
        'rconfig-whatsapp.presence_policy_approved' => false,
        'local-backup-presence.runtime_enabled' => false,
        'local-backup-presence.queue_enabled' => false,
    ]);
});

test('three scheduled observation events have their own ledger and use Telegram once', function () {
    $dispatcher = app(LocalPresenceNotificationDispatcher::class);
    $messages = app(LocalPresenceNotificationMessage::class);
    foreach ([$this->present, $this->absent, $this->errorRun] as $run) {
        $metadata = $messages->metadata($run);
        expect($metadata['event'])->toBe('presence.' . $run->status);
        expect($metadata['values']['backup.source'])->toBe('local-presence');
        expect($metadata['values'])->not->toHaveKey('backup.filename');
        expect($dispatcher->dispatch($run->id, 'telegram'))->toBe('accepted');
        expect($dispatcher->dispatch($run->id, 'telegram'))->toBe('skipped');
        $this->assertDatabaseHas('custom_backup_notification_deliveries', [
            'source_type' => 'local-presence', 'source_id' => $run->id,
            'event_type' => $metadata['event'], 'channel' => 'telegram', 'status' => 'accepted',
        ]);
    }

    expect($messages->metadata($this->errorRun)['values']['event.timestamp'])->toBe('2026-01-03 07:00:00 UTC');
    config()->set('rconfig-telegram.chat_id', '-1001234567891');
    expect($dispatcher->dispatch($this->present->id, 'telegram'))->toBe('skipped');
    Http::assertSentCount(3);
    Http::assertSent(fn (Request $request): bool => str_contains($request['text'], 'Demo &lt;presence&gt;')
        && str_contains($request['text'], 'PRESENT')
        && str_contains($request['text'], 'non certifica integrità')
        && ! str_contains($request['text'], 'private-test'));
});

test('source floor and event selection constrain queue and direct dispatch', function () {
    Queue::fake();
    DB::table('local_backup_presence_manual_sessions')->insert([
        'id' => '99999999-9999-4999-8999-999999999999',
        'rule_id' => $this->rule->id,
        'requested_at' => 1767416400,
        'expires_at' => 1767416460,
        'status' => 'present',
    ]);
    $reconciler = app(LocalPresenceNotificationReconciler::class);
    $dispatcher = app(LocalPresenceNotificationDispatcher::class);
    config()->set('custom-backup-notifications.local_presence_from_utc', '2026-01-02 00:00:00');
    config()->set('custom-backup-notifications.local_presence_events_telegram', 'presence.absent');
    $reconciler->enqueue();
    Queue::assertPushed(LocalPresenceNotificationJob::class, fn ($job): bool => $job->runId === $this->absent->id
        && $job->channel === 'telegram' && $job->queue === 'BackupNotifications'
        && $job->connection === 'redis_backup_notifications');
    Queue::assertNotPushed(LocalPresenceNotificationJob::class, fn ($job): bool => $job->runId !== $this->absent->id);
    expect($dispatcher->dispatch($this->present->id, 'telegram'))->toBe('skipped');
    expect($dispatcher->dispatch($this->errorRun->id, 'telegram'))->toBe('skipped');
    expect($dispatcher->dispatch($this->pending->id, 'telegram'))->toBe('skipped');
    config()->set('custom-backup-notifications.local_presence_events_telegram', 'backup.success,presence.absent');
    expect($reconciler->cutoff('telegram'))->toBeNull();
    config()->set('custom-backup-notifications.local_presence_events_telegram', 'presence.absent');
    config()->set('custom-backup-notifications.local_presence_from_utc', '2026-02-30 00:00:00');
    expect($reconciler->cutoff('telegram'))->toBeNull();
    config()->set('custom-backup-notifications.local_presence_from_utc', '2026-01-01 00:00:00');
    config()->set('custom-backup-notifications.local_presence_enabled', false);
    expect($dispatcher->dispatch($this->absent->id, 'telegram'))->toBe('skipped');
    Http::assertNothingSent();
});

test('inconsistent terminal rows cannot create a notification', function () {
    $reconciler = app(LocalPresenceNotificationReconciler::class);
    $dispatcher = app(LocalPresenceNotificationDispatcher::class);
    DB::table('local_backup_presence_runs')->where('id', $this->present->id)
        ->update(['reason' => 'scan_failed']);
    DB::table('local_backup_presence_runs')->where('id', $this->absent->id)
        ->update(['last_observed_at_utc' => '2026-01-02 06:30:00']);
    foreach ([$this->present, $this->absent] as $run) {
        expect($reconciler->eligible($run->id, 'telegram'))->toBeFalse();
        expect($dispatcher->dispatch($run->id, 'telegram'))->toBe('skipped');
    }
    Http::assertNothingSent();
});

test('WhatsApp presence requires distinct approval and approved template mapping', function () {
    config([
        'custom-backup-notifications.local_presence_events_whatsapp' => 'presence.error',
        'rconfig-whatsapp.enabled' => true,
        'rconfig-whatsapp.policy_approved' => true,
        'rconfig-whatsapp.from_utc' => '2026-01-01 00:00:00',
        'rconfig-whatsapp.access_token' => 'EAA' . str_repeat('x', 55),
        'rconfig-whatsapp.phone_number_id' => '123456789012345',
        'rconfig-whatsapp.recipient' => '15550100123',
        'rconfig-whatsapp.graph_version' => 'v26.0',
        'rconfig-whatsapp.template_language' => 'it',
        'rconfig-whatsapp.template_success' => 'backup_success_alert',
        'rconfig-whatsapp.template_presence_error' => 'backup_success_alert',
        'rconfig-whatsapp.body_fields_presence_error' => 'backup.status,event.id',
    ]);
    $dispatcher = app(LocalPresenceNotificationDispatcher::class);
    expect($dispatcher->dispatch($this->errorRun->id, 'whatsapp'))->toBe('skipped');
    config()->set('rconfig-whatsapp.presence_policy_approved', true);
    expect(fn () => $dispatcher->dispatch($this->errorRun->id, 'whatsapp'))->toThrow(RuntimeException::class, 'distinct');
    Http::assertNothingSent();
    config()->set('rconfig-whatsapp.template_presence_error', 'presence_error_alert');
    expect($dispatcher->dispatch($this->errorRun->id, 'whatsapp'))->toBe('accepted');
    expect($dispatcher->dispatch($this->errorRun->id, 'whatsapp'))->toBe('skipped');
    Http::assertSentCount(1);
    Http::assertSent(fn (Request $request): bool => $request['type'] === 'template'
        && $request['template']['name'] === 'presence_error_alert'
        && $request['template']['components'][0]['parameters'][0]['text'] === 'ERROR'
        && $request['template']['components'][0]['parameters'][1]['text'] === 'local-presence:' . $this->errorRun->id);
});
