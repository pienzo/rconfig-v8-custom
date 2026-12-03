<?php

namespace App\Services\ExternalBackups;

use App\Models\ExternalBackupCheckRun;
use Carbon\CarbonImmutable;
use DomainException;
use Illuminate\Database\UniqueConstraintViolationException;
use Illuminate\Support\Facades\DB;
use InvalidArgumentException;

/**
 * Internal trusted-publisher boundary. No HTTP, upload-manifest or queue
 * caller may register an admission directly. The publisher must independently
 * authorize the occurrence, consume its unpredictable grant and verify the
 * completed immutable published descriptor before calling register().
 *
 * The admission is append-only; its consumption is the existing unique
 * receipt committed with SUCCESS under the same occurrence lock.
 */
final class ExternalBackupDeliveryAdmission
{
    public function __construct(private readonly ExternalBackupReceiptTokenFactory $tokens) {}

    /** @param  array<string, mixed>  $descriptorEvidence */
    public function register(int $runId, int $deviceId, int $ruleId, CarbonImmutable $scheduled, CarbonImmutable $deadline, string $nonce, string $filename, array $descriptorEvidence): void
    {
        if (config('external-backups.trusted_delivery_required', false) !== true
            || config('external-backups.finalization_approved', false) !== true
            || ! ExternalBackupOperationalPolicy::runtimeAllowed()) {
            throw new DomainException('F02 trusted delivery admission is not approved.');
        }
        if ($runId < 1 || $deviceId < 1 || $ruleId < 1
            || $scheduled->microsecond !== 0 || $deadline->microsecond !== 0
            || preg_match('/\A[a-f0-9]{32}\z/', $nonce) !== 1) {
            throw new InvalidArgumentException('Invalid F02 trusted delivery identity.');
        }

        // A random 128-bit grant is never persisted in plaintext. Do not
        // include the occurrence or device: reuse must collide globally.
        $admissionToken = hash('sha256', "rconfig-f02-delivery-v1\0" . $nonce);
        $fileToken = $this->tokens->fromDescriptorEvidence($deviceId, $filename, $descriptorEvidence);
        $start = $scheduled->utc()->format('Y-m-d H:i:s');
        $end = $deadline->utc()->format('Y-m-d H:i:s');

        try {
            DB::transaction(function () use ($runId, $deviceId, $ruleId, $start, $end, $admissionToken, $fileToken): void {
                $run = ExternalBackupCheckRun::query()->whereKey($runId)->lockForUpdate()->firstOrFail();
                if ((int) $run->device_id !== $deviceId || (int) $run->rule_id !== $ruleId
                    || $run->getRawOriginal('scheduled_at_utc') !== $start
                    || $run->getRawOriginal('deadline_at_utc') !== $end) {
                    throw new DomainException('F02 trusted delivery occurrence does not match.');
                }

                $existing = DB::table('external_backup_delivery_admissions')->where('check_run_id', $runId)->first();
                if ($existing !== null) {
                    if (! hash_equals((string) $existing->admission_token, $admissionToken)
                        || ! hash_equals((string) $existing->file_token, $fileToken)
                        || (int) $existing->device_id !== $deviceId) {
                        throw new DomainException('F02 trusted delivery admission is immutable.');
                    }

                    // A retry is not a new grant, even after expiry.
                    return;
                }

                $rule = $run->rule()->with('task')->firstOrFail();
                $now = CarbonImmutable::now('UTC')->startOfSecond()->format('Y-m-d H:i:s');
                if ($run->status !== 'pending' || $run->receipt()->exists()
                    || $rule->enabled !== true || $rule->task === null || $rule->task->is_paused
                    || $rule->task->task_command !== 'rconfig:check-external-backup'
                    || $now < $start || $now >= $end) {
                    throw new DomainException('F02 trusted delivery is outside an active occurrence.');
                }

                DB::table('external_backup_delivery_admissions')->insert([
                    'check_run_id' => $runId,
                    'device_id' => $deviceId,
                    'admission_token' => $admissionToken,
                    'file_token' => $fileToken,
                    'admitted_at_utc' => $now,
                ]);

                // The lock/unique index may have blocked the insert.
                $finished = CarbonImmutable::now('UTC')->startOfSecond()->format('Y-m-d H:i:s');
                if ($finished < $now || $finished >= $end) {
                    throw new DomainException('F02 trusted delivery admission exceeded its window.');
                }
            }, 3);
        } catch (UniqueConstraintViolationException) {
            // Do not expose the database query or even the opaque tokens.
            throw new DomainException('F02 trusted delivery was already admitted.');
        }
    }

    /**
     * Called only under the receipt transaction's occurrence lock. No IO
     * against the filesystem, no raw digest or grant in the database.
     */
    public function assertForReceipt(ExternalBackupCheckRun $run, string $fileToken, CarbonImmutable $requestedAt): void
    {
        $required = config('external-backups.trusted_delivery_required', false);
        if ($required !== true && $required !== false) {
            throw new DomainException('Invalid F02 trusted delivery policy.');
        }

        if (! ExternalBackupOperationalPolicy::testing() && ! ExternalBackupOperationalPolicy::runtimeAllowed()) {
            throw new DomainException('F02 operational trusted delivery is not configured.');
        }

        $admission = DB::table('external_backup_delivery_admissions')->where('check_run_id', $run->id)->first();
        if ($admission === null && $required === false && ExternalBackupOperationalPolicy::testing()) {
            // Historical isolated-test compatibility only.
            return;
        }

        if ($admission === null || (int) $admission->device_id !== (int) $run->device_id
            || ! hash_equals((string) $admission->file_token, $fileToken)
            || $admission->admitted_at_utc < $run->getRawOriginal('scheduled_at_utc')
            || $admission->admitted_at_utc >= $run->getRawOriginal('deadline_at_utc')
            || ($run->status !== 'success' && $admission->admitted_at_utc > $requestedAt->utc()->format('Y-m-d H:i:s'))) {
            throw new DomainException('F02 trusted delivery admission does not match the verified occurrence.');
        }
    }
}
