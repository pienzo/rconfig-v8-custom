<?php

namespace App\Services\ExternalBackups;

use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupFileReceipt;
use Carbon\CarbonImmutable;
use DomainException;
use Illuminate\Support\Facades\DB;
use InvalidArgumentException;
use RuntimeException;

/**
 * Transactional receipt + SUCCESS state machine. A gated F02 follow-up job
 * may call this service; the acceptance flag defaults to OFF. An observed
 * descriptor hash alone is not proof of completed upload or trusted handoff.
 */
final class ExternalBackupReceiptAcceptanceService
{
    public function __construct(private readonly ExternalBackupReceiptTokenFactory $tokens) {}

    /**
     * @param  array<string, mixed>  $descriptorEvidence  Private native-helper output, never HTTP data
     */
    public function accept(int $runId, CarbonImmutable $acceptedAt, string $filename, array $descriptorEvidence, ?int $expectedObservationGeneration = null): ExternalBackupCheckRun
    {
        return $this->acceptInternal($runId, $acceptedAt, $filename, $descriptorEvidence, $expectedObservationGeneration, null, null);
    }

    /**
     * Worker path: validate the new observation against the locked SQL baseline
     * and commit receipt and SUCCESS without a separately committed candidate.
     * Native evidence stays in memory; no filesystem IO occurs under SQL lock.
     *
     * @param  array<string, mixed>  $scan
     * @param  array<string, mixed>  $descriptorEvidence
     */
    public function acceptObserved(int $runId, int $previousGeneration, CarbonImmutable $observedAt, CarbonImmutable $acceptedAt, string $filename, array $scan, array $descriptorEvidence): ExternalBackupCheckRun
    {
        return $this->acceptInternal($runId, $acceptedAt, $filename, $descriptorEvidence, $previousGeneration, $observedAt->utc(), $scan);
    }

