<?php

use App\Jobs\ExternalBackupNotificationJob;
use App\Models\Device;
use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupFileReceipt;
use App\Models\ExternalBackupRule;
use App\Models\Task;
use App\Services\Notifications\ExternalBackupNotificationLedger;
use App\Services\Notifications\ExternalBackupNotificationMessage;
use App\Services\Notifications\ExternalBackupNotificationReconciler;
use Carbon\CarbonImmutable;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Queue;

beforeEach(function () {
    $this->beginTransaction();
    config()->set('cache.default', 'array');
    Cache::forget('custom-backup-notification-scan:v1:external-file:telegram');
    Queue::fake();
    config()->set('rConfig.is_demo', false);
    config()->set('external-backups.runtime_enabled', true);
    config()->set('external-backups.queue_enabled', true);
    config()->set('custom-backup-notifications.enabled', true);
    config()->set('custom-backup-notifications.f02_from_utc', '2026-01-01 00:00:00');
    config()->set('rconfig-telegram.enabled', true);
    config()->set('rconfig-backup-email.enabled', false);
    config()->set('rconfig-whatsapp.enabled', false);
    $device = Device::factory()->create();
    $task = Task::factory()->create(['task_command' => 'rconfig:check-external-backup']);
    $this->rule = ExternalBackupRule::create([
        'task_id' => $task->id,
        'device_id' => $device->id,
        'pattern_mode' => 'glob',
        'filename_pattern' => '*.cfg',
        'enabled' => true,
    ]);
    $this->run = ExternalBackupCheckRun::create([
        'rule_id' => $this->rule->id,
        'device_id' => $device->id,
        'scheduled_at_utc' => '2026-01-01 00:00:00',
        'deadline_at_utc' => '2026-01-01 00:02:00',
        'first_observed_at_utc' => '2026-01-01 00:00:30',
        'last_observed_at_utc' => '2026-01-01 00:02:00',
        'status' => 'failed',
        'reason' => 'deadline_elapsed',
    ]);
    $this->reconciler = app(ExternalBackupNotificationReconciler::class);
});

afterEach(function () {
    Cache::forget('custom-backup-notification-scan:v1:external-file:telegram');
    $this->rollBackTransaction();
});

test('only opted in channels enqueue terminal occurrences on the dedicated queue', function () {
    $this->reconciler->enqueue();
    Queue::assertPushed(ExternalBackupNotificationJob::class, fn ($job): bool => $job->runId === $this->run->id
        && $job->channel === 'telegram' && $job->connection === 'redis_backup_notifications'
        && $job->queue === 'BackupNotifications');
    Queue::assertNotPushed(ExternalBackupNotificationJob::class, fn ($job): bool => $job->channel === 'email');
});

test('invalid cutoff disabled feature and pending runs are not eligible', function () {
    config()->set('custom-backup-notifications.f02_from_utc', '2026-02-30 00:00:00');
    expect($this->reconciler->eligible($this->run->id, 'telegram'))->toBeFalse();
    config()->set('custom-backup-notifications.f02_from_utc', '2026-01-02 00:00:00');
    expect($this->reconciler->eligible($this->run->id, 'telegram'))->toBeFalse();
    config()->set('custom-backup-notifications.f02_from_utc', '2026-01-01 00:00:00');
    config()->set('custom-backup-notifications.enabled', false);
    expect($this->reconciler->eligible($this->run->id, 'telegram'))->toBeFalse();
    config()->set('custom-backup-notifications.enabled', true);
    $this->run->update(['status' => 'pending']);
    expect($this->reconciler->eligible($this->run->id, 'telegram'))->toBeFalse();
    $this->reconciler->enqueue();
    Queue::assertNothingPushed();
});

test('pending intent is recoverable but claimed or uncertain delivery never requeues', function () {
    $ledger = app(ExternalBackupNotificationLedger::class);
    $id = $ledger->reconcile($this->run->id, 'telegram', 'primary', singleDestination: true);
    expect($id)->not->toBeNull();
    expect($this->reconciler->eligible($this->run->id, 'telegram'))->toBeTrue();
    expect($ledger->reconcile($this->run->id, 'telegram', 'rotated', singleDestination: true))->toBeNull();
    foreach (['sending', 'uncertain', 'accepted'] as $status) {
        DB::table('custom_backup_notification_deliveries')->where('id', $id)->update(['status' => $status]);
        expect($this->reconciler->eligible($this->run->id, 'telegram'))->toBeFalse();
    }
});

