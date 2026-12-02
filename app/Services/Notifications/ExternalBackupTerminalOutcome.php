<?php

namespace App\Services\Notifications;

use Carbon\CarbonImmutable;
use Illuminate\Database\Query\Builder;
use Illuminate\Support\Facades\DB;

/**
 * Shared persisted outcome boundary for reconciliation, rendering and intent
 * creation. A terminal label alone is not evidence of a valid outcome.
 */
final class ExternalBackupTerminalOutcome
{
    public const UNOBSERVED_REASONS = ['scheduler_missed_deadline', 'observation_missed_deadline'];

    public static function query(): Builder
    {
        $now = CarbonImmutable::now('UTC')->format('Y-m-d H:i:s');

        return DB::table('external_backup_check_runs as runs')
            ->where('runs.scheduled_at_utc', '>=', '1970-01-01 00:00:00')
            ->whereColumn('runs.deadline_at_utc', '>', 'runs.scheduled_at_utc')
            ->where(function (Builder $query) use ($now): void {
                $query->where(function (Builder $observed) use ($now): void {
                    $observed->whereColumn('runs.first_observed_at_utc', '>=', 'runs.scheduled_at_utc')
                        ->whereColumn('runs.last_observed_at_utc', '>=', 'runs.first_observed_at_utc')
                        ->where('runs.last_observed_at_utc', '<=', $now)
                        ->where(function (Builder $outcomes): void {
                            $outcomes->where(function (Builder $success): void {
                                $success->whereRaw('CAST(runs.status AS BINARY) = ?', ['success'])
                                    ->whereRaw('CAST(runs.reason AS BINARY) = ?', ['verified_file_receipt'])
                                    ->whereNotNull('runs.matched_filename')
                                    ->whereNotIn('runs.matched_filename', ['', '.', '..'])
                                    ->whereColumn('runs.last_observed_at_utc', '>', 'runs.first_observed_at_utc')
                                    ->whereColumn('runs.last_observed_at_utc', '<', 'runs.deadline_at_utc')
                                    ->whereExists(function (Builder $receipt): void {
                                        $receipt->selectRaw('1')->from('external_backup_file_receipts as receipts')
                                            ->whereColumn('receipts.check_run_id', 'runs.id')
                                            ->whereColumn('receipts.device_id', 'runs.device_id')
                                            ->whereColumn('receipts.accepted_at_utc', 'runs.last_observed_at_utc');
                                    });
                            })->orWhere(function (Builder $failed): void {
                                $failed->whereRaw('CAST(runs.status AS BINARY) = ?', ['failed'])
                                    ->whereIn(DB::raw('CAST(runs.reason AS BINARY)'), [
                                        'missing', 'stale', 'undersized', 'unstable', 'invalid_timestamp',
                                        'requires_safe_open', 'access', 'unsafe_file', 'invalid_pattern', 'deadline_elapsed',
                                    ])
                                    ->whereColumn('runs.last_observed_at_utc', '>=', 'runs.deadline_at_utc')
                                    ->whereNotExists(function (Builder $receipt): void {
                                        $receipt->selectRaw('1')->from('external_backup_file_receipts as receipts')
                                            ->whereColumn('receipts.check_run_id', 'runs.id');
                                    });
                            });
                        });
                })->orWhere(function (Builder $missed) use ($now): void {
                    $missed->whereRaw('CAST(runs.status AS BINARY) = ?', ['failed'])
                        ->whereIn(DB::raw('CAST(runs.reason AS BINARY)'), self::UNOBSERVED_REASONS)
                        ->where('runs.deadline_at_utc', '<=', $now)
                        ->whereNull('runs.first_observed_at_utc')
                        ->whereNull('runs.last_observed_at_utc')
                        ->whereNull('runs.matched_filename')
                        ->whereNull('runs.stability_baseline')
                        ->whereNull('runs.initial_dispatch_not_before_utc')
                        ->whereNull('runs.followup_dispatch_not_before_utc')
                        ->whereNotExists(function (Builder $receipt): void {
                            $receipt->selectRaw('1')->from('external_backup_file_receipts as receipts')
                                ->whereColumn('receipts.check_run_id', 'runs.id');
                        });
                });
            });
    }
}