    /**
     * @param  array<string, mixed>  $descriptorEvidence
     * @param  array<string, mixed>|null  $scan
     */
    private function acceptInternal(int $runId, CarbonImmutable $acceptedAt, string $filename, array $descriptorEvidence, ?int $expectedObservationGeneration, ?CarbonImmutable $observedAt, ?array $scan): ExternalBackupCheckRun
    {
        if (config('external-backups.receipt_acceptance_enabled', false) !== true) {
            throw new DomainException('F02 verified receipt acceptance is disabled.');
        }

        // Activation approval must still be present when a worker claims a
        // receipt; an already-enabled rule is not an approval substitute.
        if (config('external-backups.finalization_approved', false) !== true) {
            throw new DomainException('F02 trusted finalization is not approved.');
        }

        if (! ExternalBackupOperationalPolicy::testing()
            && (! ExternalBackupOperationalPolicy::runtimeAllowed() || $observedAt === null || $scan === null)) {
            throw new DomainException('F02 operational receipt requires managed publication and worker observation.');
        }

        $instant = $acceptedAt->setTimezone('UTC');
        if ($runId < 1 || $instant->microsecond !== 0 || $instant->getTimestamp() < 0) {
            throw new InvalidArgumentException('Invalid F02 receipt time or run ID.');
        }

        return DB::transaction(function () use ($runId, $instant, $filename, $descriptorEvidence, $expectedObservationGeneration, $observedAt, $scan): ExternalBackupCheckRun {
            $run = ExternalBackupCheckRun::query()->whereKey($runId)->lockForUpdate()->firstOrFail();
            $token = $this->tokens->fromDescriptorEvidence((int) $run->device_id, $filename, $descriptorEvidence);
            (new ExternalBackupDeliveryAdmission($this->tokens))->assertForReceipt($run, $token, $instant);
            $receipt = $run->receipt()->first();

            if ($run->status === 'success') {
                if ($receipt === null || ! hash_equals((string) $receipt->verified_file_token, $token)
                    || $run->matched_filename !== $filename) {
                    throw new DomainException('Conflicting replay of a completed F02 run.');
                }

                return $run;
            }

            if ($run->status !== 'pending' || $receipt !== null) {
                throw new DomainException('Only pending unreceipted runs can be accepted.');
            }

            $rule = $run->rule()->with('task')->firstOrFail();
            if ($rule->enabled !== true || $rule->task === null || $rule->task->is_paused
                || $rule->task->task_command !== 'rconfig:check-external-backup') {
                throw new DomainException('F02 rule or task is not enabled for acceptance.');
            }

            if ($observedAt === null && ($run->reason !== 'requires_safe_open' || $run->matched_filename !== $filename)) {
                throw new DomainException('F02 candidate has not passed two-observation validation.');
            }
            if ($run->getRawOriginal('first_observed_at_utc') === null || $run->getRawOriginal('last_observed_at_utc') === null) {
                throw new DomainException('F02 occurrence has no recorded observation.');
            }

            $scheduled = $this->storedUtc($run->getRawOriginal('scheduled_at_utc'));
            $deadline = $this->storedUtc($run->getRawOriginal('deadline_at_utc'));
            $first = $this->storedUtc($run->getRawOriginal('first_observed_at_utc'));
            $last = $this->storedUtc($run->getRawOriginal('last_observed_at_utc'));

            if ($observedAt !== null && $scan !== null) {
                if (! ExternalBackupInitialDispatch::enabled()
                    || config('external-backups.receipt_acceptance_enabled', false) !== true
                    || config('external-backups.finalization_approved', false) !== true
                    || (int) $rule->device_id !== (int) $run->device_id
                    || ($rule->activated_at_utc !== null && $this->storedUtc($rule->getRawOriginal('activated_at_utc'))->greaterThan($scheduled))
                    || $expectedObservationGeneration === null || $last->getTimestamp() !== $expectedObservationGeneration
                    || $first->lessThan($scheduled) || $last->lessThan($first)
                    || $observedAt->microsecond !== 0 || $observedAt->lessThanOrEqualTo($last)) {
                    throw new DomainException('F02 receipt observation generation is no longer current.');
                }

                $policy = new ExternalBackupObservationPolicy;
                $baseline = $policy->readBaseline($run->stability_baseline, $expectedObservationGeneration);
                if ($baseline === null) {
                    throw new DomainException('F02 receipt observation baseline is invalid.');
                }
                $current = $policy->baseline($scan, $observedAt->getTimestamp());
                $decision = $policy->evaluate(
                    $baseline['scan'], $current['scan'],
                    $scheduled->getTimestamp(), $deadline->getTimestamp(),
                    $last->getTimestamp(), $observedAt->getTimestamp(),
                    (int) $rule->quiet_seconds, (int) $rule->minimum_bytes, (int) $rule->clock_skew_seconds
                );
                $candidate = $current['scan']['files'][0] ?? null;
                if ($decision['status'] !== ExternalBackupObservationPolicy::STATUS_CANDIDATE
                    || $decision['filename'] !== $filename || $candidate === null
                    || ! (new ExternalBackupFilenameMatcher)->matches($filename, $rule->filename_pattern, $rule->pattern_mode)) {
                    throw new DomainException('F02 receipt observation is not a stable candidate.');
                }
                foreach (['size', 'device', 'inode', 'mtime', 'ctime'] as $field) {
                    if ($candidate[$field] !== $descriptorEvidence[$field]) {
                        throw new DomainException('F02 descriptor does not match the observed candidate.');
                    }
                }
                $last = $observedAt;
            } else {
                if ($expectedObservationGeneration !== null && ($last->getTimestamp() !== $expectedObservationGeneration || $run->stability_baseline !== null)) {
                    throw new DomainException('F02 receipt candidate generation is no longer current.');
                }
            }

            if ($instant->lessThan($scheduled) || $instant->greaterThanOrEqualTo($deadline)
                || $instant->lessThan($last) || $last->lessThanOrEqualTo($first)
                || $last->getTimestamp() - $first->getTimestamp() < (int) $rule->quiet_seconds) {
                throw new DomainException('F02 receipt is outside its stable observation window.');
            }

            $lockedAt = $this->withinDeadline($instant, $deadline);

            // Database unique(device_id, verified_file_token) remains decisive
            // when different workers race to claim the same physical file.
            if (ExternalBackupFileReceipt::query()
                ->where('device_id', $run->device_id)
                ->where('verified_file_token', $token)
                ->exists()) {
                throw new DomainException('F02 file was already consumed in a previous run.');
            }

            // Recheck the current run window against descriptor metadata,
            // not only against the prior scanner decision.
            $fileTime = (int) $descriptorEvidence['mtime'];
            $changeTime = (int) $descriptorEvidence['ctime'];
            $seconds = $instant->getTimestamp();
            $skew = (int) $rule->clock_skew_seconds;
            if ($descriptorEvidence['size'] < (int) $rule->minimum_bytes
                || $fileTime < $scheduled->getTimestamp() - $skew
                || $fileTime >= $deadline->getTimestamp()
                || $fileTime > $seconds + $skew
                || $changeTime > $seconds + $skew
                || $seconds - max($fileTime, $changeTime) < (int) $rule->quiet_seconds) {
                throw new DomainException('F02 file identity is not fresh and stable for this occurrence.');
            }

            // The request time still governs descriptor eligibility. Use the
            // fresh decision time for the persisted receipt, not a stale request.
            $decisionAt = $this->withinDeadline($lockedAt, $deadline);

            ExternalBackupFileReceipt::query()->create([
                'check_run_id' => $run->id,
                'device_id' => $run->device_id,
                'verified_file_token' => $token,
                'accepted_at_utc' => $decisionAt->format('Y-m-d H:i:s'),
            ]);

            $run->stability_baseline = null;
            $run->followup_dispatch_not_before_utc = null;
            $run->status = 'success';
            $run->reason = 'verified_file_receipt';
            $run->matched_filename = $filename;
            $run->last_observed_at_utc = $decisionAt->format('Y-m-d H:i:s');
            $run->save();

            $saved = $run->refresh();
            // Includes time spent waiting on the unique index and writing rows.
            // Throw inside the transaction so both writes roll back together.
            $this->withinDeadline($decisionAt, $deadline);

            return $saved;
        }, 3);
    }

    private function withinDeadline(CarbonImmutable $notBefore, CarbonImmutable $deadline): CarbonImmutable
    {
        $now = CarbonImmutable::now('UTC')->startOfSecond();
        if ($now->lessThan($notBefore) || $now->greaterThanOrEqualTo($deadline)) {
            throw new DomainException('F02 receipt transaction is outside its deadline or clock moved backwards.');
        }

        return $now;
    }

    private function storedUtc(mixed $raw): CarbonImmutable
    {
        if (! is_string($raw) || preg_match('/\A\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\z/', $raw) !== 1) {
            throw new RuntimeException('Missing stored F02 UTC timestamp.');
        }

        $value = CarbonImmutable::createFromFormat('!Y-m-d H:i:s', $raw, 'UTC');
        if ($value === false || $value->format('Y-m-d H:i:s') !== $raw) {
            throw new RuntimeException('Invalid stored F02 UTC timestamp.');
        }

        return $value;
    }
}
