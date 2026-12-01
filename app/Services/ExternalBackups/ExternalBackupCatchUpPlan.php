<?php

namespace App\Services\ExternalBackups;

use Carbon\CarbonImmutable;
use Cron\CronExpression;
use DateTimeZone;
use DomainException;

/**
 * Pure bounded strict scheduler planning. No database or queue side effects.
 * A matching revision is supplied by a future locked checkpoint owner;
 * a fingerprint alone cannot prove absence of out-of-band configuration edits.
 */
final class ExternalBackupCatchUpPlan
{
    public const WINDOW_MINUTES = 5;

    /**
     * @return array{due: list<CarbonImmutable>, omitted_from: CarbonImmutable|null, omitted_through: CarbonImmutable|null}
     */
    public function plan(CronExpression $expression, string $timezone, CarbonImmutable $minute, CarbonImmutable $activation, ?CarbonImmutable $checkpoint, bool $sameRevision): array
    {
        $minute = $this->utcMinute($minute);
        $activation = $this->utcMinute($activation);
        $checkpoint = $checkpoint === null ? null : $this->utcMinute($checkpoint);
        $timezone = (new DateTimeZone($timezone))->getName();
        $result = ['due' => [], 'omitted_from' => null, 'omitted_through' => null];

        if ($checkpoint !== null && $checkpoint->greaterThan($minute)) {
            throw new DomainException('Strict catch-up clock moved backwards.');
        }

        if ($activation->greaterThan($minute)) {
            return $result;
        }

        $start = $minute;
        if ($checkpoint !== null && $sameRevision) {
            $start = $checkpoint->addMinute();
            if ($start->lessThan($activation)) {
                $start = $activation;
            }
            $earliest = $minute->subMinutes(self::WINDOW_MINUTES - 1);
            if ($start->lessThan($earliest)) {
                $result['omitted_from'] = $start;
                $result['omitted_through'] = $earliest->subMinute();
                $start = $earliest;
            }
        }

        for ($candidate = $start; $candidate->lessThanOrEqualTo($minute); $candidate = $candidate->addMinute()) {
            if (LocalBackupPresenceCronMinute::matches($expression, $candidate, $timezone)) {
                $result['due'][] = $candidate;
            }
        }

        return $result;
    }

    private function utcMinute(CarbonImmutable $instant): CarbonImmutable
    {
        $utc = $instant->utc();
        if ($utc->getTimestamp() < 0 || ! $utc->equalTo($utc->startOfMinute())) {
            throw new DomainException('Strict catch-up requires exact UTC minutes.');
        }

        return $utc;
    }
}
