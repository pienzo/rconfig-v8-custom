<?php

namespace App\Services\ExternalBackups;

use App\Jobs\ExternalBackupStartObservationJob;
use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupRule;
use Carbon\CarbonImmutable;
use DomainException;
use Exception;
use Illuminate\Support\Facades\Bus;
use Illuminate\Support\Facades\DB;
use RuntimeException;

/**
 * Persist the scheduled occurrence before handing it to the isolated queue.
 * No filesystem observation or receipt is performed by the scheduler.
 */
final class ExternalBackupScheduledDispatch
{
    public function __construct(private readonly ExternalBackupOccurrenceClaimService $claimer) {}

    public function reserveAndDispatch(int $ruleId, CarbonImmutable $scheduled): void
    {
        if (! config('external-backups.runtime_enabled', false) || ! config('external-backups.queue_enabled', false)) {
            return;
        }

        $minute = $scheduled->setTimezone('UTC');
        if (! $minute->equalTo($minute->startOfMinute()) || $minute->greaterThan(CarbonImmutable::now('UTC'))) {
            return;
        }

        try {
            $run = DB::transaction(function () use ($ruleId, $minute): ?ExternalBackupCheckRun {
                // Same rule -> task lock order as strict activation.
                $rule = ExternalBackupRule::query()->whereKey($ruleId)->lockForUpdate()->first();
                if ($rule === null || ! $rule->enabled) {
                    return null;
                }
                $task = $rule->task()->lockForUpdate()->first();
                if ($task === null || $task->is_paused || $task->task_command !== 'rconfig:check-external-backup') {
                    return null;
                }

                return $this->claimer->claim($ruleId, $minute);
            }, 3);
        } catch (DomainException) {
            return;
        }

        if ($run === null || $run->status !== 'pending' || $run->last_observed_at_utc !== null) {
            return;
        }

        // Do not hold SQL row locks during Redis IO. If publication fails,
        // retain the pending row for expiry or a later recovery mechanism.
        try {
            Bus::dispatch(new ExternalBackupStartObservationJob($ruleId, $minute->format('Y-m-d H:i:s')));
        } catch (Exception) {
            throw new RuntimeException('F02 initial queue dispatch failed after occurrence reservation.');
        }
    }
}
