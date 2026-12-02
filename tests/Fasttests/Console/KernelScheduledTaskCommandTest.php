<?php

use App\Jobs\ExternalBackupStartObservationJob;
use App\Models\Device;
use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupRule;
use App\Models\Task;
use App\Services\ExternalBackups\LocalBackupPresenceOccurrenceClaim;
use Carbon\CarbonImmutable;
use Illuminate\Console\Scheduling\Event;
use Illuminate\Console\Scheduling\Schedule;
use Illuminate\Support\Collection;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Log;
use Illuminate\Support\Facades\Queue;

beforeEach(function () {
    $this->beginTransaction();
});

afterEach(function () {
    $this->rollBackTransaction();
});

/**
 * Rebuild the schedule so Kernel::schedule() reads the tasks table as the test left it.
 *
 * @return Collection<int, Event>
 */
function scheduledTaskCommandEvents(): Collection
{
    app()->forgetInstance(Schedule::class);

    return collect(app(Schedule::class)->events());
}

/**
 * @return Collection<int, Event>
 */
function scheduledEventsForTask(int $taskId): Collection
{
    return scheduledTaskCommandEvents()->filter(
        fn (Event $event) => preg_match('/(^|\\s)' . $taskId . '(\\s|$)/', (string) $event->command) === 1
    );
}

test('schedules every supported task command as the download task command with the task id', function (string $command) {
    $task = Task::factory()->create([
        'task_command' => $command,
        'task_cron' => '15 3 * * *',
        'is_paused' => 0,
    ]);

    $events = scheduledEventsForTask($task->id);

    expect($events)->toHaveCount(1);
    expect($events->first()->command)->toEndWith(' rconfig:download-task ' . $task->id);
    expect($events->first()->expression)->toBe('15 3 * * *');
})->with([
    'rconfig:download-device',
    'rconfig:download-category',
    'rconfig:download-tag',
    'rconfig:download-task',
]);

test('does not schedule a stored task with an unsupported task command', function (string $command) {
    Log::spy();

    $task = Task::factory()->create([
        'task_command' => $command,
        'task_cron' => '* * * * *',
        'is_paused' => 0,
    ]);

    expect(scheduledEventsForTask($task->id))->toBeEmpty();
    expect(scheduledTaskCommandEvents()->filter(
        fn (Event $event) => str_contains((string) $event->command, 'scheduled-task-marker') || str_contains((string) $event->command, ' about')
    ))->toBeEmpty();

    Log::shouldHaveReceived('warning')
        ->withArgs(fn (string $message, array $context) => $context['task_id'] === $task->id)
        ->atLeast()->once();
})->with([
    'command with appended shell text' => ['rconfig:download-device;echo scheduled-task-marker'],
    'other artisan command' => ['about'],
    'unknown command with argument' => ['rconfig:download-device scheduled-task-marker'],
]);

test('does not schedule a paused task', function () {
    $task = Task::factory()->create([
        'task_command' => 'rconfig:download-device',
        'is_paused' => 1,
    ]);

    expect(scheduledEventsForTask($task->id))->toBeEmpty();
});

test('pause migration pauses only tasks with an unsupported task command', function () {
    Log::spy();

    $supported = Task::factory()->create(['task_command' => 'rconfig:download-tag', 'is_paused' => 0]);
    $unsupported = Task::factory()->create(['task_command' => 'rconfig:download-tag;id', 'is_paused' => 0]);
    DB::table('tasks')->where('id', $unsupported->id)->update(['task_command' => 'rconfig:download-tag;id']);

    $migration = require database_path('migrations/2026_11_06_161252_pause_tasks_with_unsupported_task_command.php');
    $migration->up();

    expect((bool) $supported->fresh()->is_paused)->toBeFalse();
    expect((bool) $unsupported->fresh()->is_paused)->toBeTrue();
    expect(Task::find($unsupported->id))->not->toBeNull();

    Log::shouldHaveReceived('warning')
        ->withArgs(fn (string $message, array $context) => $context['task_id'] === $unsupported->id)
        ->once();
});

