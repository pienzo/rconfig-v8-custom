<?php

namespace App\Services\ExternalBackups;

use Carbon\CarbonImmutable;
use Cron\CronExpression;
use DateTimeImmutable;
use DateTimeZone;

/**
 * Match the actual local calendar minute, not a DST-adjusted next run.
 * The UTC projection is only a comparison value; never persist it.
 */
final class LocalBackupPresenceCronMinute
{
    public static function matches(CronExpression $expression, CarbonImmutable $instant, string $timezone): bool
    {
        $local = $instant->setTimezone(new DateTimeZone($timezone));
        $wallMinute = new DateTimeImmutable($local->format('Y-m-d H:i:00'), new DateTimeZone('UTC'));

        return $expression->isDue($wallMinute, 'UTC');
    }
}