test('inconsistent terminal failures cannot be scheduled rendered or reconciled', function () {
    $valid = [
        'status' => 'failed', 'reason' => 'deadline_elapsed',
        'first_observed_at_utc' => '2026-01-01 00:00:30',
        'last_observed_at_utc' => '2026-01-01 00:02:00',
    ];
    $ledger = app(ExternalBackupNotificationLedger::class);
    $messages = app(ExternalBackupNotificationMessage::class);
    foreach ([
        ['reason' => 'unknown'],
        ['reason' => 'DEADLINE_ELAPSED'],
        ['status' => 'FAILED'],
        ['last_observed_at_utc' => '2099-01-01 00:00:00'],
        ['last_observed_at_utc' => '2026-01-01 00:01:00'],
        ['first_observed_at_utc' => null],
        ['first_observed_at_utc' => '2025-12-31 23:59:59'],
        ['first_observed_at_utc' => '2026-01-01 00:03:00'],
    ] as $invalid) {
        $this->run->update(array_replace($valid, $invalid));
        expect($this->reconciler->eligible($this->run->id, 'telegram'))->toBeFalse();
        expect($ledger->reconcile($this->run->id, 'telegram', 'primary'))->toBeNull();
        expect(fn () => $messages->metadata($this->run))->toThrow(DomainException::class);
    }
    $this->reconciler->enqueue();
    Queue::assertNothingPushed();
    expect(DB::table('custom_backup_notification_deliveries')->count())->toBe(0);
});

test('success needs ordered observations a filename and a receipt at the recorded terminal instant', function () {
    $valid = [
        'status' => 'success', 'reason' => 'verified_file_receipt', 'matched_filename' => 'demo.cfg',
        'first_observed_at_utc' => '2026-01-01 00:00:30',
        'last_observed_at_utc' => '2026-01-01 00:01:00',
    ];
    $this->run->update($valid);
    $receipt = ExternalBackupFileReceipt::create([
        'check_run_id' => $this->run->id,
        'device_id' => $this->run->device_id,
        'verified_file_token' => str_repeat('e', 64),
        'accepted_at_utc' => '2026-01-01 00:01:00',
    ]);
    $ledger = app(ExternalBackupNotificationLedger::class);
    $messages = app(ExternalBackupNotificationMessage::class);
    foreach ([
        ['first_observed_at_utc' => '2026-01-01 00:01:00'],
        ['last_observed_at_utc' => '2026-01-01 00:02:00'],
        ['matched_filename' => null],
        ['status' => 'failed', 'reason' => 'deadline_elapsed', 'last_observed_at_utc' => '2026-01-01 00:02:00'],
    ] as $invalid) {
        $this->run->update(array_replace($valid, $invalid));
        expect($this->reconciler->eligible($this->run->id, 'telegram'))->toBeFalse();
        expect($ledger->reconcile($this->run->id, 'telegram', 'primary'))->toBeNull();
        expect(fn () => $messages->metadata($this->run))->toThrow(DomainException::class);
    }
    $this->run->update($valid);
    $receipt->update(['accepted_at_utc' => '2026-01-01 00:01:01']);
    expect($this->reconciler->eligible($this->run->id, 'telegram'))->toBeFalse();
    expect($ledger->reconcile($this->run->id, 'telegram', 'primary'))->toBeNull();
    expect(fn () => $messages->metadata($this->run))->toThrow(DomainException::class);
    $receipt->update(['accepted_at_utc' => '2026-01-01 00:01:00']);
    expect($this->reconciler->eligible($this->run->id, 'telegram'))->toBeTrue();
    expect($messages->metadata($this->run)['event'])->toBe('backup.success');
    expect($ledger->reconcile($this->run->id, 'telegram', 'primary'))->not->toBeNull();
});

test('a blocked first batch does not starve later eligible external outcomes', function () {
    $ids = [$this->run->id];
    for ($minute = 1; $minute <= 104; $minute++) {
        $scheduled = CarbonImmutable::parse('2026-01-01 00:00:00', 'UTC')->addMinutes($minute);
        $deadline = $scheduled->addMinutes(2)->format('Y-m-d H:i:s');
        $ids[] = ExternalBackupCheckRun::create([
            'rule_id' => $this->rule->id,
            'device_id' => $this->rule->device_id,
            'scheduled_at_utc' => $scheduled->format('Y-m-d H:i:s'),
            'deadline_at_utc' => $deadline,
            'first_observed_at_utc' => $deadline,
            'last_observed_at_utc' => $deadline,
            'status' => 'failed',
            'reason' => 'deadline_elapsed',
        ])->id;
    }
    $this->reconciler->enqueue();
    Queue::assertPushed(ExternalBackupNotificationJob::class, 100);
    Queue::assertNotPushed(ExternalBackupNotificationJob::class, fn ($job): bool => $job->runId === $ids[104]);

    // No delivery succeeds; the second tick must still visit later rows.
    Queue::fake();
    $this->reconciler->enqueue();
    Queue::assertPushed(ExternalBackupNotificationJob::class, 5);
    Queue::assertPushed(ExternalBackupNotificationJob::class, fn ($job): bool => $job->runId === $ids[104]);

    Queue::fake();
    $this->reconciler->enqueue();
    Queue::assertPushed(ExternalBackupNotificationJob::class, 100);
    Queue::assertPushed(ExternalBackupNotificationJob::class, fn ($job): bool => $job->runId === $ids[0]);

    Cache::forget('custom-backup-notification-scan:v1:external-file:telegram');
    Queue::fake();
    $this->reconciler->enqueue();
    Queue::assertPushed(ExternalBackupNotificationJob::class, fn ($job): bool => $job->runId === $ids[0]);
});

