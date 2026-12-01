<?php

use App\Models\Device;
use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupFileReceipt;
use App\Models\ExternalBackupRule;
use App\Models\Task;
use App\Services\ExternalBackups\ExternalBackupOccurrenceClaimService;
use Carbon\CarbonImmutable;
use Illuminate\Database\Eloquent\ModelNotFoundException;

beforeEach(function () {
    $this->beginTransaction();

    $this->task = Task::factory()->create();
    $this->device = Device::factory()->create();
    $this->rule = ExternalBackupRule::create([
        'task_id' => $this->task->id,
        'device_id' => $this->device->id,
        'pattern_mode' => 'glob',
        'filename_pattern' => 'synthetic_*.cfg',
        'deadline_seconds' => 3600,
        'enabled' => true,
    ]);
    $this->service = new ExternalBackupOccurrenceClaimService;
    $this->instant = CarbonImmutable::parse('2026-11-22 15:00:00', 'UTC');
});

afterEach(function () {
    CarbonImmutable::setTestNow();
    $this->rollBackTransaction();
});

test('claim creates a pending UTC occurrence linked to authoritative rule and device', function () {
    $run = $this->service->claim($this->rule->id, $this->instant);

    expect((int) $run->rule_id)->toBe($this->rule->id);
    expect((int) $run->device_id)->toBe($this->device->id);
    expect($run->fresh()->status)->toBe('pending');
    expect($run->scheduled_at_utc->format('Y-m-d H:i:s'))->toBe('2026-11-22 15:00:00');
    expect($run->deadline_at_utc->format('Y-m-d H:i:s'))->toBe('2026-11-22 16:00:00');
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('retrying the same scheduled instant returns the same row without creating a duplicate', function () {
    $first = $this->service->claim($this->rule->id, $this->instant);
    $second = $this->service->claim($this->rule->id, $this->instant);

    expect($second->id)->toBe($first->id);
    expect(ExternalBackupCheckRun::count())->toBe(1);
});

test('two separate UTC instants produce distinct occurrences', function () {
    $first = $this->service->claim($this->rule->id, $this->instant);
    $second = $this->service->claim($this->rule->id, $this->instant->addHour());

    expect($second->id)->not->toBe($first->id);
    expect(ExternalBackupCheckRun::count())->toBe(2);
});

test('equivalent timezone-offset instants cannot create duplicate occurrences', function () {
    $first = $this->service->claim($this->rule->id, $this->instant);
    $romeTime = CarbonImmutable::parse('2026-11-22 16:00:00', 'Europe/Rome');
    $second = $this->service->claim($this->rule->id, $romeTime);

    expect($second->id)->toBe($first->id);
    expect(ExternalBackupCheckRun::count())->toBe(1);
});

test('retries do not reset a terminal status, reason, deadline or observation', function () {
    $first = $this->service->claim($this->rule->id, $this->instant);
    $first->update([
        'status' => 'failed',
        'reason' => 'missing',
        'matched_filename' => 'synthetic_first.cfg',
    ]);
    $this->rule->update(['deadline_seconds' => 1800]);

    $retried = $this->service->claim($this->rule->id, $this->instant);

    expect($retried->id)->toBe($first->id);
    expect($retried->status)->toBe('failed');
    expect($retried->reason)->toBe('missing');
    expect($retried->matched_filename)->toBe('synthetic_first.cfg');
    expect($retried->deadline_at_utc->format('Y-m-d H:i:s'))->toBe('2026-11-22 16:00:00');
});

test('a disabled rule cannot create a new occurrence', function () {
    $this->rule->update(['enabled' => false]);

    expect(fn () => $this->service->claim($this->rule->id, $this->instant))->toThrow(DomainException::class);
    expect(ExternalBackupCheckRun::count())->toBe(0);
});

test('missing rule and invalid IDs fail without creating a row', function () {
    expect(fn () => $this->service->claim(0, $this->instant))->toThrow(InvalidArgumentException::class);
    expect(fn () => $this->service->claim(PHP_INT_MAX, $this->instant))->toThrow(ModelNotFoundException::class);
    expect(ExternalBackupCheckRun::count())->toBe(0);
});

test('subsecond instants are refused rather than being silently rounded into a duplicate', function () {
    $fractional = CarbonImmutable::parse('2026-11-22 15:00:00.123456', 'UTC');

    expect(fn () => $this->service->claim($this->rule->id, $fractional))->toThrow(InvalidArgumentException::class);
    expect(ExternalBackupCheckRun::count())->toBe(0);
});

test('an invalid deadline configuration fails closed without inserting', function () {
    $this->rule->update(['deadline_seconds' => 0]);

    expect(fn () => $this->service->claim($this->rule->id, $this->instant))->toThrow(DomainException::class);
    expect(ExternalBackupCheckRun::count())->toBe(0);
});

test('device assignment always comes from locked DB rule rather than caller-supplied stale model', function () {
    $other = Device::factory()->create();
    $this->rule->device_id = $other->id;

    $run = $this->service->claim($this->rule->id, $this->instant);

    expect((int) $run->device_id)->toBe($this->device->id);
});

test('different rules may claim the same UTC instant without sharing an occurrence', function () {
    $other = Device::factory()->create();
    $secondRule = ExternalBackupRule::create([
        'task_id' => $this->task->id,
        'device_id' => $other->id,
        'pattern_mode' => 'glob',
        'filename_pattern' => 'config_*.cfg',
        'enabled' => true,
    ]);

    $first = $this->service->claim($this->rule->id, $this->instant);
    $second = $this->service->claim($secondRule->id, $this->instant);

    expect($first->id)->not->toBe($second->id);
    expect(ExternalBackupCheckRun::count())->toBe(2);
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

function f02PrepareRecoveredClaim($test): void
{
    $test->task->update(['task_command' => 'rconfig:check-external-backup', 'task_cron' => '* * * * *', 'is_paused' => 0, 'is_system' => 0]);
    $test->task->device()->attach($test->device->id);
    $test->rule->activated_at_utc = $test->instant->subMinute()->format('Y-m-d H:i:s');
    $test->rule->deadline_seconds = 30;
    $test->rule->save();
}

test('recovered expired slot is a terminal scheduler failure without any observed file or receipt', function () {
    f02PrepareRecoveredClaim($this);
    $checked = $this->instant->addMinute();
    CarbonImmutable::setTestNow($checked);

    $run = $this->service->claimRecovered($this->rule->id, $this->instant, $checked)->fresh();
    expect($run->status)->toBe('failed');
    expect($run->reason)->toBe('scheduler_missed_deadline');
    expect($run->getRawOriginal('scheduled_at_utc'))->toBe($this->instant->format('Y-m-d H:i:s'));
    expect($run->getRawOriginal('deadline_at_utc'))->toBe($this->instant->addSeconds(30)->format('Y-m-d H:i:s'));
    expect($run->getRawOriginal('first_observed_at_utc'))->toBeNull();
    expect($run->getRawOriginal('last_observed_at_utc'))->toBeNull();
    expect($run->matched_filename)->toBeNull();
    expect($run->stability_baseline)->toBeNull();
    expect($run->receipt()->exists())->toBeFalse();
    $snapshot = $run->getRawOriginal();
    expect($this->service->claimRecovered($this->rule->id, $this->instant, $checked)->getRawOriginal())->toBe($snapshot);
    expect($this->service->claim($this->rule->id, $this->instant)->getRawOriginal())->toBe($snapshot);
    expect(ExternalBackupCheckRun::count())->toBe(1);
});

test('recovered open slot retains original deadline and existing rows never get reclassified', function () {
    f02PrepareRecoveredClaim($this);
    CarbonImmutable::setTestNow($this->instant->addSeconds(10));
    $run = $this->service->claimRecovered($this->rule->id, $this->instant, $this->instant)->fresh();
    expect($run->status)->toBe('pending');
    expect($run->getRawOriginal('deadline_at_utc'))->toBe($this->instant->addSeconds(30)->format('Y-m-d H:i:s'));
    $snapshot = $run->getRawOriginal();
    CarbonImmutable::setTestNow($this->instant->addMinute());
    expect($this->service->claimRecovered($this->rule->id, $this->instant, $this->instant->addMinute())->getRawOriginal())->toBe($snapshot);
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('recovery refuses future and out-of-window minutes, missing activation and paused task', function () {
    f02PrepareRecoveredClaim($this);
    $checked = $this->instant->addMinute();
    CarbonImmutable::setTestNow($checked);
    expect(fn () => $this->service->claimRecovered($this->rule->id, $checked->subMinutes(5), $checked))->toThrow(DomainException::class);
    expect(fn () => $this->service->claimRecovered($this->rule->id, $checked, $checked->addMinute()))->toThrow(DomainException::class);
    expect(fn () => $this->service->claimRecovered($this->rule->id, $checked->addMinute(), $checked))->toThrow(DomainException::class);
    expect(fn () => $this->service->claimRecovered($this->rule->id, $this->instant->addSecond(), $checked))->toThrow(DomainException::class);
    expect(fn () => $this->service->claimRecovered($this->rule->id, $this->instant, $this->instant))->toThrow(DomainException::class);
    $this->task->update(['task_cron' => '15 * * * *']);
    expect(fn () => $this->service->claimRecovered($this->rule->id, $this->instant, $checked))->toThrow(DomainException::class);
    $this->task->update(['task_cron' => '* * * * *']);
    $this->rule->activated_at_utc = null;
    $this->rule->save();
    expect(fn () => $this->service->claimRecovered($this->rule->id, $this->instant, $checked))->toThrow(DomainException::class);
    $this->rule->activated_at_utc = $checked->format('Y-m-d H:i:s');
    $this->rule->save();
    expect(fn () => $this->service->claimRecovered($this->rule->id, $this->instant, $checked))->toThrow(DomainException::class);
    $this->task->update(['is_paused' => 1]);
    expect(fn () => $this->service->claimRecovered($this->rule->id, $checked, $checked))->toThrow(DomainException::class);
    expect(ExternalBackupCheckRun::count())->toBe(0);
});