test('local presence tasks never fall through to native download scheduling', function (bool $enabled) {
    config([
        'local-backup-presence.runtime_enabled' => $enabled,
        'local-backup-presence.queue_enabled' => $enabled,
    ]);
    Log::spy();
    $task = Task::factory()->create([
        'task_command' => LocalBackupPresenceOccurrenceClaim::TASK_COMMAND,
        'task_cron' => '* * * * *',
        'is_paused' => 0,
    ]);

    expect(scheduledEventsForTask($task->id))->toBeEmpty();
    Log::shouldNotHaveReceived('warning', [
        Mockery::any(),
        Mockery::on(fn ($context) => is_array($context) && ($context['task_id'] ?? null) === $task->id),
    ]);
})->with([false, true]);

test('local presence reservation scheduler requires all three gates and is never registered in demo', function () {
    $events = fn () => scheduledTaskCommandEvents()->filter(
        fn (Event $event) => $event->description === 'f02-local-presence-reserve-due'
    );
    expect($events())->toBeEmpty();

    config([
        'local-backup-presence.runtime_enabled' => true,
        'local-backup-presence.queue_enabled' => true,
        'rConfig.is_demo' => false,
    ]);
    expect($events())->toBeEmpty();

    config(['local-backup-presence.scheduler_enabled' => true]);
    expect($events())->toHaveCount(1);
    expect($events()->first()->expression)->toBe('* * * * *');

    config(['rConfig.is_demo' => true]);
    expect($events())->toBeEmpty();
});

test('pending reconciliation scheduler is separately gated and absent in demo', function () {
    $events = fn () => scheduledTaskCommandEvents()->filter(
        fn (Event $event) => $event->description === 'f02-local-presence-reconcile-pending'
    );
    config([
        'local-backup-presence.runtime_enabled' => true,
        'local-backup-presence.queue_enabled' => true,
        'local-backup-presence.scheduler_enabled' => true,
        'rConfig.is_demo' => false,
    ]);
    expect($events())->toBeEmpty();
    config(['local-backup-presence.dispatch_enabled' => true]);
    expect($events())->toHaveCount(1);
    expect($events()->first()->expression)->toBe('* * * * *');
    config(['rConfig.is_demo' => true]);
    expect($events())->toBeEmpty();
});

test('manual presence reconciliation is separately gated and follows scheduled reconciliation', function () {
    $events = fn () => scheduledTaskCommandEvents()->filter(
        fn (Event $event) => $event->description === 'f02-local-presence-reconcile-manual'
    );
    config([
        'local-backup-presence.runtime_enabled' => true,
        'local-backup-presence.queue_enabled' => true,
        'local-backup-presence.scheduler_enabled' => true,
        'local-backup-presence.dispatch_enabled' => true,
        'local-backup-presence.manual_probe_enabled' => true,
        'local-backup-presence.manual_dispatch_enabled' => false,
        'rConfig.is_demo' => false,
    ]);
    expect($events())->toBeEmpty();
    config(['local-backup-presence.manual_dispatch_enabled' => true]);
    expect($events())->toHaveCount(1);
    expect($events()->first()->expression)->toBe('* * * * *');
    $names = scheduledTaskCommandEvents()->pluck('description')->all();
    expect(array_search('f02-local-presence-reconcile-manual', $names, true))
        ->toBeGreaterThan(array_search('f02-local-presence-reconcile-pending', $names, true));
    config(['rConfig.is_demo' => true]);
    expect($events())->toBeEmpty();
});

