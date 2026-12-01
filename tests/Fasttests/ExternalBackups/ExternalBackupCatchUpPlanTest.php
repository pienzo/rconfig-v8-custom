<?php

use App\Services\ExternalBackups\ExternalBackupCatchUpPlan;
use Carbon\CarbonImmutable;
use Cron\CronExpression;

test('strict catch-up seeds current minute and never invents history across revision changes', function () {
    $plan = new ExternalBackupCatchUpPlan;
    $minute = CarbonImmutable::parse('2026-12-01 10:00:00', 'UTC');
    $activation = $minute->subDay();
    $cron = new CronExpression('* * * * *');
    foreach ([null, $minute->subMinutes(3)] as $checkpoint) {
        $result = $plan->plan($cron, 'UTC', $minute, $activation, $checkpoint, false);
        expect($result['due'])->toEqual([$minute]);
        expect($result['omitted_from'])->toBeNull();
        expect($result['omitted_through'])->toBeNull();
    }
    expect($plan->plan($cron, 'UTC', $minute, $activation, $minute, true)['due'])->toBe([]);
    expect($plan->plan($cron, 'UTC', $minute, $minute->addMinute(), null, false)['due'])->toBe([]);
});

test('strict catch-up clips gap and activation without rechecking the checkpoint minute', function () {
    $plan = new ExternalBackupCatchUpPlan;
    $minute = CarbonImmutable::parse('2026-12-01 10:00:00', 'UTC');
    $cron = new CronExpression('* * * * *');
    $gap = $plan->plan($cron, 'UTC', $minute, $minute->subHour(), $minute->subMinutes(20), true);
    expect($gap['due'])->toEqual(array_map(static fn (int $offset) => $minute->subMinutes($offset), [4, 3, 2, 1, 0]));
    expect($gap['omitted_from'])->toEqual($minute->subMinutes(19));
    expect($gap['omitted_through'])->toEqual($minute->subMinutes(5));
    $recent = $plan->plan($cron, 'UTC', $minute, $minute->subMinutes(2), $minute->subMinutes(20), true);
    expect($recent['due'])->toEqual([$minute->subMinutes(2), $minute->subMinute(), $minute]);
    expect($recent['omitted_from'])->toBeNull();
    expect($recent['omitted_through'])->toBeNull();
    expect($plan->plan(new CronExpression('*/2 * * * *'), 'UTC', $minute, $minute->subHour(), $minute->subMinutes(3), true)['due'])
        ->toEqual([$minute->subMinutes(2), $minute]);
});

test('strict catch-up handles real DST minutes independently', function () {
    $plan = new ExternalBackupCatchUpPlan;
    $spring = CarbonImmutable::parse('2026-03-29 01:02:00', 'UTC');
    $springResult = $plan->plan(new CronExpression('0 2 * * *'), 'Europe/Rome', $spring, $spring->subDay(), $spring->subMinutes(5), true);
    expect($springResult['due'])->toBe([]);

    $first = CarbonImmutable::parse('2026-10-25 00:31:00', 'UTC');
    $second = $first->addHour();
    $cron = new CronExpression('30 2 * * *');
    $activation = $first->subDay();
    expect($plan->plan($cron, 'Europe/Rome', $first, $activation, $first->subMinutes(2), true)['due'])->toEqual([$first->subMinute()]);
    expect($plan->plan($cron, 'Europe/Rome', $second, $activation, $second->subMinutes(2), true)['due'])->toEqual([$second->subMinute()]);
});

test('strict catch-up rejects clock regression and imprecise minutes', function () {
    $plan = new ExternalBackupCatchUpPlan;
    $minute = CarbonImmutable::parse('2026-12-01 10:00:00', 'UTC');
    $cron = new CronExpression('* * * * *');
    expect(fn () => $plan->plan($cron, 'UTC', $minute, $minute->subHour(), $minute->addMinute(), false))->toThrow(DomainException::class);
    expect(fn () => $plan->plan($cron, 'UTC', $minute->addSecond(), $minute->subHour(), null, false))->toThrow(DomainException::class);
    expect(fn () => $plan->plan($cron, 'UTC', $minute, $minute->subHour()->addMicrosecond(), null, false))->toThrow(DomainException::class);
});
