<?php

namespace App\Services\ExternalBackups;

use App\Jobs\ExternalBackupFollowUpObservationJob;
use App\Models\ExternalBackupCheckRun;
use Carbon\CarbonImmutable;
use Exception;
use Illuminate\Database\Eloquent\Builder;
use Illuminate\Support\Facades\Bus;
use Illuminate\Support\Facades\Log;
use Illuminate\Support\Facades\Queue;
use RuntimeException;

/**
 * At-least-once publication of the current strict SQL observation generation.
 * Cooldown belongs to one generation and is reset with the next observation.
 */
final class ExternalBackupFollowUpDispatch
{
    private const BATCH_LIMIT = 100;

    private const QUEUE_HIGH_WATER = 100;

    private const COOLDOWN_SECONDS = 55;

    public function __construct(private readonly ExternalBackupObservationPolicy $policy) {}

    /** @return Builder<ExternalBackupCheckRun> */
    private function eligible(string $instant): Builder
    {
        return ExternalBackupCheckRun::query()
            ->where('status', 'pending')
            ->whereNotNull('first_observed_at_utc')
            ->whereNotNull('last_observed_at_utc')
            ->whereNotNull('stability_baseline')
            ->whereColumn('last_observed_at_utc', '>=', 'scheduled_at_utc')
            ->whereColumn('last_observed_at_utc', '>=', 'first_observed_at_utc')
            ->where('last_observed_at_utc', '<=', $instant)
            ->where('deadline_at_utc', '>', $instant)
            ->where(fn ($query) => $query->whereNull('followup_dispatch_not_before_utc')->orWhere('followup_dispatch_not_before_utc', '<=', $instant))
            ->whereDoesntHave('receipt')
            ->whereHas('rule', fn ($rule) => $rule->where('enabled', true)
                ->where(fn ($query) => $query->whereNull('activated_at_utc')
                    ->orWhereColumn('activated_at_utc', '<=', 'external_backup_check_runs.scheduled_at_utc'))
                ->whereHas('task', fn ($task) => $task->where('task_command', 'rconfig:check-external-backup')
                    ->where('is_paused', false)));
    }

    public function publish(int $runId, string $generation): void
    {
        if (! ExternalBackupInitialDispatch::enabled()) {
            return;
        }

        $now = CarbonImmutable::now('UTC')->startOfSecond();
        $instant = $now->format('Y-m-d H:i:s');
        $run = $this->eligible($instant)->whereKey($runId)->where('last_observed_at_utc', $generation)->with('rule')->first();
        if ($run === null || $run->rule === null) {
            return;
        }
        $prior = CarbonImmutable::createFromFormat('!Y-m-d H:i:s', $generation, 'UTC');
        $deadline = CarbonImmutable::createFromFormat('!Y-m-d H:i:s', $run->getRawOriginal('deadline_at_utc'), 'UTC');
        $quiet = (int) $run->rule->quiet_seconds;
        if ($prior === false || $prior->format('Y-m-d H:i:s') !== $generation || $deadline === false
            || $quiet < 1 || $quiet > 3600 || $this->policy->readBaseline($run->stability_baseline, $prior->getTimestamp()) === null) {
            return;
        }

        $due = $prior->addSeconds($quiet);
        if ($due->lessThan($now)) {
            $due = $now;
        }
        if ($due->greaterThanOrEqualTo($deadline)) {
            return;
        }

        // Recheck identity and eligibility in the CAS. No lock spans Redis IO.
        $claimed = $this->eligible($instant)->whereKey($runId)
            ->where('last_observed_at_utc', $generation)
            ->where('deadline_at_utc', '>', $due->format('Y-m-d H:i:s'))
            ->whereHas('rule', fn ($rule) => $rule->where('quiet_seconds', $quiet))
            ->toBase()->update(['followup_dispatch_not_before_utc' => $due->addSeconds(self::COOLDOWN_SECONDS)->format('Y-m-d H:i:s')]);
        if ($claimed !== 1) {
            return;
        }

        try {
            Bus::dispatch((new ExternalBackupFollowUpObservationJob($runId, [], $generation))->delay($due));
        } catch (Exception) {
            throw new RuntimeException('F02 follow-up queue dispatch failed after generation reservation.');
        }
    }

    public function reconcile(): void
    {
        if (! ExternalBackupInitialDispatch::enabled()) {
            return;
        }

        try {
            $size = Queue::connection('redis_external_backups')->size('ExternalBackupChecks');
        } catch (Exception) {
            Log::warning('Strict external backup follow-up queue unavailable.');

            return;
        }

        $budget = min(self::BATCH_LIMIT, self::QUEUE_HIGH_WATER - $size);
        if ($budget <= 0) {
            return;
        }

        $runs = $this->eligible(CarbonImmutable::now('UTC')->startOfSecond()->format('Y-m-d H:i:s'))
            ->orderBy('deadline_at_utc')->orderBy('id')->limit($budget)->get(['id', 'last_observed_at_utc']);
        foreach ($runs as $run) {
            try {
                $this->publish((int) $run->id, $run->getRawOriginal('last_observed_at_utc'));
            } catch (RuntimeException) {
                Log::warning('Strict external backup follow-up dispatch unavailable.', ['run_id' => $run->id]);

                return;
            }
        }
    }
}
