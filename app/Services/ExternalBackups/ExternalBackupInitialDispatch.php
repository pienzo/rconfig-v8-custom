<?php

namespace App\Services\ExternalBackups;

use App\Jobs\ExternalBackupStartObservationJob;
use App\Models\ExternalBackupCheckRun;
use Carbon\CarbonImmutable;
use Exception;
use Illuminate\Database\Eloquent\Builder;
use Illuminate\Support\Facades\Bus;
use Illuminate\Support\Facades\Log;
use Illuminate\Support\Facades\Queue;
use RuntimeException;

/**
 * Bounded, at-least-once publication of unobserved strict occurrences.
 * SQL cooldown is shared by the scheduler and the recovery path.
 */
final class ExternalBackupInitialDispatch
{
    private const BATCH_LIMIT = 100;

    private const QUEUE_HIGH_WATER = 100;

    private const COOLDOWN_SECONDS = 55;

    public static function enabled(): bool
    {
        return (bool) config('external-backups.runtime_enabled', false)
            && (bool) config('external-backups.queue_enabled', false)
            && ExternalBackupOperationalPolicy::runtimeAllowed();
    }

    /** @return Builder<ExternalBackupCheckRun> */
    private function eligible(string $instant): Builder
    {
        return ExternalBackupCheckRun::query()
            ->where('status', 'pending')
            ->whereNull('first_observed_at_utc')
            ->whereNull('last_observed_at_utc')
            ->where('scheduled_at_utc', '<=', $instant)
            ->where('deadline_at_utc', '>', $instant)
            ->where(fn ($query) => $query->whereNull('initial_dispatch_not_before_utc')->orWhere('initial_dispatch_not_before_utc', '<=', $instant))
            ->whereDoesntHave('receipt')
            ->whereHas('rule', fn ($rule) => $rule->where('enabled', true)
                ->where(fn ($query) => $query->whereNull('activated_at_utc')
                    ->orWhereColumn('activated_at_utc', '<=', 'external_backup_check_runs.scheduled_at_utc'))
                ->whereHas('task', fn ($task) => $task->where('task_command', 'rconfig:check-external-backup')
                    ->where('is_paused', false)));
    }

    public function publish(int $runId): void
    {
        if (! self::enabled()) {
            return;
        }

        $now = CarbonImmutable::now('UTC')->startOfSecond();
        $instant = $now->format('Y-m-d H:i:s');
        $run = $this->eligible($instant)->whereKey($runId)->first();
        if ($run === null) {
            return;
        }

        // Recheck all eligibility in the atomic update. No SQL lock is
        // held across Redis IO. The lease is retry timing, not worker ownership.
        $claimed = $this->eligible($instant)->whereKey($runId)->toBase()
            ->update(['initial_dispatch_not_before_utc' => $now->addSeconds(self::COOLDOWN_SECONDS)->format('Y-m-d H:i:s')]);
        if ($claimed !== 1) {
            return;
        }

        try {
            Bus::dispatch(new ExternalBackupStartObservationJob((int) $run->rule_id, $run->getRawOriginal('scheduled_at_utc')));
        } catch (Exception) {
            throw new RuntimeException('F02 initial queue dispatch failed after occurrence reservation.');
        }
    }

    public function reconcile(): void
    {
        if (! self::enabled()) {
            return;
        }

        try {
            $size = Queue::connection('redis_external_backups')->size('ExternalBackupChecks');
        } catch (Exception) {
            Log::warning('Strict external backup initial queue unavailable.');

            return;
        }

        $budget = min(self::BATCH_LIMIT, self::QUEUE_HIGH_WATER - $size);
        if ($budget <= 0) {
            return;
        }

        $runs = $this->eligible(CarbonImmutable::now('UTC')->startOfSecond()->format('Y-m-d H:i:s'))
            ->orderBy('deadline_at_utc')
            ->orderBy('id')
            ->limit($budget)
            ->get(['id']);

        foreach ($runs as $run) {
            try {
                $this->publish((int) $run->id);
            } catch (RuntimeException) {
                Log::warning('Strict external backup initial dispatch unavailable.', ['run_id' => $run->id]);

                return;
            }
        }
    }
}
