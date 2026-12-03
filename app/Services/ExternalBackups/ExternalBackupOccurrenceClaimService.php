<?php

namespace App\Services\ExternalBackups;

use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupRule;
use Carbon\CarbonImmutable;
use Cron\CronExpression;
use DomainException;
use Illuminate\Support\Facades\DB;
use InvalidArgumentException;
use RuntimeException;

/**
 * Idempotently reserve a scheduled F02 check occurrence.
 *
 * Locks the authoritative rule row before reading or inserting its occurrence.
 * This does not process backup files, create receipts, or mark a run successful.
 */
final class ExternalBackupOccurrenceClaimService
{
    public function claim(int $ruleId, CarbonImmutable $scheduledAt): ExternalBackupCheckRun
    {
        return $this->claimInternal($ruleId, $scheduledAt, null);
    }

    /**
     * Internal reservation primitive for a future locked catch-up planner.
     * The caller must establish the checkpoint revision under the rule lock.
     * Recheck the current linked task's cron before creating any occurrence.
     * A newly discovered expired slot is a scheduler failure, not evidence
     * that a filesystem observation actually occurred.
     */
    public function claimRecovered(int $ruleId, CarbonImmutable $scheduledAt, CarbonImmutable $checkedMinute): ExternalBackupCheckRun
    {
        $minute = $checkedMinute->utc();
        $scheduled = $scheduledAt->utc();
        if (! $minute->equalTo($minute->startOfMinute()) || ! $scheduled->equalTo($scheduled->startOfMinute())
            || ! $minute->equalTo(CarbonImmutable::now('UTC')->startOfMinute())
            || $scheduled->greaterThan($minute) || $scheduled->lessThan($minute->subMinutes(ExternalBackupCatchUpPlan::WINDOW_MINUTES - 1))) {
            throw new DomainException('Strict recovery occurrence is outside its bounded minute window.');
        }

        return $this->claimInternal($ruleId, $scheduled, $minute);
    }

    private function claimInternal(int $ruleId, CarbonImmutable $scheduledAt, ?CarbonImmutable $checkedMinute): ExternalBackupCheckRun
    {
        if (! ExternalBackupOperationalPolicy::runtimeAllowed()) {
            throw new DomainException('F02 operational occurrence reservation is unavailable.');
        }

        $utc = $scheduledAt->setTimezone('UTC');

        if ($ruleId < 1 || $utc->getTimestamp() < 0 || $utc->microsecond !== 0) {
            throw new InvalidArgumentException('Invalid rule ID or UTC occurrence timestamp.');
        }

        return DB::transaction(function () use ($ruleId, $utc, $checkedMinute): ExternalBackupCheckRun {
            $rule = ExternalBackupRule::query()->whereKey($ruleId)->lockForUpdate()->firstOrFail();

            if (! $rule->enabled) {
                throw new DomainException('External backup rule is disabled.');
            }

            $instant = $utc->format('Y-m-d H:i:s');
            $activation = $rule->getRawOriginal('activated_at_utc');
            if ($activation !== null && $instant < $activation) {
                throw new DomainException('Occurrence predates the current rule activation.');
            }

            if ($checkedMinute !== null) {
                $task = $rule->task()->lockForUpdate()->first();
                if (! is_string($activation) || $task === null || $task->is_paused || $task->is_system
                    || $task->task_command !== 'rconfig:check-external-backup'
                    || $task->device()->pluck('devices.id')->map(static fn ($id): int => (int) $id)->all() !== [(int) $rule->device_id]) {
                    throw new DomainException('Strict recovery requires an activated and linked task.');
                }
                $cron = implode(' ', $task->task_cron);
                if (count($task->task_cron) !== 5 || ! CronExpression::isValidExpression($cron)
                    || ! LocalBackupPresenceCronMinute::matches(new CronExpression($cron), $utc, (string) config('app.timezone', 'UTC'))) {
                    throw new DomainException('Strict recovery occurrence is not due under the current cron.');
                }
            }

            $existing = ExternalBackupCheckRun::query()
                ->where('rule_id', $rule->id)
                ->where('scheduled_at_utc', $instant)
                ->first();

            if ($existing !== null) {
                if ((int) $existing->device_id !== (int) $rule->device_id) {
                    throw new RuntimeException('Stored occurrence does not match its device.');
                }

                // Do not reset status, deadline or observations on a retry.
                return $existing;
            }

            $seconds = (int) $rule->deadline_seconds;

            if ($seconds < 1 || $seconds > 31 * 86400) {
                throw new DomainException('External backup deadline is outside the supported window.');
            }

            $deadline = $utc->addSeconds($seconds);
            $missed = $checkedMinute !== null && CarbonImmutable::now('UTC')->startOfSecond()->greaterThanOrEqualTo($deadline);

            // Never fabricate observations for a newly recovered expired slot.
            // Existing rows retain their original deadline, evidence and status.
            return ExternalBackupCheckRun::create([
                'status' => $missed ? 'failed' : 'pending',
                'reason' => $missed ? 'scheduler_missed_deadline' : null,
                'rule_id' => $rule->id,
                'device_id' => $rule->device_id,
                'scheduled_at_utc' => $instant,
                'deadline_at_utc' => $deadline->format('Y-m-d H:i:s'),
            ]);
        }, 3);
    }
}
