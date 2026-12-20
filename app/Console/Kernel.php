<?php

namespace App\Console;

use App\Jobs\CheckForUpdateJob;
use App\Jobs\ExternalBackupExpirePendingJob;
use App\Jobs\RunSecurityChecksJob;
use App\Jobs\TaskDownloadRun;
use App\Models\ExternalBackupRule;
use App\Models\MonitoredScheduledTaskLogItems;
use App\Models\Task;
use App\Services\ExternalBackups\ExternalBackupFollowUpDispatch;
use App\Services\ExternalBackups\ExternalBackupInitialDispatch;
use App\Services\ExternalBackups\ExternalBackupScheduledDispatch;
use App\Services\ExternalBackups\ExternalBackupScheduleRecovery;
use App\Services\ExternalBackups\LocalBackupPresenceCronMinute;
use App\Services\ExternalBackups\LocalBackupPresenceManualReconciler;
use App\Services\ExternalBackups\LocalBackupPresenceOccurrenceClaim;
use App\Services\ExternalBackups\LocalBackupPresencePendingReconciler;
use App\Services\ExternalBackups\LocalBackupPresenceSchedulePlanner;
use App\Services\Notifications\ExternalBackupNotificationReconciler;
use App\Services\Notifications\LocalPresenceNotificationReconciler;
use App\Services\Notifications\NativeBackupNotificationReconciler;
use App\Traits\LogsTaskActivity;
use Carbon\CarbonImmutable;
use Cron\CronExpression;
use DateTimeZone;
use Exception;
use Illuminate\Console\Scheduling\Schedule;
use Illuminate\Foundation\Console\Kernel as ConsoleKernel;
use Illuminate\Support\Facades\Log;
use Illuminate\Support\Facades\Schema;
use Spatie\Health\Commands\RunHealthChecksCommand;
use Spatie\Health\Commands\ScheduleCheckHeartbeatCommand;
use Spatie\Health\Models\HealthCheckResultHistoryItem;

class Kernel extends ConsoleKernel
{
    use LogsTaskActivity;

    protected $schedule;

    /**
     * The Artisan commands provided by your application.
     *
     * @var array
     */
    protected $commands = [
        Commands\rconfigTagList::class,
        Commands\rconfigTagDownload::class,
        Commands\rconfigCatList::class,
        Commands\rconfigCatDownload::class,
        Commands\rconfigDeviceList::class,
        Commands\rconfigDeviceDownload::class,
        Commands\rconfigTaskList::class,
        Commands\rconfigTaskDownload::class,
    ];

