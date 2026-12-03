<?php

namespace App\Services\ExternalBackups;

use App\Models\ExternalBackupRule;
use Carbon\CarbonImmutable;
use Cron\CronExpression;
use DateTimeZone;
use DomainException;
use Exception;
use Illuminate\Database\Eloquent\ModelNotFoundException;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Log;
use InvalidArgumentException;

/**
 * Reserve a bounded set of real UTC cron minutes and advance the checkpoint
 * in one transaction. The existing initial reconciler publishes after commit.
 * Supported lifecycle changes serialize on rule -> task. A fingerprint
 * cannot establish that no out-of-band edit occurred during an outage.
 */
final class ExternalBackupScheduleRecovery
{
    public function __construct(
        private readonly ExternalBackupCatchUpPlan $planner,
        private readonly ExternalBackupOccurrenceClaimService $claimer
    ) {}

    public static function enabled(): bool
    {
        $epoch = config('external-backups.catchup_epoch', '');

        return config('external-backups.runtime_enabled', false) === true
            && config('external-backups.queue_enabled', false) === true
            && config('external-backups.catchup_enabled', false) === true
            && ExternalBackupOperationalPolicy::runtimeAllowed()
            && ! config('rConfig.is_demo', false)
            && is_string($epoch) && preg_match('/\A[A-Za-z0-9._-]{1,64}\z/D', $epoch) === 1;
    }

    public function reserve(int $ruleId): void
    {
        if (! self::enabled()) {
            return;
        }

        $minute = CarbonImmutable::now('UTC')->startOfMinute();
        try {
            $result = DB::transaction(function () use ($ruleId, $minute): ?array {
                $rule = ExternalBackupRule::query()->whereKey($ruleId)->lockForUpdate()->firstOrFail();
                $task = $rule->task()->lockForUpdate()->firstOrFail();
                $activation = $rule->getRawOriginal('activated_at_utc');
                if (! $rule->enabled || ! is_string($activation) || $task->is_paused || $task->is_system
                    || $task->task_command !== 'rconfig:check-external-backup'
                    || $task->device()->pluck('devices.id')->map(static fn ($id): int => (int) $id)->all() !== [(int) $rule->device_id]) {
                    return null;
                }

                $activated = $this->storedMinute($activation);
                if ($activated->greaterThan($minute)) {
                    return null;
                }

                $cron = implode(' ', $task->task_cron);
                if (count($task->task_cron) !== 5 || ! CronExpression::isValidExpression($cron)) {
                    throw new DomainException('Invalid strict recovery cron.');
                }
                try {
                    $timezone = (new DateTimeZone((string) config('app.timezone', 'UTC')))->getName();
                } catch (Exception) {
                    throw new DomainException('Invalid strict recovery timezone.');
                }

                // Include conservative change detection, including updated_at.
                // Exclude the cursor itself, and do not touch updated_at below.
                $attributes = $rule->getRawOriginal();
                unset($attributes['scheduler_checked_minute_utc'], $attributes['scheduler_revision']);
                $taskAttributes = $task->getRawOriginal();
                ksort($attributes, SORT_STRING);
                ksort($taskAttributes, SORT_STRING);
                $revision = hash('sha256', serialize([$attributes, $taskAttributes, $timezone, config('external-backups.catchup_epoch')]));
                $previous = $rule->getRawOriginal('scheduler_checked_minute_utc');
                $checked = $previous === null ? null : $this->storedMinute($previous);
                $sameRevision = $rule->getRawOriginal('scheduler_revision') === $revision;
                $plan = $this->planner->plan(new CronExpression($cron), $timezone, $minute, $activated, $checked, $sameRevision);

                if ($checked !== null && $checked->equalTo($minute) && $sameRevision) {
                    return null;
                }

                foreach ($plan['due'] as $candidate) {
                    $this->claimer->claimRecovered($ruleId, $candidate, $minute);
                }

                // If lock contention or a clock adjustment crosses the tick,
                // roll back all claims and let the next tick reconsider them.
                if (! self::enabled() || ! CarbonImmutable::now('UTC')->startOfMinute()->equalTo($minute)) {
                    throw new DomainException('Strict recovery tick changed during reservation.');
                }

                DB::table('external_backup_rules')->where('id', $ruleId)->update([
                    'scheduler_checked_minute_utc' => $minute->format('Y-m-d H:i:s'),
                    'scheduler_revision' => $revision,
                ]);

                if (! CarbonImmutable::now('UTC')->startOfMinute()->equalTo($minute)) {
                    throw new DomainException('Strict recovery tick changed during checkpoint write.');
                }

                return $plan;
            }, 3);
        } catch (DomainException|InvalidArgumentException|ModelNotFoundException) {
            Log::warning('Strict external backup catch-up refused a rule.', ['rule_id' => $ruleId]);

            return;
        }

        if ($result !== null && $result['omitted_from'] !== null && $result['omitted_through'] !== null) {
            Log::warning('Strict external backup catch-up window exceeded.', [
                'rule_id' => $ruleId,
                'omitted_from_utc' => $result['omitted_from']->format('Y-m-d H:i:s'),
                'omitted_through_utc' => $result['omitted_through']->format('Y-m-d H:i:s'),
            ]);
        }
    }

    private function storedMinute(mixed $raw): CarbonImmutable
    {
        if (! is_string($raw) || preg_match('/\A\d{4}-\d{2}-\d{2} \d{2}:\d{2}:00\z/D', $raw) !== 1) {
            throw new DomainException('Invalid strict scheduler checkpoint or activation.');
        }
        try {
            $minute = CarbonImmutable::createFromFormat('!Y-m-d H:i:s', $raw, 'UTC');
        } catch (Exception) {
            throw new DomainException('Invalid strict scheduler checkpoint or activation.');
        }
        if ($minute === false || $minute->format('Y-m-d H:i:s') !== $raw) {
            throw new DomainException('Invalid strict scheduler checkpoint or activation.');
        }

        return $minute;
    }
}
