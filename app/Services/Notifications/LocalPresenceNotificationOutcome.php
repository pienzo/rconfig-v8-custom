<?php

namespace App\Services\Notifications;

use App\Services\ExternalBackups\LocalBackupPresenceRunState;
use Carbon\CarbonImmutable;
use Illuminate\Database\Query\Builder;
use Illuminate\Support\Facades\DB;

/** Only scheduled metadata observations, never manual sessions or verified receipts. */
final class LocalPresenceNotificationOutcome
{
    public const PRESENT_REASONS = ['matching_file_observed', 'stable_matching_file_observed'];

    public const ABSENT_REASONS = ['directory_missing', 'no_matching_file', 'no_eligible_file', 'stability_deadline_elapsed'];

    public const SCAN_ERROR_REASONS = ['scan_failed', 'invalid_configuration', 'directory_identity_changed'];

    public static function query(): Builder
    {
        $now = CarbonImmutable::now('UTC')->format('Y-m-d H:i:s');

        return DB::table('local_backup_presence_runs as runs')
            ->where('runs.scheduled_at_utc', '>=', '1970-01-01 00:00:00')
            ->whereColumn('runs.deadline_at_utc', '>', 'runs.scheduled_at_utc')
            ->where('runs.scheduled_at_utc', '<=', $now)
            ->whereNotNull('runs.criteria_snapshot')
            ->whereNull('runs.directory_identity')
            ->whereNull('runs.stability_baseline')
            ->whereExists(function (Builder $rule): void {
                $rule->selectRaw('1')->from('local_backup_presence_rules as rules')
                    ->whereColumn('rules.id', 'runs.rule_id')
                    ->whereColumn('rules.device_id', 'runs.device_id');
            })
            ->where(function (Builder $evidence) use ($now): void {
                $evidence->where(function (Builder $observed) use ($now): void {
                    $observed->whereColumn('runs.first_observed_at_utc', '>=', 'runs.scheduled_at_utc')
                        ->whereColumn('runs.last_observed_at_utc', '>=', 'runs.first_observed_at_utc')
                        ->whereColumn('runs.last_observed_at_utc', '<', 'runs.deadline_at_utc')
                        ->where('runs.last_observed_at_utc', '<=', $now)
                        ->where(function (Builder $terminal) use ($now): void {
                            $terminal->where(function (Builder $present): void {
                                $present->whereRaw('CAST(runs.status AS BINARY) = ?', ['present'])
                                    ->whereIn(DB::raw('CAST(runs.reason AS BINARY)'), self::PRESENT_REASONS)
                                    ->whereNotNull('runs.matched_filename')
                                    ->whereNotIn('runs.matched_filename', ['', '.', '..']);
                            })->orWhere(function (Builder $absent) use ($now): void {
                                $absent->whereRaw('CAST(runs.status AS BINARY) = ?', ['absent'])
                                    ->whereIn(DB::raw('CAST(runs.reason AS BINARY)'), self::ABSENT_REASONS)
                                    ->where('runs.deadline_at_utc', '<=', $now)
                                    ->whereRaw('TIMESTAMPDIFF(SECOND, runs.last_observed_at_utc, runs.deadline_at_utc) <= ?', [LocalBackupPresenceRunState::FINAL_OBSERVATION_SECONDS])
                                    ->where(function (Builder $filename): void {
                                        $filename->whereNull('runs.matched_filename')
                                            ->orWhereRaw('CAST(runs.reason AS BINARY) = ?', ['stability_deadline_elapsed']);
                                    });
                            })->orWhere(function (Builder $error) use ($now): void {
                                $error->whereRaw('CAST(runs.status AS BINARY) = ?', ['error'])
                                    ->whereNull('runs.matched_filename')
                                    ->where(function (Builder $reason) use ($now): void {
                                        $reason->whereIn(DB::raw('CAST(runs.reason AS BINARY)'), self::SCAN_ERROR_REASONS)
                                            ->orWhere(function (Builder $expired) use ($now): void {
                                                $expired->where('runs.deadline_at_utc', '<=', $now)
                                                    ->where(function (Builder $kind): void {
                                                        $kind->whereRaw('CAST(runs.reason AS BINARY) = ?', ['scan_finished_after_deadline'])
                                                            ->orWhere(function (Builder $gap): void {
                                                                $gap->whereRaw('CAST(runs.reason AS BINARY) = ?', ['observation_gap_before_deadline'])
                                                                    ->whereRaw('TIMESTAMPDIFF(SECOND, runs.last_observed_at_utc, runs.deadline_at_utc) > ?', [LocalBackupPresenceRunState::FINAL_OBSERVATION_SECONDS]);
                                                            });
                                                    });
                                            });
                                    });
                            });
                        });
                })->orWhere(function (Builder $missed) use ($now): void {
                    $missed->whereRaw('CAST(runs.status AS BINARY) = ?', ['error'])
                        ->whereIn(DB::raw('CAST(runs.reason AS BINARY)'), ['no_observation_before_deadline', 'scan_finished_after_deadline'])
                        ->where('runs.deadline_at_utc', '<=', $now)
                        ->whereNull('runs.first_observed_at_utc')
                        ->whereNull('runs.last_observed_at_utc')
                        ->whereNull('runs.matched_filename');
                });
            });
    }
}
