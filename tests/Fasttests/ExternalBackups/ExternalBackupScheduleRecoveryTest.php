<?php

use App\Models\Device;
use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupFileReceipt;
use App\Models\ExternalBackupRule;
use App\Models\Task;
use App\Services\ExternalBackups\ExternalBackupRuleActivation;
use App\Services\ExternalBackups\ExternalBackupScheduleRecovery;
use Carbon\CarbonImmutable;
use Illuminate\Database\Events\QueryExecuted;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Queue;

beforeEach(function () {
    $this->beginTransaction();
    $this->oldConfig = config('external-backups');
    $this->oldTimezone = config('app.timezone');
    $this->oldDemo = config('rConfig.is_demo');
    config([
        'app.timezone' => 'UTC',
        'rConfig.is_demo' => false,
        'external-backups.runtime_enabled' => true,
        'external-backups.queue_enabled' => true,
        'external-backups.catchup_enabled' => true,
        'external-backups.catchup_epoch' => 'ci-epoch-1',
    ]);
    Queue::fake();
    $this->minute = CarbonImmutable::parse('2026-12-01 10:00:00', 'UTC');
    CarbonImmutable::setTestNow($this->minute);
    $this->device = Device::factory()->create();
    $this->task = Task::factory()->create([
        'task_command' => 'rconfig:check-external-backup', 'task_cron' => '* * * * *',
        'is_paused' => 0, 'is_system' => 0,
    ]);
    $this->task->device()->attach($this->device->id);
    $this->rule = ExternalBackupRule::create([
        'task_id' => $this->task->id, 'device_id' => $this->device->id,
        'pattern_mode' => 'glob', 'filename_pattern' => 'synthetic.cfg', 'enabled' => true,
        'deadline_seconds' => 90,
    ]);
    $this->rule->activated_at_utc = $this->minute->subHour()->format('Y-m-d H:i:s');
    $this->rule->save();
    $this->service = app(ExternalBackupScheduleRecovery::class);
});

afterEach(function () {
    CarbonImmutable::setTestNow();
    config(['external-backups' => $this->oldConfig, 'app.timezone' => $this->oldTimezone, 'rConfig.is_demo' => $this->oldDemo]);
    $this->rollBackTransaction();
});

test('strict recovery commits bounded original occurrences and private cursor without dispatch', function () {
    $before = $this->rule->fresh()->getRawOriginal('updated_at');
    $this->service->reserve($this->rule->id);
    $first = $this->rule->fresh();
    expect($first->getRawOriginal('scheduler_checked_minute_utc'))->toBe('2026-12-01 10:00:00');
    expect($first->getRawOriginal('scheduler_revision'))->toHaveLength(64);
    expect($first->toArray())->not->toHaveKey('scheduler_checked_minute_utc');
    expect($first->toArray())->not->toHaveKey('scheduler_revision');
    expect($first->getRawOriginal('updated_at'))->toBe($before);
    CarbonImmutable::setTestNow($this->minute->addMinutes(7));
    $this->service->reserve($this->rule->id);
    $runs = $this->rule->runs()->orderBy('scheduled_at_utc')->get();
    expect($runs->map(fn (ExternalBackupCheckRun $run) => $run->getRawOriginal('scheduled_at_utc'))->all())->toBe([
        '2026-12-01 10:00:00', '2026-12-01 10:03:00', '2026-12-01 10:04:00',
        '2026-12-01 10:05:00', '2026-12-01 10:06:00', '2026-12-01 10:07:00',
    ]);
    expect($runs[1]->status)->toBe('failed');
    expect($runs[1]->reason)->toBe('scheduler_missed_deadline');
    expect($runs[1]->getRawOriginal('last_observed_at_utc'))->toBeNull();
    expect($runs[4]->status)->toBe('pending');
    expect($runs[4]->getRawOriginal('deadline_at_utc'))->toBe('2026-12-01 10:07:30');
    $checkpoint = $this->rule->fresh()->getRawOriginal();
    expect($checkpoint['scheduler_checked_minute_utc'])->toBe('2026-12-01 10:07:00');
    expect($checkpoint['scheduler_revision'])->toBe($first->getRawOriginal('scheduler_revision'));
    $this->service->reserve($this->rule->id);
    expect($this->rule->fresh()->getRawOriginal())->toBe($checkpoint);
    expect($this->rule->runs()->count())->toBe(6);
    expect(ExternalBackupFileReceipt::count())->toBe(0);
    Queue::assertNothingPushed();
});

test('strict checkpoint resets to current minute when epoch or rule revision changes', function () {
    $this->service->reserve($this->rule->id);
    $previous = $this->rule->fresh()->getRawOriginal('scheduler_revision');
    CarbonImmutable::setTestNow($this->minute->addMinutes(3));
    config(['external-backups.catchup_epoch' => 'ci-epoch-2']);
    $this->service->reserve($this->rule->id);
    expect($this->rule->runs()->count())->toBe(2);
    expect($this->rule->fresh()->getRawOriginal('scheduler_revision'))->not->toBe($previous);
    CarbonImmutable::setTestNow($this->minute->addMinutes(6));
    $this->task->update(['task_cron' => '*/2 * * * *']);
    $this->service->reserve($this->rule->id);
    expect($this->rule->runs()->count())->toBe(3);
    expect($this->rule->runs()->orderByDesc('scheduled_at_utc')->first()->getRawOriginal('scheduled_at_utc'))->toBe('2026-12-01 10:06:00');
    $snapshot = $this->rule->fresh()->getRawOriginal();
    CarbonImmutable::setTestNow($this->minute->addMinutes(5));
    $this->service->reserve($this->rule->id);
    expect($this->rule->fresh()->getRawOriginal())->toBe($snapshot);
    expect($this->rule->runs()->count())->toBe(3);
});

