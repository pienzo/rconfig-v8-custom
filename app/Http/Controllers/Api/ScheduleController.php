<?php

namespace App\Http\Controllers\Api;

use App\Http\Controllers\Controller;
use Illuminate\Console\Scheduling\Schedule;

class ScheduleController extends Controller
{
    public function list()
    {
        try {
            // Get the schedule instance from the application container
            $schedule = app(Schedule::class);

            $events = collect($schedule->events())->map(function ($event) {
                $nextRun = $event->nextRunDate();
                $description = $event->description ?? 'No description';
                if (preg_match('/\Af02-external-backup-[0-9]+\z/', $description) === 1) {
                    $description .= ' — minute tick (cron-filtered; not next backup time)';
                }

                return [
                    'command' => $event->command ?? $event->getSummaryForDisplay(),
                    'expression' => $event->expression,
                    'description' => $description,
                    'next_run' => $nextRun->format('Y-m-d H:i:s'),
                    'next_run_iso' => $nextRun->format(DATE_ATOM),
                    'timezone' => $event->timezone ?? config('app.timezone'),
                ];
            });

            return response()->json([
                'success' => true,
                'scheduled_tasks' => $events,
            ]);
        } catch (\Exception $e) {
            return response()->json([
                'success' => false,
                'error' => $e->getMessage(),
            ], 500);
        }
    }
}
