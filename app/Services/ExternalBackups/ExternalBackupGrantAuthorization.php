<?php

namespace App\Services\ExternalBackups;

use App\Models\ExternalBackupCheckRun;
use Carbon\CarbonImmutable;
use DomainException;
use Illuminate\Support\Facades\DB;

/**
 * Read-only authorization of a real pending occurrence for a trusted local
 * controller. The device identity is supplied by that controller, never by
 * an unauthenticated upload. The root-owned grant store is the grant authority.
 */
final class ExternalBackupGrantAuthorization
{
    public function __construct(
        private readonly ExternalBackupRuleActivation $activation,
        private readonly ExternalBackupFilenameMatcher $matcher
    ) {}

    /** @return array{version: int, run: int, rule: int, device: int, start: int, deadline: int, filename: string, max_bytes: int} */
    public function authorize(int $runId, int $authenticatedDevice, string $filename): array
    {
        $encoded = config('external-backups.publisher_public_key', '');
        $publicKey = is_string($encoded) && str_starts_with($encoded, 'base64:')
            ? base64_decode(substr($encoded, 7), true) : false;

        if (! $this->activation->available()
            || config('external-backups.trusted_delivery_required', false) !== true
            || ! function_exists('sodium_crypto_sign_verify_detached')
            || $publicKey === false || strlen($publicKey) !== 32
            || $runId < 1 || $authenticatedDevice < 1 || $filename === 'backup.ready.json') {
            throw new DomainException('F02 grant authorization is unavailable.');
        }

        return DB::transaction(function () use ($runId, $authenticatedDevice, $filename): array {
            $run = ExternalBackupCheckRun::query()->whereKey($runId)->lockForUpdate()->firstOrFail();
            $rule = $run->rule()->with('task')->firstOrFail();
            $task = $rule->task;
            $now = CarbonImmutable::now('UTC')->startOfSecond();
            $start = $run->scheduled_at_utc;
            $deadline = $run->deadline_at_utc;
            $limit = config('external-backups.max_digest_bytes');

            if ($run->status !== 'pending' || (int) $run->device_id !== $authenticatedDevice
                || (int) $rule->device_id !== $authenticatedDevice || $rule->enabled !== true
                || $task === null || $task->is_paused || $task->task_command !== 'rconfig:check-external-backup'
                || $task->device()->pluck('devices.id')->map(static fn ($id): int => (int) $id)->all() !== [$authenticatedDevice]
                || $start === null || $deadline === null || $now->lessThan($start) || $now->greaterThanOrEqualTo($deadline)
                || ! is_int($limit) || (int) $rule->minimum_bytes < 1 || (int) $rule->minimum_bytes > $limit
                || $run->receipt()->exists()
                || DB::table('external_backup_delivery_admissions')->where('check_run_id', $runId)->exists()
                || ! $this->matcher->matches($filename, $rule->filename_pattern, $rule->pattern_mode)) {
                throw new DomainException('F02 grant does not match an active eligible occurrence.');
            }

            $finished = CarbonImmutable::now('UTC')->startOfSecond();
            if ($finished->lessThan($now) || $finished->greaterThanOrEqualTo($deadline)) {
                throw new DomainException('F02 grant authorization exceeded its window.');
            }

            return [
                'version' => 1,
                'run' => $runId,
                'rule' => (int) $rule->id,
                'device' => $authenticatedDevice,
                'start' => $start->getTimestamp(),
                'deadline' => $deadline->getTimestamp(),
                'filename' => $filename,
                'max_bytes' => $limit,
            ];
        }, 3);
    }
}
