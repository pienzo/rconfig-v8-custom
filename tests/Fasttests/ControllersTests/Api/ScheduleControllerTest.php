<?php

use App\Http\Controllers\Api\ScheduleController;
use Illuminate\Console\Scheduling\Schedule;

test('list returns json with scheduled tasks', function () {
    $controller = new ScheduleController;
    $response = $controller->list();

    expect($response->getStatusCode())->toEqual(200);

    $data = json_decode($response->getContent(), true);

    expect($data['success'])->toBeTrue();
    expect($data)->toHaveKey('scheduled_tasks');
    expect($data['scheduled_tasks'])->toBeArray();
});

test('list includes timezone information', function () {
    $controller = new ScheduleController;

    $response = $controller->list();
    $data = json_decode($response->getContent(), true);

    if (! empty($data['scheduled_tasks'])) {
        $task = $data['scheduled_tasks'][0];
        expect($task['timezone'])->not->toBeEmpty();
    } else {
        expect(true)->toBeTrue(); // No tasks to test
    }
});

test('list exposes the same next run with an explicit UTC offset without changing the legacy field', function () {
    $event = new class
    {
        public string $command = 'synthetic:schedule';
        public string $expression = '30 2 * * 6';
        public string $description = 'Synthetic schedule';
        public string $timezone = 'Europe/Rome';
        public int $calls = 0;

        public function nextRunDate(): DateTimeImmutable
        {
            $this->calls++;

            return new DateTimeImmutable('2026-10-25T02:30:00+02:00');
        }
    };
    $schedule = Mockery::mock(Schedule::class);
    $schedule->shouldReceive('events')->once()->andReturn([$event]);
    app()->instance(Schedule::class, $schedule);

    $response = (new ScheduleController)->list();
    $data = json_decode($response->getContent(), true);
    expect($response->getStatusCode())->toBe(200);
    expect($event->calls)->toBe(1);
    expect($data['scheduled_tasks'][0])->toMatchArray([
        'next_run' => '2026-10-25 02:30:00',
        'next_run_iso' => '2026-10-25T02:30:00+02:00',
        'timezone' => 'Europe/Rome',
    ]);
});

test('list labels the strict external backup minute tick without predicting a backup time', function () {
    $event = new class
    {
        public string $command = 'synthetic:schedule';
        public string $expression = '* * * * *';
        public string $description = 'f02-external-backup-42';
        public string $timezone = 'UTC';

        public function nextRunDate(): DateTimeImmutable
        {
            return new DateTimeImmutable('2026-10-25T01:30:00+00:00');
        }
    };
    $schedule = Mockery::mock(Schedule::class);
    $schedule->shouldReceive('events')->once()->andReturn([$event]);
    app()->instance(Schedule::class, $schedule);

    $response = (new ScheduleController)->list();
    $data = json_decode($response->getContent(), true);
    expect($response->getStatusCode())->toBe(200);
    expect($data['scheduled_tasks'][0])->toMatchArray([
        'description' => 'f02-external-backup-42 — minute tick (cron-filtered; not next backup time)',
        'expression' => '* * * * *',
        'timezone' => 'UTC',
        'next_run_iso' => '2026-10-25T01:30:00+00:00',
    ]);
});
