<?php

use App\Models\Device;
use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupFileReceipt;
use App\Models\ExternalBackupRule;
use App\Models\Task;
use App\Services\ExternalBackups\ExternalBackupDeliveryAdmission;
use App\Services\ExternalBackups\ExternalBackupOccurrenceClaimService;
use App\Services\ExternalBackups\ExternalBackupReceiptAcceptanceService;
use App\Services\ExternalBackups\ExternalBackupReceiptTokenFactory;
use App\Services\ExternalBackups\ExternalBackupRunStateService;
use Carbon\CarbonImmutable;
use Illuminate\Database\Events\QueryExecuted;
use Illuminate\Support\Facades\DB;

beforeEach(function () {
    $this->beginTransaction();
    $this->device = Device::factory()->create();
    $this->task = Task::factory()->create([
        'task_command' => 'rconfig:check-external-backup',
        'is_paused' => 0,
    ]);
    $this->rule = ExternalBackupRule::query()->create([
        'task_id' => $this->task->id,
        'device_id' => $this->device->id,
        'pattern_mode' => 'glob',
        'filename_pattern' => 'backup_*.cfg',
        'quiet_seconds' => 2,
        'deadline_seconds' => 120,
        'enabled' => true,
    ]);
    $this->scheduled = CarbonImmutable::parse('2026-11-23 14:00:00', 'UTC');
    $this->evidence = [
        'state' => 'descriptor_checked_only',
        'sha256' => str_repeat('a', 64),
        'size' => 24,
        'device' => 12345,
        'inode' => 67890,
        'mtime' => $this->scheduled->getTimestamp() + 8,
        'ctime' => $this->scheduled->getTimestamp() + 8,
        'mtime_ns' => 123456789,
        'ctime_ns' => 789123456,
    ];
    config()->set('external-backups.receipt_acceptance_enabled', true);
    config()->set('external-backups.finalization_approved', true);
    config()->set('external-backups.receipt_hmac_key', 'base64:' . base64_encode(str_repeat('T', 32)));
    $this->acceptance = new ExternalBackupReceiptAcceptanceService(new ExternalBackupReceiptTokenFactory);
    $this->states = new ExternalBackupRunStateService;
    $this->claimer = new ExternalBackupOccurrenceClaimService;
});

afterEach(function () {
    CarbonImmutable::setTestNow();
    config()->set('external-backups.receipt_acceptance_enabled', false);
    config()->set('external-backups.finalization_approved', false);
    config()->set('external-backups.receipt_hmac_key', '');
    config()->set('external-backups.trusted_delivery_required', false);
    $this->rollBackTransaction();
});

function f02SyntheticCandidate(
    ExternalBackupOccurrenceClaimService $claimer,
    ExternalBackupRunStateService $states,
    int $ruleId,
    CarbonImmutable $scheduled
): ExternalBackupCheckRun {
    $run = $claimer->claim($ruleId, $scheduled);
    $states->recordPending($run->id, $scheduled->addSeconds(10), 'unstable', 'backup_20261123.cfg');
    $states->recordPending($run->id, $scheduled->addSeconds(13), 'requires_safe_open', 'backup_20261123.cfg');

    CarbonImmutable::setTestNow($scheduled->addSeconds(14));

    return $run->fresh();
}

test('F02 commits receipt and SUCCESS atomically and identical replays are idempotent', function () {
    $run = f02SyntheticCandidate($this->claimer, $this->states, $this->rule->id, $this->scheduled);
    $when = $this->scheduled->addSeconds(14);
    $success = $this->acceptance->accept($run->id, $when, 'backup_20261123.cfg', $this->evidence);

    expect($success->status)->toBe('success');
    expect($success->reason)->toBe('verified_file_receipt');
    expect(ExternalBackupFileReceipt::count())->toBe(1);
    expect($success->receipt)->not->toBeNull();

    $originalUpdatedAt = $success->getRawOriginal('updated_at');
    $repeat = $this->acceptance->accept($run->id, $when->addSecond(), 'backup_20261123.cfg', $this->evidence);
    expect($repeat->id)->toBe($run->id);
    expect($repeat->getRawOriginal('updated_at'))->toBe($originalUpdatedAt);
    expect(ExternalBackupFileReceipt::count())->toBe(1);
});