test('strict recovery rolls back all claims when checkpoint write is interrupted', function () {
    $this->service->reserve($this->rule->id);
    $snapshot = $this->rule->fresh()->getRawOriginal();
    CarbonImmutable::setTestNow($this->minute->addMinutes(3));
    $connection = DB::connection();
    $original = $connection->getEventDispatcher();
    expect($original)->not->toBeNull();
    $dispatcher = clone $original;
    $hit = false;
    $dispatcher->listen(QueryExecuted::class, static function (QueryExecuted $event) use (&$hit): void {
        if (str_starts_with(strtolower($event->sql), 'update ') && str_contains($event->sql, 'scheduler_checked_minute_utc')) {
            $hit = true;
            throw new RuntimeException('synthetic checkpoint interruption');
        }
    });
    $connection->setEventDispatcher($dispatcher);
    try {
        expect(fn () => $this->service->reserve($this->rule->id))->toThrow(RuntimeException::class, 'synthetic checkpoint interruption');
        expect($hit)->toBeTrue();
    } finally {
        $connection->setEventDispatcher($original);
    }
    expect($this->rule->fresh()->getRawOriginal())->toBe($snapshot);
    expect($this->rule->runs()->count())->toBe(1);
    $this->service->reserve($this->rule->id);
    expect($this->rule->runs()->count())->toBe(4);
    Queue::assertNothingPushed();
});

test('strict recovery refuses disabled gate missing epoch demo paused and missing activation', function () {
    foreach ([
        ['external-backups.catchup_enabled' => false],
        ['external-backups.catchup_epoch' => ''],
        ['rConfig.is_demo' => true],
        ['external-backups.queue_enabled' => false],
    ] as $override) {
        $old = [];
        foreach ($override as $key => $value) {
            $old[$key] = config($key);
        }
        config($override);
        $this->service->reserve($this->rule->id);
        config($old);
    }
    $this->task->update(['is_paused' => 1]);
    $this->service->reserve($this->rule->id);
    $this->task->update(['is_paused' => 0]);
    $this->rule->activated_at_utc = null;
    $this->rule->save();
    $this->service->reserve($this->rule->id);
    expect($this->rule->fresh()->getRawOriginal('scheduler_checked_minute_utc'))->toBeNull();
    expect($this->rule->runs()->count())->toBe(0);
    Queue::assertNothingPushed();
});

test('supported suspension and same-minute reactivation invalidate the strict checkpoint', function () {
    // Seed on a minute with no due occurrence, so suspension is permissible.
    $this->task->update(['task_cron' => '15 * * * *']);
    $this->service->reserve($this->rule->id);
    expect($this->rule->fresh()->getRawOriginal('scheduler_revision'))->toHaveLength(64);
    expect($this->rule->runs()->count())->toBe(0);
    $activation = app(ExternalBackupRuleActivation::class);
    config([
        'external-backups.finalization_approved' => true,
        'external-backups.receipt_acceptance_enabled' => true,
        'external-backups.intake_root' => '/synthetic-test-only',
        'external-backups.safe_digest_binary' => '/synthetic-test-only/verifier',
        'external-backups.receipt_hmac_key' => 'base64:' . base64_encode(str_repeat('R', 32)),
    ]);
    $activation->change($this->rule->id, false);
    expect($this->rule->fresh()->getRawOriginal('scheduler_checked_minute_utc'))->toBeNull();
    expect($this->rule->fresh()->getRawOriginal('scheduler_revision'))->toBeNull();
    $activation->change($this->rule->id, true);
    expect($this->rule->fresh()->getRawOriginal('activated_at_utc'))->toBe('2026-12-01 10:01:00');
    $this->service->reserve($this->rule->id);
    expect($this->rule->fresh()->getRawOriginal('scheduler_checked_minute_utc'))->toBeNull();
    CarbonImmutable::setTestNow($this->minute->addMinute());
    $this->service->reserve($this->rule->id);
    expect($this->rule->fresh()->getRawOriginal('scheduler_checked_minute_utc'))->toBe('2026-12-01 10:01:00');
    expect($this->rule->runs()->count())->toBe(0);
});

test('strict recovery timezone change seeds current minute only', function () {
    $this->service->reserve($this->rule->id);
    CarbonImmutable::setTestNow($this->minute->addMinutes(4));
    config(['app.timezone' => 'Europe/Rome']);
    $this->service->reserve($this->rule->id);
    expect($this->rule->runs()->count())->toBe(2);
    expect($this->rule->runs()->orderByDesc('scheduled_at_utc')->first()->getRawOriginal('scheduled_at_utc'))->toBe('2026-12-01 10:04:00');
});
