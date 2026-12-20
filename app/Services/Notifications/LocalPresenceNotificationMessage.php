<?php

namespace App\Services\Notifications;

use App\Models\LocalBackupPresenceRun;
use App\Services\ExternalBackups\ExternalBackupFilenameMatcher;
use DomainException;
use Illuminate\Support\Facades\DB;

final class LocalPresenceNotificationMessage
{
    public const EVIDENCE_NOTICE = 'Osservazione di presenza del file: non certifica integrità o ripristinabilità del backup.';

    /** @return array{event: string, values: array<string, scalar|null>} */
    public function metadata(LocalBackupPresenceRun $run): array
    {
        $outcome = LocalPresenceNotificationOutcome::query()->where('runs.id', $run->id)
            ->first(['runs.status', 'runs.reason', 'runs.deadline_at_utc', 'runs.last_observed_at_utc']);
        if ($outcome === null) {
            throw new DomainException('No consistent terminal local presence observation.');
        }

        $event = 'presence.' . $outcome->status;
        // ABSENT and expiry errors use the logical deadline, not a fabricated scan.
        $observed = in_array($outcome->reason, [...LocalPresenceNotificationOutcome::PRESENT_REASONS, ...LocalPresenceNotificationOutcome::SCAN_ERROR_REASONS], true);
        $instant = $observed ? $outcome->last_observed_at_utc : $outcome->deadline_at_utc;
        if (! is_string($instant) || preg_match('/\A\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\z/', $instant) !== 1) {
            throw new DomainException('Invalid local presence event timestamp.');
        }

        $device = $run->device()->first(['id', 'device_name']);
        $taskId = $run->rule()->value('task_id');
        $snapshot = $run->criteria_snapshot;
        if (! is_array($snapshot) || ($snapshot['version'] ?? null) !== 1
            || ($snapshot['task_id'] ?? null) !== (int) $taskId) {
            throw new DomainException('Invalid local presence event criteria.');
        }
        if ($outcome->status === 'present') {
            $filename = $run->matched_filename;
            $pattern = $snapshot['filename_pattern'] ?? null;
            $mode = $snapshot['pattern_mode'] ?? null;
            $quiet = $snapshot['quiet_seconds'] ?? null;
            $expected = $quiet === null ? 'matching_file_observed' : 'stable_matching_file_observed';
            if ($outcome->reason !== $expected || ! is_string($filename) || ! is_string($pattern) || ! is_string($mode)
                || ! app(ExternalBackupFilenameMatcher::class)->matches($filename, $pattern, $mode)) {
                throw new DomainException('Invalid local presence filename evidence.');
            }
        }
        $taskName = DB::table('tasks')->where('id', $taskId)->value('task_name');

        return ['event' => $event, 'values' => [
            'device.name' => $this->safeText($device?->device_name),
            'backup.status' => strtoupper((string) $outcome->status),
            'backup.source' => 'local-presence',
            'backup.timestamp' => $instant . ' UTC',
            // Reasons are selected by the typed terminal query, not raw exceptions.
            'backup.error' => $outcome->status === 'present' ? null : (string) $outcome->reason,
            'task.name' => $this->safeText($taskName),
            'task.id' => is_numeric($taskId) ? (string) $taskId : null,
            'event.id' => 'local-presence:' . $run->id,
            'event.timestamp' => $instant . ' UTC',
        ]];
    }

    private function safeText(mixed $value): ?string
    {
        if (! is_string($value) || preg_match('//u', $value) !== 1) {
            return null;
        }

        return mb_substr(preg_replace('/[\x00-\x1F\x7F]/u', ' ', $value) ?? '', 0, 255);
    }
}