test('strict scheduler matches actual local wall minutes and preserves UTC job identity', function (array $ticks, array $expected) {
    $oldTimezone = config('app.timezone');
    $oldRuntime = config('external-backups.runtime_enabled');
    $oldQueue = config('external-backups.queue_enabled');
    $previousTimezone = date_default_timezone_get();
    config([
        'app.timezone' => 'Europe/Rome',
        'external-backups.runtime_enabled' => true,
        'external-backups.queue_enabled' => true,
    ]);
    date_default_timezone_set('Europe/Rome');
    Queue::fake();
    try {
        $device = Device::factory()->create();
        $task = Task::factory()->create([
            'task_command' => 'rconfig:check-external-backup',
            'task_cron' => '30 2 * * *',
            'is_paused' => 0,
        ]);
        $rule = ExternalBackupRule::create([
            'task_id' => $task->id,
            'device_id' => $device->id,
            'pattern_mode' => 'glob',
            'filename_pattern' => 'synthetic.cfg',
            'enabled' => true,
        ]);
        foreach ($ticks as $tick) {
            CarbonImmutable::setTestNow(CarbonImmutable::parse($tick, 'UTC'));
            $events = scheduledTaskCommandEvents()->filter(
                fn (Event $event) => $event->description === 'f02-external-backup-' . $rule->id
            );
            expect($events)->toHaveCount(1);
            $event = $events->first();
            expect($event->expression)->toBe('* * * * *');
            expect($event->isDue(app()))->toBeTrue();
            expect($event->filtersPass(app()))->toBe(in_array($tick, $expected, true));
            if ($event->filtersPass(app())) {
                $event->run(app());
            }
        }
        Queue::assertPushed(ExternalBackupStartObservationJob::class, count($expected));
        $actual = Queue::pushed(ExternalBackupStartObservationJob::class)
            ->map(static fn (ExternalBackupStartObservationJob $job): array => [$job->ruleId, $job->scheduledAtUtc, $job->queue, $job->connection])
            ->all();
        expect($actual)->toBe(array_map(static fn (string $tick): array => [$rule->id, $tick, 'ExternalBackupChecks', 'redis_external_backups'], $expected));
        $runs = ExternalBackupCheckRun::where('rule_id', $rule->id)->orderBy('scheduled_at_utc')->get();
        expect($runs->map(static fn (ExternalBackupCheckRun $run) => $run->getRawOriginal('scheduled_at_utc'))->all())->toBe($expected);
        foreach ($runs as $run) {
            expect($run->status)->toBe('pending');
            expect($run->last_observed_at_utc)->toBeNull();
        }

        $task->update(['is_paused' => 1]);
        expect(scheduledTaskCommandEvents()->where('description', 'f02-external-backup-' . $rule->id))->toBeEmpty();
        $task->update(['is_paused' => 0]);
        $rule->update(['enabled' => false]);
        expect(scheduledTaskCommandEvents()->where('description', 'f02-external-backup-' . $rule->id))->toBeEmpty();
        $rule->update(['enabled' => true]);
        $task->update(['task_cron' => 'invalid cron']);
        expect(scheduledTaskCommandEvents()->where('description', 'f02-external-backup-' . $rule->id))->toBeEmpty();
        $task->update(['task_cron' => '30 2 * * *']);
        config(['app.timezone' => 'Invalid/Timezone']);
        expect(scheduledTaskCommandEvents()->where('description', 'f02-external-backup-' . $rule->id))->toBeEmpty();
        config(['app.timezone' => 'Europe/Rome', 'external-backups.queue_enabled' => false]);
        expect(scheduledTaskCommandEvents()->where('description', 'f02-external-backup-' . $rule->id))->toBeEmpty();
    } finally {
        CarbonImmutable::setTestNow();
        date_default_timezone_set($previousTimezone);
        config([
            'app.timezone' => $oldTimezone,
            'external-backups.runtime_enabled' => $oldRuntime,
            'external-backups.queue_enabled' => $oldQueue,
        ]);
        app()->forgetInstance(Schedule::class);
    }
})->with([
    'spring gap' => [
        ['2026-03-28 01:30:00', '2026-03-29 00:30:00', '2026-03-29 01:00:00', '2026-03-29 01:30:00', '2026-03-30 00:30:00'],
        ['2026-03-28 01:30:00', '2026-03-30 00:30:00'],
    ],
    'autumn fold' => [
        ['2026-10-25 00:29:00', '2026-10-25 00:30:00', '2026-10-25 01:29:00', '2026-10-25 01:30:00', '2026-10-25 02:30:00'],
        ['2026-10-25 00:30:00', '2026-10-25 01:30:00'],
    ],
]);