test('both missed-check reasons reconcile and render the original logical deadline without inventing evidence', function (string $reason, string $message) {
    $this->run->update([
        'reason' => $reason, 'first_observed_at_utc' => null,
        'last_observed_at_utc' => null, 'matched_filename' => null,
    ]);
    $ledger = app(ExternalBackupNotificationLedger::class);
    $messages = app(ExternalBackupNotificationMessage::class);
    expect($this->reconciler->eligible($this->run->id, 'telegram'))->toBeTrue();
    $metadata = $messages->metadata($this->run);
    expect($metadata['event'])->toBe('backup.failed');
    expect($metadata['values']['backup.error'])->toBe($message);
    expect($metadata['values']['backup.timestamp'])->toBe('2026-01-01 00:02:00 UTC');
    expect($metadata['values']['event.timestamp'])->toBe('2026-01-01 00:02:00 UTC');
    expect($metadata['values']['backup.filename'])->toBeNull();
    $this->reconciler->enqueue();
    Queue::assertPushed(ExternalBackupNotificationJob::class, fn ($job) => $job->runId === $this->run->id && $job->channel === 'telegram');
    $id = $ledger->reconcile($this->run->id, 'telegram', 'primary');
    expect($id)->not->toBeNull();
    expect($ledger->reconcile($this->run->id, 'telegram', 'primary'))->toBe($id);
    expect(DB::table('custom_backup_notification_deliveries')->count())->toBe(1);
})->with([
    ['scheduler_missed_deadline', 'Scheduled backup check missed its deadline without an observation'],
    ['observation_missed_deadline', 'Backup check deadline elapsed without an observation'],
]);

test('missed-check outcome refuses future deadlines partial observations stale evidence and receipts', function () {
    $valid = [
        'status' => 'failed', 'reason' => 'observation_missed_deadline',
        'first_observed_at_utc' => null, 'last_observed_at_utc' => null,
        'matched_filename' => null, 'deadline_at_utc' => '2026-01-01 00:02:00',
    ];
    $ledger = app(ExternalBackupNotificationLedger::class);
    $messages = app(ExternalBackupNotificationMessage::class);
    foreach ([
        ['reason' => 'OBSERVATION_MISSED_DEADLINE'],
        ['reason' => 'missing'],
        ['status' => 'success'],
        ['deadline_at_utc' => '2099-01-01 00:00:00'],
        ['deadline_at_utc' => '2026-01-01 00:00:00'],
        ['first_observed_at_utc' => '2026-01-01 00:00:30'],
        ['last_observed_at_utc' => '2026-01-01 00:02:00'],
        ['matched_filename' => 'synthetic.cfg'],
    ] as $invalid) {
        $this->run->update(array_replace($valid, $invalid));
        expect($this->reconciler->eligible($this->run->id, 'telegram'))->toBeFalse();
        expect($ledger->reconcile($this->run->id, 'telegram', 'primary'))->toBeNull();
        expect(fn () => $messages->metadata($this->run))->toThrow(DomainException::class);
    }
    $this->run->update($valid);
    $this->run->initial_dispatch_not_before_utc = '2026-01-01 00:01:00';
    $this->run->save();
    expect($this->reconciler->eligible($this->run->id, 'telegram'))->toBeFalse();
    $this->run->initial_dispatch_not_before_utc = null;
    $this->run->stability_baseline = ['version' => 1];
    $this->run->save();
    expect($this->reconciler->eligible($this->run->id, 'telegram'))->toBeFalse();
    $this->run->stability_baseline = null;
    $this->run->save();
    ExternalBackupFileReceipt::create([
        'check_run_id' => $this->run->id, 'device_id' => $this->run->device_id,
        'verified_file_token' => str_repeat('f', 64), 'accepted_at_utc' => '2026-01-01 00:01:00',
    ]);
    expect($this->reconciler->eligible($this->run->id, 'telegram'))->toBeFalse();
    expect($ledger->reconcile($this->run->id, 'telegram', 'primary'))->toBeNull();
    expect(fn () => $messages->metadata($this->run))->toThrow(DomainException::class);
    $this->reconciler->enqueue();
    Queue::assertNothingPushed();
    expect(DB::table('custom_backup_notification_deliveries')->count())->toBe(0);
});