test('F02 same file cannot satisfy two distinct scheduled occurrences', function () {
    $first = f02SyntheticCandidate($this->claimer, $this->states, $this->rule->id, $this->scheduled);
    $this->acceptance->accept($first->id, $this->scheduled->addSeconds(14), 'backup_20261123.cfg', $this->evidence);

    $secondTime = $this->scheduled->addMinute();
    $second = f02SyntheticCandidate($this->claimer, $this->states, $this->rule->id, $secondTime);

    expect(fn () => $this->acceptance->accept(
        $second->id, $secondTime->addSeconds(14), 'backup_20261123.cfg', $this->evidence
    ))->toThrow(DomainException::class, 'already consumed');

    expect($second->fresh()->status)->toBe('pending');
    expect(ExternalBackupFileReceipt::count())->toBe(1);
});

test('F02 receipt remains disabled unless explicitly enabled', function () {
    $run = f02SyntheticCandidate($this->claimer, $this->states, $this->rule->id, $this->scheduled);
    config()->set('external-backups.receipt_acceptance_enabled', false);

    expect(fn () => $this->acceptance->accept(
        $run->id, $this->scheduled->addSeconds(14), 'backup_20261123.cfg', $this->evidence
    ))->toThrow(DomainException::class, 'disabled');

    expect($run->fresh()->status)->toBe('pending');
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('F02 requires explicit boolean finalization approval at receipt acceptance', function () {
    $run = f02SyntheticCandidate($this->claimer, $this->states, $this->rule->id, $this->scheduled);
    $before = $run->getRawOriginal();
    foreach ([false, null, 'true', 1] as $approval) {
        config()->set('external-backups.finalization_approved', $approval);
        expect(fn () => $this->acceptance->accept(
            $run->id, $this->scheduled->addSeconds(14), 'backup_20261123.cfg', $this->evidence
        ))->toThrow(DomainException::class, 'finalization is not approved');
        expect($run->fresh()->getRawOriginal())->toBe($before);
        expect(ExternalBackupFileReceipt::count())->toBe(0);
    }
});

test('F02 withdrawal of finalization approval does not rewrite an existing receipt or SUCCESS', function () {
    $run = f02SyntheticCandidate($this->claimer, $this->states, $this->rule->id, $this->scheduled);
    $when = $this->scheduled->addSeconds(14);
    $success = $this->acceptance->accept($run->id, $when, 'backup_20261123.cfg', $this->evidence);
    $before = $success->getRawOriginal();
    $receipt = $success->receipt()->firstOrFail()->getRawOriginal();
    config()->set('external-backups.finalization_approved', false);

    expect(fn () => $this->acceptance->accept(
        $run->id, $when->addSecond(), 'backup_20261123.cfg', $this->evidence
    ))->toThrow(DomainException::class, 'finalization is not approved');
    expect($run->fresh()->getRawOriginal())->toBe($before);
    expect($run->receipt()->firstOrFail()->getRawOriginal())->toBe($receipt);
    expect(ExternalBackupFileReceipt::count())->toBe(1);
});

test('F02 cannot accept a failed, early, unobserved or expired occurrence', function () {
    $pending = $this->claimer->claim($this->rule->id, $this->scheduled);
    expect(fn () => $this->acceptance->accept(
        $pending->id, $this->scheduled->addSecond(), 'backup_20261123.cfg', $this->evidence
    ))->toThrow(DomainException::class);

    $this->states->recordPending($pending->id, $this->scheduled->addSeconds(10), 'unstable', 'backup_20261123.cfg');
    expect(fn () => $this->acceptance->accept(
        $pending->id, $this->scheduled->addSeconds(11), 'backup_20261123.cfg', $this->evidence
    ))->toThrow(DomainException::class);

    $this->states->expire($pending->id, $this->scheduled->addSeconds(120), 'missing');
    expect(fn () => $this->acceptance->accept(
        $pending->id, $this->scheduled->addSeconds(121), 'backup_20261123.cfg', $this->evidence
    ))->toThrow(DomainException::class);

    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('F02 token is stable for one file but changes for device, name or actual arrival', function () {
    $factory = new ExternalBackupReceiptTokenFactory;
    $token = $factory->fromDescriptorEvidence($this->device->id, 'backup_20261123.cfg', $this->evidence);

    expect(strlen($token))->toBe(64);
    expect($factory->fromDescriptorEvidence($this->device->id, 'backup_20261123.cfg', $this->evidence))->toBe($token);
    expect($factory->fromDescriptorEvidence($this->device->id + 1, 'backup_20261123.cfg', $this->evidence))->not->toBe($token);
    expect($factory->fromDescriptorEvidence($this->device->id, 'backup_20261124.cfg', $this->evidence))->not->toBe($token);

    $modified = $this->evidence;
    $modified['ctime_ns'] += 1;
    expect($factory->fromDescriptorEvidence($this->device->id, 'backup_20261123.cfg', $modified))->not->toBe($token);

    $modified['ctime_ns'] -= 1;
    $modified['sha256'] = str_repeat('b', 64);
    expect($factory->fromDescriptorEvidence($this->device->id, 'backup_20261123.cfg', $modified))->not->toBe($token);
});

test('F02 receipt rejects missing key, malformed identity or traversal', function () {
    $run = f02SyntheticCandidate($this->claimer, $this->states, $this->rule->id, $this->scheduled);
    config()->set('external-backups.receipt_hmac_key', '');

    expect(fn () => $this->acceptance->accept(
        $run->id, $this->scheduled->addSeconds(14), 'backup_20261123.cfg', $this->evidence
    ))->toThrow(RuntimeException::class, 'key');

    config()->set('external-backups.receipt_hmac_key', 'base64:' . base64_encode(str_repeat('T', 32)));
    expect(fn () => $this->acceptance->accept(
        $run->id, $this->scheduled->addSeconds(14), '../backup.cfg', $this->evidence
    ))->toThrow(InvalidArgumentException::class);

    $malformed = $this->evidence;
    $malformed['state'] = 'unverified';

    expect(fn () => $this->acceptance->accept(
        $run->id, $this->scheduled->addSeconds(14), 'backup_20261123.cfg', $malformed
    ))->toThrow(InvalidArgumentException::class);

    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('F02 stale descriptor evidence cannot satisfy a new occurrence', function () {
    $scheduled = $this->scheduled->addHour();
    $run = f02SyntheticCandidate($this->claimer, $this->states, $this->rule->id, $scheduled);

    expect(fn () => $this->acceptance->accept(
        $run->id, $scheduled->addSeconds(14), 'backup_20261123.cfg', $this->evidence
    ))->toThrow(DomainException::class, 'not fresh');

    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('F02 pause prevents accepting an otherwise eligible candidate', function () {
    $run = f02SyntheticCandidate($this->claimer, $this->states, $this->rule->id, $this->scheduled);
    $this->task->update(['is_paused' => 1]);

    expect(fn () => $this->acceptance->accept(
        $run->id, $this->scheduled->addSeconds(14), 'backup_20261123.cfg', $this->evidence
    ))->toThrow(DomainException::class);

    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('F02 receipt transaction fences elapsed time at real SQL boundaries', function (string $boundary, int $offset, bool $allowed) {
    $run = f02SyntheticCandidate($this->claimer, $this->states, $this->rule->id, $this->scheduled);
    $requested = $this->scheduled->addSeconds(14);
    $changedAt = $this->scheduled->addSeconds(120 + $offset);
    $before = $run->getRawOriginal();
    $connection = DB::connection();
    $originalDispatcher = $connection->getEventDispatcher();
    expect($originalDispatcher)->not->toBeNull();
    $dispatcher = clone $originalDispatcher;
    $hit = false;
    $dispatcher->listen(QueryExecuted::class, static function (QueryExecuted $event) use ($boundary, $changedAt, &$hit): void {
        $sql = strtolower($event->sql);
        $matches = match ($boundary) {
            'lock' => str_contains($sql, 'external_backup_check_runs') && str_contains($sql, 'for update'),
            'insert' => str_contains($sql, 'insert into') && str_contains($sql, 'external_backup_file_receipts'),
            'update' => str_contains($sql, 'update ') && str_contains($sql, 'external_backup_check_runs'),
        };
        if (! $hit && $matches) {
            $hit = true;
            CarbonImmutable::setTestNow($changedAt);
        }
    });
    $connection->setEventDispatcher($dispatcher);
    try {
        if ($allowed) {
            $saved = $this->acceptance->accept($run->id, $requested, 'backup_20261123.cfg', $this->evidence);
            expect($saved->status)->toBe('success');
            expect($saved->getRawOriginal('last_observed_at_utc'))->toBe($changedAt->format('Y-m-d H:i:s'));
            expect($saved->receipt()->firstOrFail()->getRawOriginal('accepted_at_utc'))->toBe($changedAt->format('Y-m-d H:i:s'));
        } else {
            expect(fn () => $this->acceptance->accept(
                $run->id, $requested, 'backup_20261123.cfg', $this->evidence
            ))->toThrow(DomainException::class, 'receipt transaction is outside');
        }
        expect($hit)->toBeTrue();
    } finally {
        $connection->setEventDispatcher($originalDispatcher);
    }

    expect(ExternalBackupFileReceipt::count())->toBe($allowed ? 1 : 0);
    if (! $allowed) {
        expect($run->fresh()->getRawOriginal())->toBe($before);
    }
})->with([
    'lock returns just before deadline' => ['lock', -1, true],
    'lock returns at deadline' => ['lock', 0, false],
    'lock returns after deadline' => ['lock', 1, false],
    'clock moves backwards after lock' => ['lock', -107, false],
    'receipt insert crosses deadline' => ['insert', 0, false],
    'run update crosses deadline' => ['update', 1, false],
]);

test('F02 matching terminal replay remains immutable after the transaction deadline', function () {
    $run = f02SyntheticCandidate($this->claimer, $this->states, $this->rule->id, $this->scheduled);
    $saved = $this->acceptance->accept($run->id, $this->scheduled->addSeconds(14), 'backup_20261123.cfg', $this->evidence);
    $before = $saved->getRawOriginal();
    $receipt = $saved->receipt()->firstOrFail()->getRawOriginal();
    $late = $this->scheduled->addSeconds(121);
    CarbonImmutable::setTestNow($late);

    $repeat = $this->acceptance->accept($run->id, $late, 'backup_20261123.cfg', $this->evidence);
    expect($repeat->getRawOriginal())->toBe($before);
    expect($repeat->receipt()->firstOrFail()->getRawOriginal())->toBe($receipt);
    expect(ExternalBackupFileReceipt::count())->toBe(1);
});

test('F02 receipt lifecycle preserves UTC through the spring gap and autumn fold', function (string $timezone, array $instants) {
    $previousTimezone = date_default_timezone_get();
    $previousAppTimezone = config('app.timezone');
    date_default_timezone_set($timezone);
    config(['app.timezone' => $timezone]);
    try {
        $ids = [];
        foreach ($instants as $index => $value) {
            $scheduled = CarbonImmutable::parse($value, 'UTC');
            $run = f02SyntheticCandidate($this->claimer, $this->states, $this->rule->id, $scheduled);
            $ids[] = $run->id;
            $evidence = $this->evidence;
            $evidence['mtime'] = $scheduled->getTimestamp() + 8;
            $evidence['ctime'] = $scheduled->getTimestamp() + 8;
            $evidence['inode'] += $index;
            $when = $scheduled->addSeconds(14);
            $saved = $this->acceptance->accept($run->id, $when, 'backup_20261123.cfg', $evidence)->fresh();
            $receipt = $saved->receipt()->firstOrFail();
            expect($saved->status)->toBe('success');
            foreach ([
                'scheduled_at_utc' => $scheduled,
                'deadline_at_utc' => $scheduled->addSeconds(120),
                'first_observed_at_utc' => $scheduled->addSeconds(10),
                'last_observed_at_utc' => $when,
            ] as $key => $expected) {
                expect($saved->getRawOriginal($key))->toBe($expected->format('Y-m-d H:i:s'));
                expect($saved->{$key}->format('Y-m-d H:i:s P'))->toBe($expected->format('Y-m-d H:i:s P'));
                expect($saved->toArray()[$key])->toBe($expected->toISOString());
            }
            expect($receipt->getRawOriginal('accepted_at_utc'))->toBe($when->format('Y-m-d H:i:s'));
            expect($receipt->accepted_at_utc->format('Y-m-d H:i:s P'))->toBe($when->format('Y-m-d H:i:s P'));
            expect($receipt->toArray()['accepted_at_utc'])->toBe($when->toISOString());
            expect(array_key_exists('verified_file_token', $receipt->toArray()))->toBeFalse();

            $offset = $scheduled->setTimezone($timezone);
            expect($this->claimer->claim($this->rule->id, $offset)->id)->toBe($run->id);
            $replayed = $this->acceptance->accept($run->id, $when, 'backup_20261123.cfg', $evidence);
            expect($replayed->getRawOriginal())->toBe($saved->getRawOriginal());
            expect($replayed->receipt()->firstOrFail()->getRawOriginal())->toBe($receipt->getRawOriginal());
        }
        expect(count(array_unique($ids)))->toBe(count($instants));
        expect(ExternalBackupFileReceipt::count())->toBe(count($instants));
    } finally {
        date_default_timezone_set($previousTimezone);
        config(['app.timezone' => $previousAppTimezone]);
    }
})->with([
    'Dublin spring gap' => ['Europe/Dublin', ['2026-03-29 01:30:00']],
    'Rome spring gap' => ['Europe/Rome', ['2026-03-29 02:30:00']],
    'Rome repeated wall minute' => ['Europe/Rome', ['2026-10-25 00:30:00', '2026-10-25 01:30:00']],
]);

test('F02 UTC casts normalize offset dates and retain null observations', function () {
    $previousTimezone = date_default_timezone_get();
    date_default_timezone_set('Europe/Dublin');
    try {
        $run = $this->claimer->claim($this->rule->id, CarbonImmutable::parse('2026-03-29 01:30:00', 'UTC'));
        $run->first_observed_at_utc = CarbonImmutable::parse('2026-03-29 03:30:10+02:00');
        $run->last_observed_at_utc = null;
        $run->save();
        $saved = $run->fresh();
        expect($saved->getRawOriginal('first_observed_at_utc'))->toBe('2026-03-29 01:30:10');
        expect($saved->first_observed_at_utc->format('Y-m-d H:i:s P'))->toBe('2026-03-29 01:30:10 +00:00');
        expect($saved->getRawOriginal('last_observed_at_utc'))->toBeNull();
        expect($saved->last_observed_at_utc)->toBeNull();
    } finally {
        date_default_timezone_set($previousTimezone);
    }
});

test('strict receipt refuses a stale candidate observation generation', function () {
    $run = f02SyntheticCandidate($this->claimer, $this->states, $this->rule->id, $this->scheduled);
    $when = $this->scheduled->addSeconds(14);
    $snapshot = $run->fresh()->getRawOriginal();
    expect(fn () => $this->acceptance->accept($run->id, $when, 'backup_20261123.cfg', $this->evidence, $this->scheduled->addSeconds(12)->getTimestamp()))->toThrow(DomainException::class);
    expect($run->fresh()->getRawOriginal())->toBe($snapshot);
    expect(ExternalBackupFileReceipt::count())->toBe(0);
    $saved = $this->acceptance->accept($run->id, $when, 'backup_20261123.cfg', $this->evidence, $this->scheduled->addSeconds(13)->getTimestamp());
    expect($saved->status)->toBe('success');
    expect(ExternalBackupFileReceipt::count())->toBe(1);
});


test('F02 trusted admission is required and bound to the exact occurrence and physical descriptor', function () {
    config()->set('external-backups.trusted_delivery_required', true);
    $publisher = new ExternalBackupDeliveryAdmission(new ExternalBackupReceiptTokenFactory);
    $run = f02SyntheticCandidate($this->claimer, $this->states, $this->rule->id, $this->scheduled);
    $when = $this->scheduled->addSeconds(14);
    $filename = 'backup_20261123.cfg';
    $nonce = str_repeat('a', 32);
    $before = $run->getRawOriginal();

    expect(fn () => $this->acceptance->accept($run->id, $when, $filename, $this->evidence))
        ->toThrow(DomainException::class, 'trusted delivery admission');
    expect(fn () => $publisher->register($run->id, $this->device->id + 1, $this->rule->id, $this->scheduled, $this->scheduled->addSeconds(120), $nonce, $filename, $this->evidence))
        ->toThrow(DomainException::class, 'occurrence does not match');
    expect(fn () => $publisher->register($run->id, $this->device->id, $this->rule->id + 1, $this->scheduled, $this->scheduled->addSeconds(120), $nonce, $filename, $this->evidence))
        ->toThrow(DomainException::class, 'occurrence does not match');
    expect(fn () => $publisher->register($run->id, $this->device->id, $this->rule->id, $this->scheduled->addMinute(), $this->scheduled->addSeconds(120), $nonce, $filename, $this->evidence))
        ->toThrow(DomainException::class, 'occurrence does not match');
    expect($run->fresh()->getRawOriginal())->toBe($before);
    expect(DB::table('external_backup_delivery_admissions')->count())->toBe(0);

    $publisher->register($run->id, $this->device->id, $this->rule->id, $this->scheduled, $this->scheduled->addSeconds(120), $nonce, $filename, $this->evidence);
    $admission = DB::table('external_backup_delivery_admissions')->where('check_run_id', $run->id)->first();
    expect($admission->admission_token)->not->toBe($nonce);
    expect($admission->file_token)->not->toBe($this->evidence['sha256']);
    $publisher->register($run->id, $this->device->id, $this->rule->id, $this->scheduled, $this->scheduled->addSeconds(120), $nonce, $filename, $this->evidence);

    $copy = $this->evidence;
    $copy['inode']++;
    // A copy or changed physical identity cannot use the admitted grant.
    expect(fn () => $this->acceptance->accept($run->id, $when, $filename, $copy))
        ->toThrow(DomainException::class, 'trusted delivery admission');
    expect(fn () => $this->acceptance->accept($run->id, $when, 'backup_renamed.cfg', $this->evidence))
        ->toThrow(DomainException::class, 'trusted delivery admission');
    expect(fn () => $publisher->register($run->id, $this->device->id, $this->rule->id, $this->scheduled, $this->scheduled->addSeconds(120), $nonce, $filename, $copy))
        ->toThrow(DomainException::class, 'immutable');
    expect($run->fresh()->getRawOriginal())->toBe($before);
    expect(ExternalBackupFileReceipt::count())->toBe(0);

    // A previously admitted run stays bound even if the mode is turned off.
    config()->set('external-backups.trusted_delivery_required', false);
    expect(fn () => $this->acceptance->accept($run->id, $when, $filename, $copy))
        ->toThrow(DomainException::class, 'trusted delivery admission');
    config()->set('external-backups.trusted_delivery_required', true);

    $success = $this->acceptance->accept($run->id, $when, $filename, $this->evidence);
    expect($success->status)->toBe('success');
    expect($this->acceptance->accept($run->id, $when, $filename, $this->evidence)->getRawOriginal())->toBe($success->getRawOriginal());
    expect(DB::table('external_backup_delivery_admissions')->count())->toBe(1);
    expect(ExternalBackupFileReceipt::count())->toBe(1);
});

test('F02 reused admission is refused while identical content in a new authorized delivery is accepted', function () {
    config()->set('external-backups.trusted_delivery_required', true);
    $publisher = new ExternalBackupDeliveryAdmission(new ExternalBackupReceiptTokenFactory);
    $filename = 'backup_20261123.cfg';
    $nonce = str_repeat('b', 32);
    $first = f02SyntheticCandidate($this->claimer, $this->states, $this->rule->id, $this->scheduled);
    $publisher->register($first->id, $this->device->id, $this->rule->id, $this->scheduled, $this->scheduled->addSeconds(120), $nonce, $filename, $this->evidence);
    $this->acceptance->accept($first->id, $this->scheduled->addSeconds(14), $filename, $this->evidence);

    $next = $this->scheduled->addMinute();
    $second = f02SyntheticCandidate($this->claimer, $this->states, $this->rule->id, $next);
    $fresh = $this->evidence;
    $fresh['inode']++;
    $fresh['mtime'] += 60;
    $fresh['ctime'] += 60;
    expect(fn () => $this->acceptance->accept($second->id, $next->addSeconds(14), $filename, $fresh))
        ->toThrow(DomainException::class, 'trusted delivery admission');
    expect(fn () => $publisher->register($second->id, $this->device->id, $this->rule->id, $next, $next->addSeconds(120), $nonce, $filename, $fresh))
        ->toThrow(DomainException::class, 'already admitted');
    expect(fn () => $publisher->register($second->id, $this->device->id, $this->rule->id, $next, $next->addSeconds(120), str_repeat('c', 32), $filename, $this->evidence))
        ->toThrow(DomainException::class, 'already admitted');

    $publisher->register($second->id, $this->device->id, $this->rule->id, $next, $next->addSeconds(120), str_repeat('c', 32), $filename, $fresh);
    expect($this->acceptance->accept($second->id, $next->addSeconds(14), $filename, $fresh)->status)->toBe('success');
    expect(DB::table('external_backup_delivery_admissions')->count())->toBe(2);
    expect(ExternalBackupFileReceipt::count())->toBe(2);
});

test('F02 trusted admission rejects early or expired publication and requires explicit approval', function () {
    config()->set('external-backups.trusted_delivery_required', true);
    $publisher = new ExternalBackupDeliveryAdmission(new ExternalBackupReceiptTokenFactory);
    $run = f02SyntheticCandidate($this->claimer, $this->states, $this->rule->id, $this->scheduled);
    $register = fn () => $publisher->register($run->id, $this->device->id, $this->rule->id, $this->scheduled, $this->scheduled->addSeconds(120), str_repeat('d', 32), 'backup_20261123.cfg', $this->evidence);

    CarbonImmutable::setTestNow($this->scheduled->subSecond());
    expect($register)->toThrow(DomainException::class, 'outside an active occurrence');
    CarbonImmutable::setTestNow($this->scheduled->addSeconds(120));
    expect($register)->toThrow(DomainException::class, 'outside an active occurrence');
    CarbonImmutable::setTestNow($this->scheduled->addSeconds(14));
    config()->set('external-backups.finalization_approved', false);
    expect($register)->toThrow(DomainException::class, 'not approved');
    config()->set('external-backups.finalization_approved', true);
    config()->set('external-backups.trusted_delivery_required', false);
    expect($register)->toThrow(DomainException::class, 'not approved');
    expect(DB::table('external_backup_delivery_admissions')->count())->toBe(0);
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});
