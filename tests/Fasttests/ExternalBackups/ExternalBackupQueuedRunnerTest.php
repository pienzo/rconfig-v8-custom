<?php

use App\Jobs\ExternalBackupExpirePendingJob;
use App\Jobs\ExternalBackupFollowUpObservationJob;
use App\Jobs\ExternalBackupStartObservationJob;
use App\Models\Device;
use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupFileReceipt;
use App\Models\ExternalBackupRule;
use App\Models\Task;
use App\Services\ExternalBackups\ExternalBackupFollowUpDispatch;
use App\Services\ExternalBackups\ExternalBackupInitialDispatch;
use App\Services\ExternalBackups\ExternalBackupOccurrenceClaimService;
use App\Services\ExternalBackups\ExternalBackupScheduledDispatch;
use Carbon\CarbonImmutable;
use Illuminate\Support\Facades\Bus;
use Illuminate\Support\Facades\Queue;

beforeEach(function () {
    $this->beginTransaction();
    Queue::fake();
    $this->device = Device::factory()->create();
    $this->task = Task::factory()->create([
        'task_command' => 'rconfig:check-external-backup',
        'is_paused' => 0,
    ]);
    $this->rule = ExternalBackupRule::create([
        'task_id' => $this->task->id,
        'device_id' => $this->device->id,
        'pattern_mode' => 'glob',
        'filename_pattern' => 'synthetic_*.cfg',
        'minimum_bytes' => 1,
        'quiet_seconds' => 2,
        'deadline_seconds' => 120,
        'enabled' => true,
    ]);

    $this->root = sys_get_temp_dir() . '/rconfig-f02-runner-' . bin2hex(random_bytes(8));
    mkdir($this->root, 0700);
    $this->inbox = $this->root . '/' . $this->device->id;
    mkdir($this->inbox, 0700);
    config()->set('external-backups.intake_root', $this->root);
    config()->set('external-backups.runtime_enabled', true);
    config()->set('external-backups.queue_enabled', true);
    $this->instant = CarbonImmutable::now('UTC')->startOfSecond();
    CarbonImmutable::setTestNow($this->instant);
});

afterEach(function () {
    foreach (glob($this->inbox . '/*') ?: [] as $path) {
        unlink($path);
    }
    rmdir($this->inbox);
    rmdir($this->root);
    CarbonImmutable::setTestNow();
    config()->set('external-backups.intake_root', '');
    config()->set('external-backups.runtime_enabled', false);
    config()->set('external-backups.queue_enabled', false);
    $this->rollBackTransaction();
});

function f02RunStartInstant(CarbonImmutable $now): string
{
    return $now->startOfMinute()->format('Y-m-d H:i:s');
}

test('F02 scheduled first observation claims a durable pending occurrence and queues follow up', function () {
    $file = $this->inbox . '/synthetic_today.cfg';
    file_put_contents($file, 'SYNTHETIC-CONTENTS');
    touch($file, $this->instant->getTimestamp());

    $start = new ExternalBackupStartObservationJob($this->rule->id, f02RunStartInstant($this->instant));
    app()->call([$start, 'handle']);

    $run = ExternalBackupCheckRun::firstOrFail();
    expect($run->last_observed_at_utc)->not->toBeNull();
    expect($run->status)->toBe('pending');
    expect($run->reason)->toBe('unstable');
    expect($run->device_id)->toBe($this->device->id);
    expect($run->fresh()->stability_baseline['scan']['files'][0]['filename'])->toBe('synthetic_today.cfg');
    expect($run->fresh()->stability_baseline['generation'])->toBe($this->instant->getTimestamp());
    expect($run->fresh()->toArray())->not->toHaveKey('stability_baseline');
    expect(ExternalBackupFileReceipt::count())->toBe(0);
    Queue::assertPushed(ExternalBackupFollowUpObservationJob::class, 1);
    Queue::assertPushed(ExternalBackupFollowUpObservationJob::class, fn ($job) => $job->previousScan === []
        && $job->previousObservedAtUtc === $this->instant->format('Y-m-d H:i:s'));

    // Duplicate queue delivery must not create another occurrence.
    app()->call([$start, 'handle']);
    expect(ExternalBackupCheckRun::count())->toBe(1);
    Queue::assertPushed(ExternalBackupFollowUpObservationJob::class, 1);
});