    /**
     * Define the application's command schedule.
     *
     * @return void
     */
    protected function schedule(Schedule $schedule)
    {
        $this->schedule = $schedule;
        $strictMinute = CarbonImmutable::now('UTC')->startOfMinute();
        $strictDispatch = ExternalBackupInitialDispatch::enabled()
            && Schema::hasTable('external_backup_rules')
            && Schema::hasTable('external_backup_check_runs')
            && Schema::hasColumns('external_backup_check_runs', ['initial_dispatch_not_before_utc', 'stability_baseline', 'followup_dispatch_not_before_utc']);

        $strictCatchup = $strictDispatch && ExternalBackupScheduleRecovery::enabled()
            && Schema::hasColumns('external_backup_rules', ['scheduler_checked_minute_utc', 'scheduler_revision']);

        if (Schema::hasTable('tasks')) {
            // Get all tasks from the database
            $tasks = Task::all();

            // Go through each task to dynamically set them up.
            foreach ($tasks as $task) {

                // if task is_paused, skip it
                if ($task->is_paused) {
                    continue;
                }

                // Local presence has a separate lifecycle; never use native downloads.
                if ($task->task_command === LocalBackupPresenceOccurrenceClaim::TASK_COMMAND) {
                    continue;
                }

                // F02 has its own isolated queue and no native SSH/download job.
                if ($task->task_command === 'rconfig:check-external-backup') {
                    if ($strictDispatch) {
                        $rule = ExternalBackupRule::query()
                            ->where('task_id', $task->id)
                            ->where('enabled', true)
                            ->first();

                        if ($rule !== null) {
                            $cron = implode(' ', $task->task_cron);
                            $timezone = (string) config('app.timezone', 'UTC');
                            if (count($task->task_cron) !== 5 || ! CronExpression::isValidExpression($cron)) {
                                Log::warning('Strict external backup scheduler refused a cron expression.', ['rule_id' => $rule->id]);

                                continue;
                            }

                            try {
                                $timezone = (new DateTimeZone($timezone))->getName();
                            } catch (Exception) {
                                Log::warning('Strict external backup scheduler refused a timezone.', ['rule_id' => $rule->id]);

                                continue;
                            }

                            if ($strictCatchup && is_string($rule->getRawOriginal('activated_at_utc'))) {
                                // Evaluate every tick, including non-due current
                                // minutes, so historical due slots are recoverable.
                                $schedule->call(static function () use ($rule): void {
                                    app(ExternalBackupScheduleRecovery::class)->reserve((int) $rule->id);
                                })->name('f02-external-backup-' . $rule->id)->everyMinute()->timezone('UTC');

                                continue;
                            }

                            // Match real local wall minutes, including both autumn
                            // offsets, without fabricating a spring-gap occurrence.
                            $due = LocalBackupPresenceCronMinute::matches(new CronExpression($cron), $strictMinute, $timezone);
                            $schedule->call(static function () use ($rule, $strictMinute): void {
                                app(ExternalBackupScheduledDispatch::class)->reserveAndDispatch((int) $rule->id, $strictMinute);
                            })
                                ->name('f02-external-backup-' . $rule->id)
                                ->everyMinute()
                                ->timezone('UTC')
                                ->when(static fn (): bool => $due);
                        }
                    }

                    continue;
                }

                // Use the scheduler to add the task at its desired frequency
                $executionStartTime = microtime(true);
                $this->download_task($executionStartTime, $task);
            }
        }

        if (config('external-backups.runtime_enabled', false) && config('external-backups.queue_enabled', false)) {
            $schedule->job(new ExternalBackupExpirePendingJob, 'ExternalBackupChecks', 'redis_external_backups')
                ->name('f02-expire-pending')
                ->everyMinute();
        }

        if ($strictDispatch && Schema::hasTable('tasks')) {
            $schedule->call(static function (): void {
                app(ExternalBackupInitialDispatch::class)->reconcile();
            })->name('f02-reconcile-initial')->everyMinute()->timezone('UTC')->withoutOverlapping(2);
            $schedule->call(static function (): void {
                app(ExternalBackupFollowUpDispatch::class)->reconcile();
            })->name('f02-reconcile-followup')->everyMinute()->timezone('UTC')->withoutOverlapping(2);
        }

        if (LocalBackupPresenceSchedulePlanner::enabled()
            && Schema::hasTable('tasks')
            && Schema::hasTable('local_backup_presence_rules')
            && Schema::hasTable('local_backup_presence_runs')
            && (config('local-backup-presence.catchup_enabled', false) !== true
                || (Schema::hasColumn('local_backup_presence_rules', 'scheduler_checked_minute_utc')
                    && Schema::hasColumn('local_backup_presence_rules', 'scheduler_revision')))) {
            $schedule->call(static function (): void {
                app(LocalBackupPresenceSchedulePlanner::class)->reserveDue();
            })->name('f02-local-presence-reserve-due')->everyMinute()->withoutOverlapping(2);
        }

        if (LocalBackupPresencePendingReconciler::enabled()
            && Schema::hasTable('tasks')
            && Schema::hasTable('local_backup_presence_rules')
            && Schema::hasTable('local_backup_presence_runs')
            && Schema::hasColumn('local_backup_presence_runs', 'dispatch_not_before_utc')) {
            $schedule->call(static function (): void {
                app(LocalBackupPresencePendingReconciler::class)->enqueue();
            })->name('f02-local-presence-reconcile-pending')->everyMinute()->withoutOverlapping(2);
        }

        if (LocalBackupPresenceManualReconciler::enabled()
            && Schema::hasTable('local_backup_presence_activation_lock')
            && Schema::hasTable('local_backup_presence_manual_sessions')
            && Schema::hasColumn('local_backup_presence_manual_sessions', 'dispatch_not_before')) {
            $schedule->call(static function (): void {
                app(LocalBackupPresenceManualReconciler::class)->enqueue();
            })->name('f02-local-presence-reconcile-manual')->everyMinute()->withoutOverlapping(2);
        }

        if (config('custom-backup-notifications.enabled', false) === true) {
            $schedule->call(static function (): void {
                app(ExternalBackupNotificationReconciler::class)->enqueue();
            })->name('f03-reconcile-external-backup-notifications')->everyMinute()->withoutOverlapping(2);
            $schedule->call(static function (): void {
                app(LocalPresenceNotificationReconciler::class)->enqueue();
            })->name('f03-reconcile-local-presence-notifications')->everyMinute()->withoutOverlapping(2);
            $schedule->call(static function (): void {
                app(NativeBackupNotificationReconciler::class)->enqueue();
            })->name('f03-reconcile-native-backup-notifications')->everyMinute()->withoutOverlapping(2);
        }

        $schedule->command(RunHealthChecksCommand::class)->everyFiveMinutes();
        $schedule->command(ScheduleCheckHeartbeatCommand::class)->everyFiveMinutes();
        $schedule->command('queue:prune-batches --hours=48 --unfinished=72')->daily();
        $schedule->command('model:prune', ['--model' => MonitoredScheduledTaskLogItems::class])->daily();
        $schedule->command('model:prune', ['--model' => HealthCheckResultHistoryItem::class])->daily();
        $schedule->command('rconfig:data-purge --force-queue')->dailyAt('02:30')->withoutOverlapping();
        $this->schedule->command('rconfig:config-summaries-sync')->dailyAt('3:00');
        $schedule->job(new CheckForUpdateJob)->weeklyOn(6, '03:00')->withoutOverlapping();
        $this->scheduleSecurityReview();
    }

