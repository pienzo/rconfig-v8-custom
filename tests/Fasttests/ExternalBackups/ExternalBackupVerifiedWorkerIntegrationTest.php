<?php

use App\Jobs\ExternalBackupFollowUpObservationJob;
use App\Models\Device;
use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupFileReceipt;
use App\Models\ExternalBackupRule;
use App\Models\Task;
use App\Services\ExternalBackups\ExternalBackupDeliveryAdmission;
use App\Services\ExternalBackups\ExternalBackupDirectoryScanner;
use App\Services\ExternalBackups\ExternalBackupGrantAuthorization;
use App\Services\ExternalBackups\ExternalBackupInitialDispatch;
use App\Services\ExternalBackups\ExternalBackupObservationPolicy;
use App\Services\ExternalBackups\ExternalBackupPublicationAdmission;
use App\Services\ExternalBackups\ExternalBackupReceiptAcceptanceService;
use Carbon\CarbonImmutable;
use Illuminate\Database\Events\QueryExecuted;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Queue;

beforeEach(function () {
    $this->beginTransaction();
    Queue::fake();

    $this->task = Task::factory()->create([
        'task_command' => 'rconfig:check-external-backup',
        'is_paused' => 0,
    ]);
    $this->device = Device::factory()->create();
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
    $this->root = sys_get_temp_dir() . '/rconfig-f02-receipt-wire-' . bin2hex(random_bytes(8));
    $this->inbox = $this->root . '/' . $this->device->id;
    mkdir($this->root, 0700);
    mkdir($this->inbox, 0700);
    $this->file = $this->inbox . '/synthetic_today.cfg';
    file_put_contents($this->file, 'SYNTHETIC BACKUP DATA');
    $this->instant = CarbonImmutable::now('UTC')->startOfSecond();
    touch($this->file, $this->instant->getTimestamp() - 3);
    CarbonImmutable::setTestNow($this->instant);

    config()->set('external-backups.intake_root', $this->root);
    config()->set('external-backups.runtime_enabled', true);
    config()->set('external-backups.queue_enabled', true);
    config()->set('external-backups.receipt_acceptance_enabled', true);
    config()->set('external-backups.finalization_approved', true);
    config()->set('external-backups.receipt_hmac_key', 'base64:' . base64_encode(str_repeat('S', 32)));

    $observedAt = $this->instant;
    $start = $observedAt->subMinute();
    $this->run = ExternalBackupCheckRun::create([
        'rule_id' => $this->rule->id,
        'device_id' => $this->device->id,
        'scheduled_at_utc' => $start->format('Y-m-d H:i:s'),
        'deadline_at_utc' => $start->addSeconds(120)->format('Y-m-d H:i:s'),
        'status' => 'pending',
        'reason' => 'unstable',
        'matched_filename' => basename($this->file),
        'first_observed_at_utc' => $observedAt->format('Y-m-d H:i:s'),
        'last_observed_at_utc' => $observedAt->format('Y-m-d H:i:s'),
    ]);

    $this->prior = app(ExternalBackupDirectoryScanner::class)->scan(
        $this->root, $this->device->id, $this->rule->filename_pattern, $this->rule->pattern_mode
    );
    $this->run->stability_baseline = app(ExternalBackupObservationPolicy::class)->baseline($this->prior, $this->instant->getTimestamp());
    $this->run->save();
    $stat = lstat($this->file);
    $evidence = [
        'version' => 1,
        'state' => 'descriptor_checked_only',
        'sha256' => hash('sha256', 'SYNTHETIC BACKUP DATA'),
        'size' => $stat['size'],
        'device' => $stat['dev'],
        'inode' => $stat['ino'],
        'mtime' => $stat['mtime'],
        'ctime' => $stat['ctime'],
        'mtime_ns' => 0,
        'ctime_ns' => 0,
    ];
    $this->descriptorEvidence = $evidence;
    $this->helper = tempnam(sys_get_temp_dir(), 'f02-proof-');
    file_put_contents($this->helper, "#!/bin/sh\nprintf '%s\\n' " . escapeshellarg(json_encode($evidence, JSON_THROW_ON_ERROR)) . "\n");
    chmod($this->helper, 0700);
    config()->set('external-backups.safe_digest_binary', $this->helper);
});