test('F02 missing backup expires to durable FAILED without a receipt or SUCCESS', function () {
    $start = new ExternalBackupStartObservationJob($this->rule->id, f02RunStartInstant($this->instant));
    app()->call([$start, 'handle']);
    expect(ExternalBackupCheckRun::firstOrFail()->reason)->toBe('missing');
    expect(ExternalBackupCheckRun::firstOrFail()->stability_baseline['scan']['files'])->toBe([]);

    CarbonImmutable::setTestNow($this->instant->addSeconds(121));
    app()->call([new ExternalBackupExpirePendingJob, 'handle']);

    expect(ExternalBackupCheckRun::firstOrFail()->status)->toBe('failed');
    expect(ExternalBackupCheckRun::firstOrFail()->stability_baseline)->toBeNull();
    expect(ExternalBackupCheckRun::firstOrFail()->reason)->toBe('missing');
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('F02 second metadata observation never marks success without a trusted file receipt', function () {
    $file = $this->inbox . '/synthetic_recent.cfg';
    file_put_contents($file, 'SYNTHETIC-CONTENTS');
    touch($file, $this->instant->getTimestamp());

    $start = new ExternalBackupStartObservationJob($this->rule->id, f02RunStartInstant($this->instant));
    app()->call([$start, 'handle']);

    $follow = null;
    Queue::assertPushed(ExternalBackupFollowUpObservationJob::class, function ($job) use (&$follow) {
        $follow = $job;

        return true;
    });
    expect($follow)->not->toBeNull();

    CarbonImmutable::setTestNow($this->instant->addSeconds(4));
    app()->call([$follow, 'handle']);

    expect(ExternalBackupCheckRun::firstOrFail()->status)->toBe('pending');
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('F02 runtime flag and per-rule pause disable all automatic observations', function () {
    config()->set('external-backups.runtime_enabled', false);
    app()->call([new ExternalBackupStartObservationJob($this->rule->id, f02RunStartInstant($this->instant)), 'handle']);
    expect(ExternalBackupCheckRun::count())->toBe(0);

    config()->set('external-backups.runtime_enabled', true);
    $this->task->update(['is_paused' => 1]);
    app()->call([new ExternalBackupStartObservationJob($this->rule->id, f02RunStartInstant($this->instant)), 'handle']);
    expect(ExternalBackupCheckRun::count())->toBe(0);

    $this->task->update(['is_paused' => 0]);
    $this->rule->update(['enabled' => false]);
    app()->call([new ExternalBackupStartObservationJob($this->rule->id, f02RunStartInstant($this->instant)), 'handle']);
    expect(ExternalBackupCheckRun::count())->toBe(0);
});

test('F02 sweeper expiry without observation preserves null evidence', function () {
    $run = ExternalBackupCheckRun::create([
        'rule_id' => $this->rule->id,
        'device_id' => $this->device->id,
        'scheduled_at_utc' => $this->instant->subSeconds(121)->format('Y-m-d H:i:s'),
        'deadline_at_utc' => $this->instant->subSecond()->format('Y-m-d H:i:s'),
        'status' => 'pending',
    ]);

    app()->call([new ExternalBackupExpirePendingJob, 'handle']);

    expect($run->fresh()->status)->toBe('failed');
    expect($run->fresh()->reason)->toBe('observation_missed_deadline');
    expect($run->fresh()->getRawOriginal('first_observed_at_utc'))->toBeNull();
    expect($run->fresh()->getRawOriginal('last_observed_at_utc'))->toBeNull();
    expect($run->receipt()->exists())->toBeFalse();
});

test('F02 follow-up expiry preserves the last validated failure reason', function () {
    $observedAt = $this->instant->subSeconds(10)->format('Y-m-d H:i:s');
    $run = ExternalBackupCheckRun::create([
        'rule_id' => $this->rule->id,
        'device_id' => $this->device->id,
        'scheduled_at_utc' => $this->instant->subSeconds(121)->format('Y-m-d H:i:s'),
        'deadline_at_utc' => $this->instant->subSecond()->format('Y-m-d H:i:s'),
        'status' => 'pending',
        'reason' => 'stale',
        'first_observed_at_utc' => $observedAt,
        'last_observed_at_utc' => $observedAt,
    ]);

    $previousScan = ['directory_present' => false, 'scanned_entries' => 0, 'files' => []];
    app()->call([new ExternalBackupFollowUpObservationJob($run->id, $previousScan, $observedAt), 'handle']);

    expect($run->fresh()->status)->toBe('failed');
    expect($run->fresh()->reason)->toBe('stale');
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('strict initial publication failure retains the original unobserved SQL occurrence', function () {
    $minute = $this->instant->startOfMinute();
    Bus::shouldReceive('dispatch')->once()->with(Mockery::on(
        fn ($job) => $job instanceof ExternalBackupStartObservationJob
            && $job->ruleId === $this->rule->id
            && $job->scheduledAtUtc === $minute->format('Y-m-d H:i:s')
    ))->andThrow(new RuntimeException('synthetic unavailable transport'));

    expect(fn () => app(ExternalBackupScheduledDispatch::class)->reserveAndDispatch($this->rule->id, $minute))
        ->toThrow(RuntimeException::class, 'F02 initial queue dispatch failed after occurrence reservation.');

    $run = ExternalBackupCheckRun::where('rule_id', $this->rule->id)->sole();
    expect($run->status)->toBe('pending');
    expect($run->getRawOriginal('scheduled_at_utc'))->toBe($minute->format('Y-m-d H:i:s'));
    expect($run->getRawOriginal('deadline_at_utc'))->toBe($minute->addSeconds(120)->format('Y-m-d H:i:s'));
    expect($run->last_observed_at_utc)->toBeNull();
    expect($run->getRawOriginal('initial_dispatch_not_before_utc'))->toBe($this->instant->addSeconds(55)->format('Y-m-d H:i:s'));
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('strict initial reservation rechecks gates and activation before dispatch', function () {
    $service = app(ExternalBackupScheduledDispatch::class);
    $minute = $this->instant->startOfMinute();
    config(['external-backups.queue_enabled' => false]);
    $service->reserveAndDispatch($this->rule->id, $minute);
    config(['external-backups.queue_enabled' => true]);
    $this->task->update(['is_paused' => 1]);
    $service->reserveAndDispatch($this->rule->id, $minute);
    $this->task->update(['is_paused' => 0]);
    $this->rule->activated_at_utc = $minute->addMinute()->format('Y-m-d H:i:s');
    $this->rule->save();
    $service->reserveAndDispatch($this->rule->id, $minute);

    expect(ExternalBackupCheckRun::where('rule_id', $this->rule->id)->count())->toBe(0);
    Queue::assertNothingPushed();
});

test('strict initial reservation never restarts observed or terminal occurrences', function () {
    $service = app(ExternalBackupScheduledDispatch::class);
    $minute = $this->instant->startOfMinute();
    $service->reserveAndDispatch($this->rule->id, $minute);
    Queue::assertPushed(ExternalBackupStartObservationJob::class, 1);
    $run = ExternalBackupCheckRun::where('rule_id', $this->rule->id)->sole();
    app()->call([new ExternalBackupStartObservationJob($this->rule->id, $minute->format('Y-m-d H:i:s')), 'handle']);
    $observed = $run->fresh()->getRawOriginal();
    $service->reserveAndDispatch($this->rule->id, $minute);
    expect($run->fresh()->getRawOriginal())->toBe($observed);
    CarbonImmutable::setTestNow($minute->addSeconds(120));
    app()->call([new ExternalBackupExpirePendingJob, 'handle']);
    $terminal = $run->fresh()->getRawOriginal();
    expect($terminal['status'])->toBe('failed');
    $service->reserveAndDispatch($this->rule->id, $minute);
    expect($run->fresh()->getRawOriginal())->toBe($terminal);
    Queue::assertPushed(ExternalBackupStartObservationJob::class, 1);
});

test('strict recovery respects the shared cooldown and never rewrites an observed occurrence', function () {
    $minute = $this->instant->startOfMinute();
    $scheduler = app(ExternalBackupScheduledDispatch::class);
    $recovery = app(ExternalBackupInitialDispatch::class);
    $scheduler->reserveAndDispatch($this->rule->id, $minute);
    $run = ExternalBackupCheckRun::where('rule_id', $this->rule->id)->sole();
    $first = $run->getRawOriginal();
    $scheduler->reserveAndDispatch($this->rule->id, $minute);
    CarbonImmutable::setTestNow($this->instant->addSeconds(54));
    $recovery->reconcile();
    Queue::assertPushed(ExternalBackupStartObservationJob::class, 1);
    expect($run->fresh()->getRawOriginal())->toBe($first);

    CarbonImmutable::setTestNow($this->instant->addSeconds(55));
    $recovery->reconcile();
    $recovery->reconcile();
    Queue::assertPushed(ExternalBackupStartObservationJob::class, 2);
    expect($run->fresh()->getRawOriginal('deadline_at_utc'))->toBe($first['deadline_at_utc']);
    expect($run->fresh()->getRawOriginal('initial_dispatch_not_before_utc'))->toBe($this->instant->addSeconds(110)->format('Y-m-d H:i:s'));
    app()->call([new ExternalBackupStartObservationJob($this->rule->id, $minute->format('Y-m-d H:i:s')), 'handle']);
    $observed = $run->fresh()->getRawOriginal();
    $recovery->reconcile();
    expect($run->fresh()->getRawOriginal())->toBe($observed);
    Queue::assertPushed(ExternalBackupStartObservationJob::class, 2);
    Queue::assertPushed(ExternalBackupFollowUpObservationJob::class, 1);
});

test('strict recovery skips inactive future expired and observed rows', function () {
    $minute = $this->instant->startOfMinute();
    $recovery = app(ExternalBackupInitialDispatch::class);
    $run = ExternalBackupCheckRun::create([
        'rule_id' => $this->rule->id,
        'device_id' => $this->device->id,
        'scheduled_at_utc' => $minute->format('Y-m-d H:i:s'),
        'deadline_at_utc' => $minute->addSeconds(120)->format('Y-m-d H:i:s'),
    ]);
    $this->task->update(['is_paused' => 1]);
    $recovery->reconcile();
    $this->task->update(['is_paused' => 0]);
    $this->rule->update(['enabled' => false]);
    $recovery->reconcile();
    $this->rule->update(['enabled' => true]);
    $this->rule->activated_at_utc = $minute->addMinute()->format('Y-m-d H:i:s');
    $this->rule->save();
    $recovery->reconcile();
    $this->rule->activated_at_utc = null;
    $this->rule->save();
    CarbonImmutable::setTestNow($minute->subSecond());
    $recovery->reconcile();
    CarbonImmutable::setTestNow($minute->addSeconds(120));
    $recovery->reconcile();
    expect($run->fresh()->getRawOriginal('initial_dispatch_not_before_utc'))->toBeNull();
    Queue::assertNothingPushed();
});

test('strict recovery refuses a saturated queue without reserving rows', function () {
    $minute = $this->instant->startOfMinute();
    $run = ExternalBackupCheckRun::create([
        'rule_id' => $this->rule->id,
        'device_id' => $this->device->id,
        'scheduled_at_utc' => $minute->format('Y-m-d H:i:s'),
        'deadline_at_utc' => $minute->addSeconds(120)->format('Y-m-d H:i:s'),
    ]);
    Queue::shouldReceive('connection')->once()->with('redis_external_backups')->andReturnSelf();
    Queue::shouldReceive('size')->once()->with('ExternalBackupChecks')->andReturn(100);
    Bus::shouldReceive('dispatch')->never();
    app(ExternalBackupInitialDispatch::class)->reconcile();
    expect($run->fresh()->getRawOriginal('initial_dispatch_not_before_utc'))->toBeNull();
});

test('strict initial baseline survives failure publishing its delayed follow-up', function () {
    $file = $this->inbox . '/synthetic_durable.cfg';
    file_put_contents($file, 'SYNTHETIC-CONTENTS');
    touch($file, $this->instant->getTimestamp());
    Bus::shouldReceive('dispatch')->once()->with(Mockery::on(
        fn ($job) => $job instanceof ExternalBackupFollowUpObservationJob
    ))->andThrow(new RuntimeException('synthetic transport unavailable'));

    $start = new ExternalBackupStartObservationJob($this->rule->id, f02RunStartInstant($this->instant));
    expect(fn () => app()->call([$start, 'handle']))->toThrow(RuntimeException::class, 'F02 follow-up queue dispatch failed after generation reservation.');
    $run = ExternalBackupCheckRun::where('rule_id', $this->rule->id)->sole();
    expect($run->status)->toBe('pending');
    expect($run->getRawOriginal('last_observed_at_utc'))->toBe($this->instant->format('Y-m-d H:i:s'));
    expect($run->stability_baseline['observed_at'])->toBe($this->instant->getTimestamp());
    expect($run->stability_baseline['scan']['files'][0]['filename'])->toBe('synthetic_durable.cfg');
    expect($run->getRawOriginal('followup_dispatch_not_before_utc'))->toBe($this->instant->addSeconds(57)->format('Y-m-d H:i:s'));
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('strict follow-up uses SQL evidence and ignores stale and altered queue payloads', function () {
    $start = new ExternalBackupStartObservationJob($this->rule->id, f02RunStartInstant($this->instant));
    app()->call([$start, 'handle']);
    $run = ExternalBackupCheckRun::where('rule_id', $this->rule->id)->sole();
    $snapshot = $run->getRawOriginal();
    $instant = $this->instant->format('Y-m-d H:i:s');
    $altered = new ExternalBackupFollowUpObservationJob($run->id, ['untrusted' => 'not scanner metadata'], $instant);
    CarbonImmutable::setTestNow($this->instant->addSecond());
    app()->call([$altered, 'handle']);
    expect($run->fresh()->getRawOriginal())->toBe($snapshot);
    CarbonImmutable::setTestNow($this->instant->addSeconds(3));
    app()->call([$altered, 'handle']);
    $next = $run->fresh();
    expect($next->reason)->toBe('missing');
    expect($next->stability_baseline['generation'])->toBe($this->instant->addSeconds(3)->getTimestamp());
    $snapshot = $next->getRawOriginal();
    CarbonImmutable::setTestNow($this->instant->addSeconds(6));
    app()->call([$altered, 'handle']);
    expect($run->fresh()->getRawOriginal())->toBe($snapshot);
    Queue::assertPushed(ExternalBackupFollowUpObservationJob::class, 2);
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('legacy null or corrupt baseline cannot be reconstructed from a queued scan', function () {
    $start = new ExternalBackupStartObservationJob($this->rule->id, f02RunStartInstant($this->instant));
    app()->call([$start, 'handle']);
    $run = ExternalBackupCheckRun::where('rule_id', $this->rule->id)->sole();
    $valid = $run->stability_baseline;
    $job = new ExternalBackupFollowUpObservationJob($run->id, $valid['scan'], $this->instant->format('Y-m-d H:i:s'));
    CarbonImmutable::setTestNow($this->instant->addSeconds(3));
    foreach ([null, [...$valid, 'version' => 2], [...$valid, 'generation' => $valid['generation'] + 1]] as $invalid) {
        $run->stability_baseline = $invalid;
        $run->save();
        $snapshot = $run->fresh()->getRawOriginal();
        app()->call([$job, 'handle']);
        expect($run->fresh()->getRawOriginal())->toBe($snapshot);
    }
    Queue::assertPushed(ExternalBackupFollowUpObservationJob::class, 1);
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('strict follow-up recovery shares publication cooldown and preserves generation', function () {
    $this->rule->update(['deadline_seconds' => 300]);
    $start = new ExternalBackupStartObservationJob($this->rule->id, f02RunStartInstant($this->instant));
    app()->call([$start, 'handle']);
    $run = ExternalBackupCheckRun::where('rule_id', $this->rule->id)->sole();
    $snapshot = $run->getRawOriginal();
    expect($snapshot['followup_dispatch_not_before_utc'])->toBe($this->instant->addSeconds(57)->format('Y-m-d H:i:s'));
    $recovery = app(ExternalBackupFollowUpDispatch::class);
    $recovery->publish($run->id, $snapshot['last_observed_at_utc']);
    CarbonImmutable::setTestNow($this->instant->addSeconds(56));
    $recovery->reconcile();
    expect($run->fresh()->getRawOriginal())->toBe($snapshot);
    Queue::assertPushed(ExternalBackupFollowUpObservationJob::class, 1);
    CarbonImmutable::setTestNow($this->instant->addSeconds(57));
    $recovery->reconcile();
    $recovery->reconcile();
    $recovered = $run->fresh();
    expect($recovered->stability_baseline)->toEqual($run->stability_baseline);
    expect($recovered->getRawOriginal('deadline_at_utc'))->toBe($snapshot['deadline_at_utc']);
    expect($recovered->getRawOriginal('followup_dispatch_not_before_utc'))->toBe($this->instant->addSeconds(112)->format('Y-m-d H:i:s'));
    Queue::assertPushed(ExternalBackupFollowUpObservationJob::class, 2);

    $job = new ExternalBackupFollowUpObservationJob($run->id, [], $snapshot['last_observed_at_utc']);
    app()->call([$job, 'handle']);
    $next = $run->fresh();
    expect($next->stability_baseline['generation'])->toBe($this->instant->addSeconds(57)->getTimestamp());
    expect($next->getRawOriginal('followup_dispatch_not_before_utc'))->toBe($this->instant->addSeconds(114)->format('Y-m-d H:i:s'));
    $recovery->publish($run->id, $snapshot['last_observed_at_utc']);
    expect($run->fresh()->getRawOriginal())->toBe($next->getRawOriginal());
    Queue::assertPushed(ExternalBackupFollowUpObservationJob::class, 3);
});

test('strict follow-up recovery skips inactive invalid and saturated generations', function () {
    $this->rule->update(['deadline_seconds' => 300]);
    app()->call([new ExternalBackupStartObservationJob($this->rule->id, f02RunStartInstant($this->instant)), 'handle']);
    $run = ExternalBackupCheckRun::where('rule_id', $this->rule->id)->sole();
    $baseline = $run->stability_baseline;
    $lease = $run->getRawOriginal('followup_dispatch_not_before_utc');
    CarbonImmutable::setTestNow($this->instant->addSeconds(57));
    $recovery = app(ExternalBackupFollowUpDispatch::class);
    $this->task->update(['is_paused' => 1]);
    $recovery->reconcile();
    $this->task->update(['is_paused' => 0]);
    $run->stability_baseline = [...$baseline, 'version' => 2];
    $run->save();
    $recovery->reconcile();
    $run->stability_baseline = null;
    $run->save();
    $recovery->reconcile();
    $run->stability_baseline = $baseline;
    $run->save();
    Queue::assertPushed(ExternalBackupFollowUpObservationJob::class, 1);
    Queue::shouldReceive('connection')->once()->with('redis_external_backups')->andReturnSelf();
    Queue::shouldReceive('size')->once()->with('ExternalBackupChecks')->andReturn(100);
    Bus::shouldReceive('dispatch')->never();
    $recovery->reconcile();
    expect($run->fresh()->getRawOriginal('followup_dispatch_not_before_utc'))->toBe($lease);
});

test('strict initial worker arriving after original deadline does not scan or publish follow-up', function () {
    $scheduled = $this->instant->startOfMinute()->subMinutes(3);
    $run = app(ExternalBackupOccurrenceClaimService::class)->claim($this->rule->id, $scheduled);
    file_put_contents($this->inbox . '/synthetic_late.cfg', 'SYNTHETIC-CONTENTS');
    $job = new ExternalBackupStartObservationJob($this->rule->id, $scheduled->format('Y-m-d H:i:s'));
    app()->call([$job, 'handle']);
    $saved = $run->fresh();
    expect($saved->status)->toBe('failed');
    expect($saved->reason)->toBe('observation_missed_deadline');
    expect($saved->getRawOriginal('first_observed_at_utc'))->toBeNull();
    expect($saved->getRawOriginal('last_observed_at_utc'))->toBeNull();
    expect($saved->matched_filename)->toBeNull();
    expect($saved->getRawOriginal('deadline_at_utc'))->toBe($scheduled->addSeconds(120)->format('Y-m-d H:i:s'));
    expect($saved->receipt()->exists())->toBeFalse();
    Queue::assertNothingPushed();
    app()->call([$job, 'handle']);
    expect($run->fresh()->getRawOriginal())->toBe($saved->getRawOriginal());
});