test('strict initial recovery event is gated and uses the UTC minute', function () {
    $events = fn () => scheduledTaskCommandEvents()->where('description', 'f02-reconcile-initial');
    config(['external-backups.runtime_enabled' => false, 'external-backups.queue_enabled' => true]);
    expect($events())->toBeEmpty();
    config(['external-backups.runtime_enabled' => true]);
    expect($events())->toHaveCount(1);
    expect($events()->first()->expression)->toBe('* * * * *');
    expect($events()->first()->timezone)->toBe('UTC');
    config(['external-backups.queue_enabled' => false]);
    expect($events())->toBeEmpty();
    config(['external-backups.runtime_enabled' => false]);
});

test('strict follow-up recovery is gated and uses the UTC minute', function () {
    $events = fn () => scheduledTaskCommandEvents()->where('description', 'f02-reconcile-followup');
    config(['external-backups.runtime_enabled' => false, 'external-backups.queue_enabled' => true]);
    expect($events())->toBeEmpty();
    config(['external-backups.runtime_enabled' => true, 'external-backups.queue_enabled' => false]);
    expect($events())->toBeEmpty();
    config(['external-backups.queue_enabled' => true]);
    $event = $events()->sole();
    expect($event->expression)->toBe('* * * * *');
    expect($event->timezone)->toBe('UTC');
    config(['external-backups.runtime_enabled' => false, 'external-backups.queue_enabled' => false]);
});

test('strict catch-up scheduler uses every minute only with opt-in epoch and genuine activation', function () {
    $old = config('external-backups');
    $oldDemo = config('rConfig.is_demo');
    $oldTimezone = config('app.timezone');
    Queue::fake();
    $minute = CarbonImmutable::parse('2026-12-01 10:01:00', 'UTC');
    CarbonImmutable::setTestNow($minute);
    try {
        config([
            'app.timezone' => 'UTC',
            'rConfig.is_demo' => false,
            'external-backups.runtime_enabled' => true,
            'external-backups.queue_enabled' => true,
            'external-backups.catchup_enabled' => true,
            'external-backups.catchup_epoch' => '',
        ]);
        $device = Device::factory()->create();
        $task = Task::factory()->create([
            'task_command' => 'rconfig:check-external-backup', 'task_cron' => '*/2 * * * *',
            'is_paused' => 0, 'is_system' => 0,
        ]);
        $task->device()->attach($device->id);
        $rule = ExternalBackupRule::create([
            'task_id' => $task->id, 'device_id' => $device->id,
            'pattern_mode' => 'glob', 'filename_pattern' => 'synthetic.cfg', 'enabled' => true,
        ]);
        $event = fn () => scheduledTaskCommandEvents()->where('description', 'f02-external-backup-' . $rule->id)->sole();
        expect($event()->filtersPass(app()))->toBeFalse();
        config(['external-backups.catchup_epoch' => 'ci-epoch-1']);
        expect($event()->filtersPass(app()))->toBeFalse(); // Legacy activation unknown.
        $rule->activated_at_utc = $minute->subHour()->format('Y-m-d H:i:s');
        $rule->save();
        $first = $event();
        expect($first->filtersPass(app()))->toBeTrue();
        $first->run(app());
        expect($rule->fresh()->getRawOriginal('scheduler_checked_minute_utc'))->toBe('2026-12-01 10:01:00');
        expect($rule->runs()->count())->toBe(0);
        CarbonImmutable::setTestNow($minute->addMinutes(2)); // 10:03, not due itself.
        $event()->run(app());
        expect($rule->runs()->sole()->getRawOriginal('scheduled_at_utc'))->toBe('2026-12-01 10:02:00');
        Queue::assertNothingPushed();
        config(['external-backups.catchup_enabled' => false]);
        expect($event()->filtersPass(app()))->toBeFalse();
    } finally {
        CarbonImmutable::setTestNow();
        config(['external-backups' => $old, 'rConfig.is_demo' => $oldDemo, 'app.timezone' => $oldTimezone]);
        app()->forgetInstance(Schedule::class);
    }
});