afterEach(function () {
    CarbonImmutable::setTestNow();
    foreach ([$this->helper, $this->helper . '.finished', $this->file] as $path) {
        if (is_file($path)) {
            unlink($path);
        }
    }
    if (is_dir($this->inbox)) {
        rmdir($this->inbox);
    }
    if (is_dir($this->root)) {
        rmdir($this->root);
    }
    foreach ([
        'intake_root' => '',
        'runtime_enabled' => false,
        'queue_enabled' => false,
        'receipt_acceptance_enabled' => false,
        'finalization_approved' => false,
        'receipt_hmac_key' => '',
        'trusted_delivery_required' => false,
        'publisher_public_key' => '',
        'safe_digest_binary' => '',
    ] as $key => $value) {
        config()->set('external-backups.' . $key, $value);
    }
    $this->rollBackTransaction();
});

function f02RunVerifiedFollowUp(ExternalBackupCheckRun $run, array $scan, CarbonImmutable $at): void
{
    CarbonImmutable::setTestNow($at->addSeconds(4));
    app()->call([new ExternalBackupFollowUpObservationJob(
        $run->id,
        $scan,
        $at->format('Y-m-d H:i:s')
    ), 'handle']);
}

test('F02 follow-up connects two stable observations to one receipt and durable SUCCESS only behind gate', function () {
    f02RunVerifiedFollowUp($this->run, $this->prior, $this->instant);

    $saved = $this->run->fresh();
    expect($saved->status)->toBe('success');
    expect($saved->reason)->toBe('verified_file_receipt');
    expect($saved->receipt)->not->toBeNull();
    expect(ExternalBackupFileReceipt::count())->toBe(1);

    // Replayed queue delivery cannot claim a second receipt or change status.
    f02RunVerifiedFollowUp($this->run, $this->prior, $this->instant);
    expect(ExternalBackupFileReceipt::count())->toBe(1);
    expect($this->run->fresh()->status)->toBe('success');
});

test('F02 strict worker requires trusted delivery and retries the same generation after admission', function () {
    config()->set('external-backups.trusted_delivery_required', true);
    $before = $this->run->fresh()->getRawOriginal();
    f02RunVerifiedFollowUp($this->run, $this->prior, $this->instant);
    expect($this->run->fresh()->getRawOriginal())->toBe($before);
    expect(ExternalBackupFileReceipt::count())->toBe(0);

    app(ExternalBackupDeliveryAdmission::class)->register(
        $this->run->id,
        $this->device->id,
        $this->rule->id,
        $this->instant->subMinute(),
        $this->instant->addMinute(),
        str_repeat('e', 32),
        basename($this->file),
        $this->descriptorEvidence
    );
    f02RunVerifiedFollowUp($this->run, $this->prior, $this->instant);
    $saved = $this->run->fresh();
    expect($saved->status)->toBe('success');
    expect($saved->stability_baseline)->toBeNull();
    expect(ExternalBackupFileReceipt::count())->toBe(1);
    f02RunVerifiedFollowUp($this->run, $this->prior, $this->instant);
    expect($this->run->fresh()->getRawOriginal())->toBe($saved->getRawOriginal());
    expect(DB::table('external_backup_delivery_admissions')->count())->toBe(1);
    expect(ExternalBackupFileReceipt::count())->toBe(1);
});

