<?php

use App\Models\Device;
use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupFileReceipt;
use App\Models\ExternalBackupRule;
use App\Models\Task;
use App\Services\ExternalBackups\ExternalBackupOccurrenceClaimService;
use App\Services\ExternalBackups\ExternalBackupRunStateService;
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
        'enabled' => true,
    ]);

    $this->scheduled = CarbonImmutable::parse('2026-11-22 15:00:00', 'UTC');
    $this->deadline = $this->scheduled->addHour();
    $this->first = $this->scheduled->addMinutes(5);
    $this->second = $this->first->addMinutes(2);
    $this->run = (new ExternalBackupOccurrenceClaimService)->claim($this->rule->id, $this->scheduled);
    $this->service = new ExternalBackupRunStateService;
});

afterEach(function () {
    $this->rollBackTransaction();
});

test('pending observations preserve the first UTC instant and advance the last', function () {
    $first = $this->service->recordPending($this->run->id, $this->first, 'missing');
    $second = $this->service->recordPending($this->run->id, $this->second, 'unstable', 'synthetic_01.cfg');

    expect($second->status)->toBe('pending');
    expect($second->reason)->toBe('unstable');
    expect($second->matched_filename)->toBe('synthetic_01.cfg');
    expect($second->getRawOriginal('first_observed_at_utc'))->toBe('2026-11-22 15:05:00');
    expect($second->getRawOriginal('last_observed_at_utc'))->toBe('2026-11-22 15:07:00');
    expect($first->id)->toBe($second->id);
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('replaying an identical pending observation is idempotent', function () {
    $first = $this->service->recordPending($this->run->id, $this->first, 'stale', 'synthetic_old.cfg');
    $updatedAt = $first->getRawOriginal('updated_at');
    $replay = $this->service->recordPending($this->run->id, $this->first, 'stale', 'synthetic_old.cfg');

    expect($replay->id)->toBe($first->id);
    expect($replay->getRawOriginal('updated_at'))->toBe($updatedAt);
    expect(ExternalBackupCheckRun::count())->toBe(1);
});

test('timezone-offset observations normalize to the same UTC instant', function () {
    $romeTime = CarbonImmutable::parse('2026-11-22 16:05:00', 'Europe/Rome');
    $result = $this->service->recordPending($this->run->id, $romeTime, 'missing');

    expect($result->getRawOriginal('first_observed_at_utc'))->toBe('2026-11-22 15:05:00');
});

test('out-of-order observations and contradictory same-second retries fail closed', function () {
    $this->service->recordPending($this->run->id, $this->second, 'unstable', 'synthetic.cfg');

    expect(fn () => $this->service->recordPending($this->run->id, $this->first, 'missing'))->toThrow(DomainException::class);
    expect(fn () => $this->service->recordPending($this->run->id, $this->second, 'missing'))->toThrow(DomainException::class);
    expect(fn () => $this->service->recordPending($this->run->id, $this->second, 'unstable', 'different.cfg'))->toThrow(DomainException::class);
    expect($this->run->fresh()->reason)->toBe('unstable');
});

test('an observation cannot precede the scheduled window', function () {
    expect(fn () => $this->service->recordPending($this->run->id, $this->scheduled->subSecond(), 'missing'))->toThrow(DomainException::class);
    expect($this->run->fresh()->first_observed_at_utc)->toBeNull();
});

test('a pending observation cannot occur at or after its deadline', function () {
    expect(fn () => $this->service->recordPending($this->run->id, $this->deadline, 'missing'))->toThrow(DomainException::class);
    expect(fn () => $this->service->recordPending($this->run->id, $this->deadline->addSecond(), 'unstable'))->toThrow(DomainException::class);
    expect($this->run->fresh()->status)->toBe('pending');
});

test('expiration is forbidden before the deadline', function () {
    expect(fn () => $this->service->expire($this->run->id, $this->second, 'missing'))->toThrow(DomainException::class);
    expect($this->run->fresh()->status)->toBe('pending');
});

test('expiration at the deadline records terminal failure without receipt', function () {
    $this->service->recordPending($this->run->id, $this->first, 'stale', 'old.cfg');
    $terminal = $this->service->expire($this->run->id, $this->deadline, 'stale', 'old.cfg');

    expect($terminal->status)->toBe('failed');
    expect($terminal->reason)->toBe('stale');
    expect($terminal->getRawOriginal('first_observed_at_utc'))->toBe('2026-11-22 15:05:00');
    expect($terminal->getRawOriginal('last_observed_at_utc'))->toBe('2026-11-22 16:00:00');
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('expiration without a previous observation preserves null timestamps and clears dispatch lease', function () {
    $this->run->initial_dispatch_not_before_utc = $this->deadline->addMinute()->format('Y-m-d H:i:s');
    $this->run->save();
    $terminal = $this->service->expire($this->run->id, $this->deadline);

    expect($terminal->status)->toBe('failed');
    expect($terminal->reason)->toBe('observation_missed_deadline');
    expect($terminal->getRawOriginal('first_observed_at_utc'))->toBeNull();
    expect($terminal->getRawOriginal('last_observed_at_utc'))->toBeNull();
    expect($terminal->matched_filename)->toBeNull();
    expect($terminal->stability_baseline)->toBeNull();
    expect($terminal->getRawOriginal('initial_dispatch_not_before_utc'))->toBeNull();
    expect($terminal->getRawOriginal('followup_dispatch_not_before_utc'))->toBeNull();
    expect($terminal->getRawOriginal('deadline_at_utc'))->toBe($this->deadline->format('Y-m-d H:i:s'));
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('terminal retries cannot overwrite the original failure or observation times', function () {
    $terminal = $this->service->expire($this->run->id, $this->deadline, 'missing');
    $updatedAt = $terminal->getRawOriginal('updated_at');

    $replay = $this->service->expire($this->run->id, $this->deadline->addHour(), 'unsafe_file', 'replacement.cfg');

    expect($replay->id)->toBe($terminal->id);
    expect($replay->reason)->toBe('observation_missed_deadline');
    expect($replay->matched_filename)->toBeNull();
    expect($replay->getRawOriginal('last_observed_at_utc'))->toBeNull();
    expect($replay->getRawOriginal('updated_at'))->toBe($updatedAt);
});

test('terminal failure can never return to pending', function () {
    $this->service->expire($this->run->id, $this->deadline);

    expect(fn () => $this->service->recordPending($this->run->id, $this->deadline->addHour(), 'missing'))->toThrow(DomainException::class);
    expect($this->run->fresh()->status)->toBe('failed');
});

test('unknown success-like reasons and premature deadline markers are forbidden', function () {
    foreach (['success', 'verified', 'receipt_claimed', 'arbitrary_reason', ''] as $reason) {
        expect(fn () => $this->service->recordPending($this->run->id, $this->first, $reason))->toThrow(InvalidArgumentException::class);
        expect(fn () => $this->service->expire($this->run->id, $this->deadline, $reason))->toThrow(InvalidArgumentException::class);
    }

    expect(fn () => $this->service->recordPending($this->run->id, $this->first, 'deadline_elapsed'))->toThrow(InvalidArgumentException::class);
});

test('invalid basenames never enter the run ledger', function () {
    foreach (['../outside.cfg', 'nested/backup.cfg', 'nested\backup.cfg', '.', '..', '', "name\n.cfg", "bad_\xFF.cfg", str_repeat('a', 256)] as $filename) {
        expect(fn () => $this->service->recordPending($this->run->id, $this->first, 'unstable', $filename))->toThrow(InvalidArgumentException::class);
    }

    expect($this->run->fresh()->matched_filename)->toBeNull();
});

test('invalid run identifiers and subsecond instants are rejected', function () {
    expect(fn () => $this->service->recordPending(0, $this->first, 'missing'))->toThrow(InvalidArgumentException::class);
    expect(fn () => $this->service->recordPending(PHP_INT_MAX, $this->first, 'missing'))->toThrow(ModelNotFoundException::class);
    expect(fn () => $this->service->recordPending($this->run->id, $this->first->addMicrosecond(), 'missing'))->toThrow(InvalidArgumentException::class);
});

test('an unexpected run status refuses metadata transitions', function () {
    $this->run->update(['status' => 'success']);

    expect(fn () => $this->service->recordPending($this->run->id, $this->first, 'missing'))->toThrow(DomainException::class);
    expect(fn () => $this->service->expire($this->run->id, $this->deadline))->toThrow(DomainException::class);
    expect($this->run->fresh()->status)->toBe('success'); // Existing corruption is not modified by this service.
});

test('a receipt present on an occurrence blocks all metadata transitions', function () {
    ExternalBackupFileReceipt::create([
        'check_run_id' => $this->run->id,
        'device_id' => $this->device->id,
        'verified_file_token' => str_repeat('f', 64),
        'accepted_at_utc' => '2026-11-22 15:05:00',
    ]);

    expect(fn () => $this->service->recordPending($this->run->id, $this->first, 'missing'))->toThrow(DomainException::class);
    expect(fn () => $this->service->expire($this->run->id, $this->deadline))->toThrow(DomainException::class);
});

test('two devices retain independent failure timelines and no file receipts', function () {
    $device2 = Device::factory()->create();
    $rule2 = ExternalBackupRule::create([
        'task_id' => $this->task->id,
        'device_id' => $device2->id,
        'pattern_mode' => 'glob',
        'filename_pattern' => 'synthetic_*.cfg',
        'enabled' => true,
    ]);
    $run2 = (new ExternalBackupOccurrenceClaimService)->claim($rule2->id, $this->scheduled);

    $this->service->recordPending($this->run->id, $this->first, 'stale', 'one.cfg');
    $this->service->expire($run2->id, $this->deadline, 'missing');

    expect($this->run->fresh()->status)->toBe('pending');
    expect($run2->fresh()->status)->toBe('failed');
    expect($this->run->fresh()->reason)->toBe('stale');
    expect($run2->fresh()->reason)->toBe('observation_missed_deadline');
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('only the first initial observation may create a follow-up baseline', function () {
    $first = $this->service->recordInitialPending($this->run->id, $this->first, 'unstable', 'first.cfg');
    $snapshot = $first->getRawOriginal();
    expect(fn () => $this->service->recordInitialPending($this->run->id, $this->first, 'unstable', 'first.cfg'))->toThrow(DomainException::class);
    expect(fn () => $this->service->recordInitialPending($this->run->id, $this->second, 'missing'))->toThrow(DomainException::class);
    expect($this->run->fresh()->getRawOriginal())->toBe($snapshot);
    expect($this->service->recordPending($this->run->id, $this->second, 'missing')->reason)->toBe('missing');
});

test('strict baseline is bounded private and committed with the observation', function () {
    $file = ['filename' => 'new.cfg', 'size' => 20, 'mtime' => 100, 'ctime' => 101, 'device' => 1, 'inode' => 2];
    $old = [...$file, 'filename' => 'old.cfg', 'mtime' => 99];
    $scan = ['directory_present' => true, 'scanned_entries' => 2, 'files' => [$old, [...$file, 'private_path' => '/synthetic/private.cfg']], 'content' => 'synthetic private'];
    $run = $this->service->recordInitialPending($this->run->id, $this->first, 'unstable', 'new.cfg', $scan)->fresh();
    $baseline = $run->stability_baseline;
    expect($baseline['version'])->toBe(1);
    expect($baseline['generation'])->toBe($this->first->getTimestamp());
    expect($baseline['observed_at'])->toBe($this->first->getTimestamp());
    expect($baseline['scan']['files'])->toHaveCount(1);
    expect($baseline['scan']['files'][0])->toEqual($file);
    expect($baseline['scan'])->not->toHaveKey('content');
    expect($run->toArray())->not->toHaveKey('stability_baseline');
    expect($run->getRawOriginal('last_observed_at_utc'))->toBe($this->first->format('Y-m-d H:i:s'));

    $next = ['directory_present' => true, 'scanned_entries' => 1, 'files' => [[...$file, 'size' => 40]]];
    $updated = $this->service->recordContinuingPending($run->id, $this->second, 'unstable', 'new.cfg', $next)->fresh();
    expect($updated->stability_baseline['generation'])->toBe($this->second->getTimestamp());
    expect($updated->stability_baseline['scan']['files'][0]['size'])->toBe(40);
    $snapshot = $updated->getRawOriginal();
    $this->service->recordContinuingPending($run->id, $this->second, 'unstable', 'new.cfg', $next);
    expect($run->fresh()->getRawOriginal())->toBe($snapshot);
    expect(fn () => $this->service->recordContinuingPending($run->id, $this->second, 'unstable', 'new.cfg', $scan))->toThrow(DomainException::class);
    expect(fn () => $this->service->recordContinuingPending($run->id, $this->first, 'unstable', 'new.cfg', $scan))->toThrow(DomainException::class);
    expect($run->fresh()->getRawOriginal())->toBe($snapshot);
    expect($this->service->expire($run->id, $this->deadline)->stability_baseline)->toBeNull();
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('invalid baseline cannot partially update a strict occurrence', function () {
    $snapshot = $this->run->fresh()->getRawOriginal();
    $scan = ['directory_present' => false, 'scanned_entries' => 10001, 'files' => []];
    expect(fn () => $this->service->recordInitialPending($this->run->id, $this->first, 'missing', null, $scan))->toThrow(InvalidArgumentException::class);
    expect($this->run->fresh()->getRawOriginal())->toBe($snapshot);
    $scan = ['directory_present' => true, 'scanned_entries' => 1, 'files' => [['filename' => '../unsafe.cfg']]];
    expect(fn () => $this->service->recordInitialPending($this->run->id, $this->first, 'unstable', null, $scan))->toThrow(InvalidArgumentException::class);
    expect($this->run->fresh()->getRawOriginal())->toBe($snapshot);
});

test('non-continuing observation clears baseline and legacy metadata does not invent one', function () {
    expect($this->service->recordPending($this->run->id, $this->first, 'missing')->stability_baseline)->toBeNull();
    $scan = ['directory_present' => false, 'scanned_entries' => 0, 'files' => []];
    expect($this->service->recordContinuingPending($this->run->id, $this->second, 'missing', null, $scan)->stability_baseline)->not->toBeNull();
    expect($this->service->recordPending($this->run->id, $this->second->addSecond(), 'requires_safe_open', 'synthetic.cfg')->stability_baseline)->toBeNull();
});

test('strict follow-up generation is fenced again inside the SQL transition', function () {
    $scan = ['directory_present' => false, 'scanned_entries' => 0, 'files' => []];
    $initial = $this->service->recordInitialPending($this->run->id, $this->first, 'missing', null, $scan);
    $generation = $initial->stability_baseline['generation'];
    $next = $this->service->advanceFollowUp($initial->id, $generation, $this->second, 'missing', null, $scan);
    $snapshot = $next->getRawOriginal();
    expect(fn () => $this->service->advanceFollowUp($initial->id, $generation, $this->second->addSecond(), 'access', null, $scan))->toThrow(DomainException::class);
    expect(fn () => $this->service->advanceFollowUp($initial->id, $generation, $this->deadline, 'deadline_elapsed', null, terminal: true))->toThrow(DomainException::class);
    expect($initial->fresh()->getRawOriginal())->toBe($snapshot);
});

test('unobserved expiry refuses inconsistent partial observation or stale evidence without writes', function () {
    foreach ([
        ['first_observed_at_utc' => $this->first->format('Y-m-d H:i:s')],
        ['last_observed_at_utc' => $this->first->format('Y-m-d H:i:s')],
        ['reason' => 'missing'],
        ['matched_filename' => 'synthetic.cfg'],
    ] as $invalid) {
        $this->run->update(array_replace([
            'first_observed_at_utc' => null, 'last_observed_at_utc' => null,
            'reason' => null, 'matched_filename' => null,
        ], $invalid));
        $snapshot = $this->run->fresh()->getRawOriginal();
        expect(fn () => $this->service->expire($this->run->id, $this->deadline))->toThrow(DomainException::class);
        expect($this->run->fresh()->getRawOriginal())->toBe($snapshot);
    }
});