    /**
     * Daily Security Center run on Horizon. It shares the run lock with page runs. Never on the demo site.
     */
    private function scheduleSecurityReview(): void
    {
        if (config('rConfig.is_demo') || config('security-checks.schedule_enabled', true) === false) {
            return;
        }

        $this->schedule->job(RunSecurityChecksJob::scheduled(), (string) config('security-checks.queue', 'rConfigDefault'))
            ->name('security-review-daily-check')
            ->dailyAt((string) config('security-checks.schedule_time', '04:15'));
    }

    /**
     * Schedule a download task. Every supported task_command runs the fixed
     * rconfig:download-task command with the task id as its only argument.
     * A task with an unsupported task_command is skipped and logged.
     */
    private function download_task($executionStartTime, $task)
    {
        if (in_array($task->task_command, TaskDownloadRun::ALLOWED_TASK_COMMANDS, true) === false) {
            Log::warning('Scheduler skipped a task with an unsupported task command.', [
                'task_id' => $task->id,
                'task_command' => $task->task_command,
            ]);

            return;
        }

        $task->task_command = TaskDownloadRun::RUN_COMMAND;

        $this->schedule->command(TaskDownloadRun::RUN_COMMAND, [(int) $task->id])
            ->cron(implode(' ', $task->task_cron))
            ->before(function () use ($task) {
                $this->logTaskStarted($task->id);
            })
            ->appendOutputTo(storage_path() . '/logs/laravel.log')
            ->after(function () use ($task) {
                $logmsg = 'Task command "' . $task->task_command . ' ' . $task->id . '" was run with ID:' . $task->id;
                activityLogIt(__CLASS__, __FUNCTION__, 'info', $logmsg, 'cron_scheduler');
                $this->logTaskFinished($task->id);
            });
    }

    private function afterTaskRunActions($task, $executionStartTime)
    {
        $logmsg = 'Task command "' . $task->task_command . ' ' . $task->id . '" was run with ID:' . $task->id;
        $this->logTaskFinished($task->id);
        activityLogIt(__CLASS__, __FUNCTION__, 'info', $logmsg, 'cron_scheduler');
    }

    private function onTaskFailureActions($task, $executionStartTime)
    {
        $logmsg = 'Task command "' . $task->task_command . ' ' . $task->id . '" failed. See logs for more information.';
        $this->logTaskFailed($task->id);
        activityLogIt(__CLASS__, __FUNCTION__, 'info', $logmsg, 'cron_scheduler');
    }

    /**
     * Register the commands for the application.
     *
     * @return void
     */
    protected function commands()
    {
        $this->load(__DIR__ . '/Commands');

        require base_path('routes/console.php');
    }
}