test('F02 managed discovery is read-only, scoped, and retains admitted pending work before advancing', function () {
    config()->set('external-backups.trusted_delivery_required', true);
    $keys = sodium_crypto_sign_keypair();
    config()->set('external-backups.publisher_public_key', 'base64:' . base64_encode(sodium_crypto_sign_publickey($keys)));
    $this->task->is_system = false;
    $this->task->save();
    $this->task->device()->sync([$this->device->id]);
    $service = app(ExternalBackupGrantAuthorization::class);
    $run = $this->run;
    $snapshot = $run->fresh()->getRawOriginal();
    $second = ExternalBackupCheckRun::create([
        'rule_id' => $this->rule->id,
        'device_id' => $this->device->id,
        'scheduled_at_utc' => $this->instant->subMinutes(2),
        'deadline_at_utc' => $this->instant->addMinute(),
        'status' => 'pending',
    ]);
    $first = ['run' => $run->id, 'rule' => $this->rule->id, 'device' => $this->device->id, 'admitted' => false];
    expect($service->next($this->device->id, $this->rule->id))->toBe($first);
    expect($service->next($this->device->id + 1, $this->rule->id))->toBe(['run' => null]);
    expect(fn () => $service->next($this->device->id, $this->rule->id + 1))->toThrow(DomainException::class);
    $this->task->device()->detach();
    expect(fn () => $service->next($this->device->id, $this->rule->id))->toThrow(DomainException::class);
    $this->task->device()->sync([$this->device->id]);
    config()->set('external-backups.trusted_delivery_required', false);
    expect(fn () => $service->next($this->device->id, $this->rule->id))->toThrow(DomainException::class);
    config()->set('external-backups.trusted_delivery_required', true);
    expect($run->fresh()->getRawOriginal())->toBe($snapshot);
    expect(DB::table('external_backup_delivery_admissions')->count())->toBe(0);
    expect(ExternalBackupFileReceipt::count())->toBe(0);

    app(ExternalBackupDeliveryAdmission::class)->register(
        $second->id, $this->device->id, $this->rule->id, $this->instant->subMinutes(2),
        $this->instant->addMinute(), str_repeat('9', 32), basename($this->file), $this->descriptorEvidence
    );
    expect($service->next($this->device->id, $this->rule->id))->toBe([
        'run' => $second->id, 'rule' => $this->rule->id, 'device' => $this->device->id, 'admitted' => true,
    ]);
    CarbonImmutable::setTestNow($this->instant->addMinute());
    expect($service->next($this->device->id, $this->rule->id))->toBe(['run' => null]);
    expect($run->fresh()->getRawOriginal())->toBe($snapshot);
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('F02 local grant scope requires an actual eligible pending occurrence and its authenticated device', function () {
    config()->set('external-backups.trusted_delivery_required', true);
    $keys = sodium_crypto_sign_keypair();
    config()->set('external-backups.publisher_public_key', 'base64:' . base64_encode(sodium_crypto_sign_publickey($keys)));
    $this->task->device()->sync([$this->device->id]);
    $service = app(ExternalBackupGrantAuthorization::class);
    $name = basename($this->file);
    $before = $this->run->fresh()->getRawOriginal();
    $scope = [
        'version' => 1,
        'run' => $this->run->id,
        'rule' => $this->rule->id,
        'device' => $this->device->id,
        'start' => $this->instant->subMinute()->getTimestamp(),
        'deadline' => $this->instant->addMinute()->getTimestamp(),
        'filename' => $name,
        'max_bytes' => config('external-backups.max_digest_bytes'),
    ];

    expect($service->authorize($this->run->id, $this->device->id, $name))->toBe($scope);
    expect(fn () => $service->authorize($this->run->id, $this->device->id + 1, $name))->toThrow(DomainException::class);
    foreach (['../synthetic_today.cfg', 'other.txt', 'backup.ready.json'] as $invalid) {
        expect(fn () => $service->authorize($this->run->id, $this->device->id, $invalid))->toThrow(DomainException::class);
    }
    config()->set('external-backups.trusted_delivery_required', false);
    expect(fn () => $service->authorize($this->run->id, $this->device->id, $name))->toThrow(DomainException::class);
    config()->set('external-backups.trusted_delivery_required', true);
    $this->task->device()->detach();
    expect(fn () => $service->authorize($this->run->id, $this->device->id, $name))->toThrow(DomainException::class);
    $this->task->device()->sync([$this->device->id]);
    CarbonImmutable::setTestNow($this->instant->addMinute());
    expect(fn () => $service->authorize($this->run->id, $this->device->id, $name))->toThrow(DomainException::class);
    CarbonImmutable::setTestNow($this->instant);
    expect($service->authorize($this->run->id, $this->device->id, $name))->toBe($scope);
    expect($this->run->fresh()->getRawOriginal())->toBe($before);
    expect(DB::table('external_backup_delivery_admissions')->count())->toBe(0);
    expect(ExternalBackupFileReceipt::count())->toBe(0);

    app(ExternalBackupDeliveryAdmission::class)->register(
        $this->run->id,
        $this->device->id,
        $this->rule->id,
        $this->instant->subMinute(),
        $this->instant->addMinute(),
        str_repeat('b', 32),
        $name,
        $this->descriptorEvidence
    );
    expect(fn () => $service->authorize($this->run->id, $this->device->id, $name))->toThrow(DomainException::class);
});

test('F02 authenticated publication bridge binds the signed final descriptor before worker acceptance', function () {
    config()->set('external-backups.trusted_delivery_required', true);
    $keys = sodium_crypto_sign_keypair();
    $secret = sodium_crypto_sign_secretkey($keys);
    config()->set('external-backups.publisher_public_key', 'base64:' . base64_encode(sodium_crypto_sign_publickey($keys)));
    $evidence = $this->descriptorEvidence;
    $claim = [
        1, $this->run->id, $this->rule->id, $this->device->id,
        $this->instant->subMinute()->getTimestamp(), $this->instant->addMinute()->getTimestamp(),
        str_repeat('f', 32), basename($this->file), $evidence['sha256'],
        $evidence['size'], $evidence['device'], $evidence['inode'], $evidence['mtime'],
        $evidence['ctime'], $evidence['mtime_ns'], $evidence['ctime_ns'],
    ];
    $sign = static function (array $fields) use ($secret): string {
        $payload = json_encode($fields, JSON_THROW_ON_ERROR);

        return base64_encode($payload) . '.' . base64_encode(sodium_crypto_sign_detached("rconfig-f02-publication-v1\0" . $payload, $secret));
    };
    $bridge = app(ExternalBackupPublicationAdmission::class);
    $valid = $sign($claim);
    $before = $this->run->fresh()->getRawOriginal();

    $wrongSignature = explode('.', $valid)[0] . '.' . base64_encode(str_repeat('x', 64));
    expect(fn () => $bridge->admit($wrongSignature))->toThrow(DomainException::class, 'signature');
    foreach ([3 => $this->device->id + 1, 5 => $claim[5] + 1, 7 => '../bad.cfg', 8 => str_repeat('0', 64), 11 => $claim[11] + 1, 15 => 1] as $index => $value) {
        $changed = $claim;
        $changed[$index] = $value;
        expect(fn () => $bridge->admit($sign($changed)))->toThrow(DomainException::class);
    }
    expect(fn () => $bridge->admit(str_repeat('x', 4097)))->toThrow(DomainException::class);
    config()->set('external-backups.publisher_public_key', '');
    expect(fn () => $bridge->admit($valid))->toThrow(DomainException::class, 'key');
    config()->set('external-backups.publisher_public_key', 'base64:' . base64_encode(sodium_crypto_sign_publickey($keys)));
    config()->set('external-backups.finalization_approved', false);
    expect(fn () => $bridge->admit($valid))->toThrow(DomainException::class, 'not approved');
    config()->set('external-backups.finalization_approved', true);
    CarbonImmutable::setTestNow($this->instant->addMinute());
    expect(fn () => $bridge->admit($valid))->toThrow(DomainException::class, 'outside');
    CarbonImmutable::setTestNow($this->instant);

    expect(DB::table('external_backup_delivery_admissions')->count())->toBe(0);
    expect($this->run->fresh()->getRawOriginal())->toBe($before);
    f02RunVerifiedFollowUp($this->run, $this->prior, $this->instant);
    expect(ExternalBackupFileReceipt::count())->toBe(0);
    $bridge->admit($valid);
    $bridge->admit($valid);
    expect(DB::table('external_backup_delivery_admissions')->count())->toBe(1);
    expect(ExternalBackupFileReceipt::count())->toBe(0);
    f02RunVerifiedFollowUp($this->run, $this->prior, $this->instant);
    expect($this->run->fresh()->status)->toBe('success');
    expect(ExternalBackupFileReceipt::count())->toBe(1);
    $bridge->admit($valid);
    expect(DB::table('external_backup_delivery_admissions')->count())->toBe(1);
    expect(ExternalBackupFileReceipt::count())->toBe(1);
});

test('F02 operational worker refuses missing managed policy and accepts only admitted native observation', function () {
    $previousEnvironment = app()->environment();
    $previousConfig = config('app.env');
    $keys = sodium_crypto_sign_keypair();
    $public = 'base64:' . base64_encode(sodium_crypto_sign_publickey($keys));
    $secret = sodium_crypto_sign_secretkey($keys);
    $before = $this->run->fresh()->getRawOriginal();
    $evidence = $this->descriptorEvidence;
    $claim = [
        1, $this->run->id, $this->rule->id, $this->device->id,
        $this->instant->subMinute()->getTimestamp(), $this->instant->addMinute()->getTimestamp(),
        str_repeat('c', 32), basename($this->file), $evidence['sha256'],
        $evidence['size'], $evidence['device'], $evidence['inode'], $evidence['mtime'],
        $evidence['ctime'], $evidence['mtime_ns'], $evidence['ctime_ns'],
    ];
    $payload = json_encode($claim, JSON_THROW_ON_ERROR);
    $proof = base64_encode($payload) . '.' . base64_encode(sodium_crypto_sign_detached("rconfig-f02-publication-v1\0" . $payload, $secret));
    try {
        app()->instance('env', 'production');
        config()->set('app.env', 'production');
        foreach ([[false, $public], [true, ''], [true, 'base64:bad'], ['true', $public]] as [$required, $key]) {
            config()->set('external-backups.trusted_delivery_required', $required);
            config()->set('external-backups.publisher_public_key', $key);
            expect(ExternalBackupInitialDispatch::enabled())->toBeFalse();
            f02RunVerifiedFollowUp($this->run, $this->prior, $this->instant);
            expect($this->run->fresh()->getRawOriginal())->toBe($before);
            expect(ExternalBackupFileReceipt::count())->toBe(0);
        }

        config()->set('external-backups.trusted_delivery_required', true);
        config()->set('external-backups.publisher_public_key', $public);
        expect(ExternalBackupInitialDispatch::enabled())->toBeTrue();
        f02RunVerifiedFollowUp($this->run, $this->prior, $this->instant);
        expect($this->run->fresh()->getRawOriginal())->toBe($before);
        expect(ExternalBackupFileReceipt::count())->toBe(0);

        app(ExternalBackupPublicationAdmission::class)->admit($proof);
        expect(DB::table('external_backup_delivery_admissions')->count())->toBe(1);
        config()->set('external-backups.trusted_delivery_required', false);
        f02RunVerifiedFollowUp($this->run, $this->prior, $this->instant);
        expect($this->run->fresh()->getRawOriginal())->toBe($before);
        expect(ExternalBackupFileReceipt::count())->toBe(0);
        config()->set('external-backups.trusted_delivery_required', true);
        expect(fn () => app(ExternalBackupReceiptAcceptanceService::class)->accept(
            $this->run->id, $this->instant->addSeconds(4), basename($this->file), $evidence
        ))->toThrow(DomainException::class, 'worker observation');
        f02RunVerifiedFollowUp($this->run, $this->prior, $this->instant);
        expect($this->run->fresh()->status)->toBe('success');
        expect(ExternalBackupFileReceipt::count())->toBe(1);
        expect(DB::table('external_backup_delivery_admissions')->count())->toBe(1);
    } finally {
        app()->instance('env', $previousEnvironment);
        config()->set('app.env', $previousConfig);
    }
});

test('F02 follow-up leaves a stable candidate PENDING while receipt gate is OFF', function () {
    config()->set('external-backups.receipt_acceptance_enabled', false);
    f02RunVerifiedFollowUp($this->run, $this->prior, $this->instant);

    expect($this->run->fresh()->status)->toBe('pending');
    expect($this->run->fresh()->reason)->toBe('requires_safe_open');
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('F02 follow-up refuses receipt after finalization approval is withdrawn', function () {
    config()->set('external-backups.finalization_approved', false);
    f02RunVerifiedFollowUp($this->run, $this->prior, $this->instant);

    expect($this->run->fresh()->status)->toBe('pending');
    expect($this->run->fresh()->reason)->toBe('requires_safe_open');
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('F02 follow-up cannot mark success with invalid native descriptor evidence', function () {
    // Force the adapter to refuse a descriptor mismatch before any receipt claim.
    $evidence = [
        'version' => 1,
        'state' => 'descriptor_checked_only',
        'sha256' => str_repeat('a', 64),
        'size' => 9999999,
        'device' => 1,
        'inode' => 1,
        'mtime' => 1,
        'ctime' => 1,
        'mtime_ns' => 0,
        'ctime_ns' => 0,
    ];
    file_put_contents($this->helper, "#!/bin/sh\nprintf '%s\\n' " . escapeshellarg(json_encode($evidence, JSON_THROW_ON_ERROR)) . "\n");
    f02RunVerifiedFollowUp($this->run, $this->prior, $this->instant);

    expect($this->run->fresh()->status)->toBe('pending');
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});

test('F02 checks the actual digest completion time before creating a receipt', function (int $offset, bool $helperFails, string $status, string $reason) {
    $marker = $this->helper . '.finished';
    file_put_contents($this->helper, ': > ' . escapeshellarg($marker) . "\n" . ($helperFails ? "exit 1\n" : ''), FILE_APPEND);
    $started = $this->instant->addSeconds(4);
    $finished = $this->instant->addMinute()->addSeconds($offset);
    CarbonImmutable::setTestNow(static function () use ($marker, $started, $finished): CarbonImmutable {
        clearstatcache(true, $marker);

        return is_file($marker) ? $finished : $started;
    });

    app()->call([new ExternalBackupFollowUpObservationJob(
        $this->run->id, $this->prior, $this->instant->format('Y-m-d H:i:s')
    ), 'handle']);

    expect(is_file($marker))->toBeTrue();
    $saved = $this->run->fresh();
    expect($saved->status)->toBe($status);
    expect($saved->reason)->toBe($reason);
    expect($saved->getRawOriginal('last_observed_at_utc'))->toBe(($status === 'pending' ? $started : $finished)->format('Y-m-d H:i:s'));
    expect(ExternalBackupFileReceipt::count())->toBe($status === 'success' ? 1 : 0);
    if ($status === 'success') {
        expect($saved->receipt()->firstOrFail()->getRawOriginal('accepted_at_utc'))->toBe($finished->format('Y-m-d H:i:s'));
    }
    if ($status !== 'pending') {
        $before = $saved->getRawOriginal();
        app()->call([new ExternalBackupFollowUpObservationJob(
            $this->run->id, $this->prior, $this->instant->format('Y-m-d H:i:s')
        ), 'handle']);
        expect($this->run->fresh()->getRawOriginal())->toBe($before);
        expect(ExternalBackupFileReceipt::count())->toBe($status === 'success' ? 1 : 0);
    }
})->with([
    'one second before deadline' => [-1, false, 'success', 'verified_file_receipt'],
    'exact deadline' => [0, false, 'failed', 'deadline_elapsed'],
    'after deadline' => [1, false, 'failed', 'deadline_elapsed'],
    'helper failure after deadline' => [1, true, 'failed', 'access'],
    'clock moves backwards' => [-60, false, 'pending', 'access'],
]);

test('strict atomic worker finalization rolls back the complete receipt and retains its recoverable generation', function (string $boundary) {
    $this->run->followup_dispatch_not_before_utc = $this->instant->addSeconds(57)->format('Y-m-d H:i:s');
    $this->run->save();
    $snapshot = $this->run->fresh()->getRawOriginal();
    $connection = DB::connection();
    $original = $connection->getEventDispatcher();
    expect($original)->not->toBeNull();
    $dispatcher = clone $original;
    $hit = false;
    $dispatcher->listen(QueryExecuted::class, static function (QueryExecuted $event) use ($boundary, &$hit): void {
        $sql = strtolower($event->sql);
        $matches = $boundary === 'insert'
            ? str_contains($sql, 'insert into') && str_contains($sql, 'external_backup_file_receipts')
            : str_contains($sql, 'update ') && str_contains($sql, 'external_backup_check_runs');
        if (! $hit && $matches) {
            $hit = true;
            throw new RuntimeException('synthetic finalization interruption');
        }
    });
    $connection->setEventDispatcher($dispatcher);
    try {
        f02RunVerifiedFollowUp($this->run, [], $this->instant);
        expect($hit)->toBeTrue();
    } finally {
        $connection->setEventDispatcher($original);
    }
    expect($this->run->fresh()->getRawOriginal())->toBe($snapshot);
    expect(ExternalBackupFileReceipt::count())->toBe(0);

    // Reuse only the generation, not descriptor evidence from the failed attempt.
    f02RunVerifiedFollowUp($this->run, [], $this->instant);
    $saved = $this->run->fresh();
    expect($saved->status)->toBe('success');
    expect($saved->stability_baseline)->toBeNull();
    expect($saved->getRawOriginal('followup_dispatch_not_before_utc'))->toBeNull();
    expect(ExternalBackupFileReceipt::count())->toBe(1);
    f02RunVerifiedFollowUp($this->run, [], $this->instant);
    expect(ExternalBackupFileReceipt::count())->toBe(1);
})->with(['insert', 'update']);

test('atomic acceptance rejects stale generations and mismatched descriptor metadata before receipt', function () {
    $file = $this->prior['files'][0];
    $evidence = [
        'state' => 'descriptor_checked_only',
        'sha256' => hash('sha256', 'SYNTHETIC BACKUP DATA'),
        'size' => $file['size'],
        'device' => $file['device'],
        'inode' => $file['inode'],
        'mtime' => $file['mtime'],
        'ctime' => $file['ctime'],
        'mtime_ns' => 0,
        'ctime_ns' => 0,
    ];
    $snapshot = $this->run->fresh()->getRawOriginal();
    $service = app(ExternalBackupReceiptAcceptanceService::class);
    $at = $this->instant->addSeconds(4);
    CarbonImmutable::setTestNow($at);
    $generation = $this->instant->getTimestamp();
    expect(fn () => $service->acceptObserved($this->run->id, $generation - 1, $at, $at, $file['filename'], $this->prior, $evidence))->toThrow(DomainException::class);
    expect(fn () => $service->acceptObserved($this->run->id, $generation, $at, $at, $file['filename'], $this->prior, [...$evidence, 'inode' => $evidence['inode'] + 1]))->toThrow(DomainException::class);
    $this->rule->update(['filename_pattern' => 'different_*.cfg']);
    expect(fn () => $service->acceptObserved($this->run->id, $generation, $at, $at, $file['filename'], $this->prior, $evidence))->toThrow(DomainException::class);
    $this->rule->update(['filename_pattern' => 'synthetic_*.cfg']);
    config(['external-backups.queue_enabled' => false]);
    expect(fn () => $service->acceptObserved($this->run->id, $generation, $at, $at, $file['filename'], $this->prior, $evidence))->toThrow(DomainException::class);
    config(['external-backups.queue_enabled' => true]);
    expect($this->run->fresh()->getRawOriginal())->toBe($snapshot);
    expect(ExternalBackupFileReceipt::count())->toBe(0);
    $saved = $service->acceptObserved($this->run->id, $generation, $at, $at, $file['filename'], $this->prior, $evidence);
    expect($saved->status)->toBe('success');
    expect(ExternalBackupFileReceipt::count())->toBe(1);
});

test('atomic finalization preserves baseline when SQL insert crosses the original deadline', function () {
    $snapshot = $this->run->fresh()->getRawOriginal();
    $connection = DB::connection();
    $original = $connection->getEventDispatcher();
    expect($original)->not->toBeNull();
    $dispatcher = clone $original;
    $hit = false;
    $deadline = $this->instant->addMinute();
    $dispatcher->listen(QueryExecuted::class, static function (QueryExecuted $event) use (&$hit, $deadline): void {
        $sql = strtolower($event->sql);
        if (! $hit && str_contains($sql, 'insert into') && str_contains($sql, 'external_backup_file_receipts')) {
            $hit = true;
            CarbonImmutable::setTestNow($deadline);
        }
    });
    $connection->setEventDispatcher($dispatcher);
    try {
        f02RunVerifiedFollowUp($this->run, [], $this->instant);
        expect($hit)->toBeTrue();
    } finally {
        $connection->setEventDispatcher($original);
    }
    expect($this->run->fresh()->getRawOriginal())->toBe($snapshot);
    expect(ExternalBackupFileReceipt::count())->toBe(0);
    app()->call([new ExternalBackupFollowUpObservationJob($this->run->id, [], $this->instant->format('Y-m-d H:i:s')), 'handle']);
    expect($this->run->fresh()->status)->toBe('failed');
    expect($this->run->fresh()->stability_baseline)->toBeNull();
    expect(ExternalBackupFileReceipt::count())->toBe(0);
});
