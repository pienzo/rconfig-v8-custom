<?php

namespace App\Jobs;

use App\Models\ExternalBackupCheckRun;
use App\Models\ExternalBackupRule;
use App\Services\ExternalBackups\ExternalBackupDirectoryScanner;
use App\Services\ExternalBackups\ExternalBackupFollowUpDispatch;
use App\Services\ExternalBackups\ExternalBackupInitialDispatch;
use App\Services\ExternalBackups\ExternalBackupObservationPolicy;
use App\Services\ExternalBackups\ExternalBackupReceiptAcceptanceService;
use App\Services\ExternalBackups\ExternalBackupRunStateService;
use App\Services\ExternalBackups\ExternalBackupSafeDigestAdapter;
use Carbon\CarbonImmutable;
use DomainException;
use Illuminate\Bus\Queueable;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Bus\Dispatchable;
use Illuminate\Queue\InteractsWithQueue;
use Illuminate\Queue\SerializesModels;
use InvalidArgumentException;
use RuntimeException;

/**
 * F02 second/subsequent observation. A stable candidate may invoke the
 * transactional receipt+SUCCESS service only behind an OFF-by-default gate.
 * Deployment must separately validate a trusted completed-upload handoff.
 */
final class ExternalBackupFollowUpObservationJob implements ShouldQueue
{
    use Dispatchable, InteractsWithQueue, Queueable, SerializesModels;

    /** @param  array<string, mixed>  $previousScan  Legacy wire field; never trusted as evidence. */
    public function __construct(
        public readonly int $runId,
        public readonly array $previousScan,
        public readonly string $previousObservedAtUtc
    ) {
        $this->onConnection('redis_external_backups');
        $this->onQueue('ExternalBackupChecks');
    }

    public function handle(
        ExternalBackupDirectoryScanner $scanner,
        ExternalBackupObservationPolicy $policy,
        ExternalBackupRunStateService $runStates,
        ExternalBackupSafeDigestAdapter $digest,
        ExternalBackupReceiptAcceptanceService $receipts
    ): void {
        if (! ExternalBackupInitialDispatch::enabled()) {
            return;
        }

        $run = ExternalBackupCheckRun::with('rule.task')->find($this->runId);
        if ($run === null || $run->status !== 'pending' || ! $run->rule?->enabled
            || $run->rule->task === null || $run->rule->task->is_paused
            || $run->rule->task->task_command !== 'rconfig:check-external-backup') {
            return;
        }

        $rule = $run->rule;
        $now = CarbonImmutable::now('UTC')->startOfSecond();
        $scheduled = CarbonImmutable::createFromFormat('!Y-m-d H:i:s', $run->getRawOriginal('scheduled_at_utc'), 'UTC');
        $deadline = CarbonImmutable::createFromFormat('!Y-m-d H:i:s', $run->getRawOriginal('deadline_at_utc'), 'UTC');
        if ($scheduled === false || $deadline === false) {
            throw new RuntimeException('Invalid stored F02 UTC occurrence window.');
        }

        if ($now->greaterThanOrEqualTo($deadline)) {
            try {
                $runStates->expire($run->id, $now, $run->reason ?? 'deadline_elapsed', $run->matched_filename);
            } catch (DomainException) {
                // A concurrent receipt or terminal transition won.
            }

            return;
        }

        // The serialized timestamp is only a generation selector. Never
        // reconstruct a missing baseline from a queued payload.
        $last = $run->getRawOriginal('last_observed_at_utc');
        if (! is_string($last) || $last !== $this->previousObservedAtUtc) {
            return;
        }
        $prior = CarbonImmutable::createFromFormat('!Y-m-d H:i:s', $last, 'UTC');
        if ($prior === false || $prior->format('Y-m-d H:i:s') !== $last || $prior->lessThan($scheduled)
            || $now->lessThan($prior->addSeconds(max(1, (int) $rule->quiet_seconds)))) {
            return;
        }
        $generation = $prior->getTimestamp();
        $baseline = $policy->readBaseline($run->stability_baseline, $generation);
        if ($baseline === null) {
            return;
        }

        try {
            $this->observe($run, $rule, $now, $scheduled, $deadline, $baseline['scan'], $generation, $scanner, $policy, $runStates, $digest, $receipts);
        } catch (DomainException) {
            // A stale delivery may scan, but cannot mutate the newer generation.
        }
    }

    /** @param  array<string, mixed>  $previousScan */
    private function observe(
        ExternalBackupCheckRun $run,
        ExternalBackupRule $rule,
        CarbonImmutable $now,
        CarbonImmutable $scheduled,
        CarbonImmutable $deadline,
        array $previousScan,
        int $generation,
        ExternalBackupDirectoryScanner $scanner,
        ExternalBackupObservationPolicy $policy,
        ExternalBackupRunStateService $runStates,
        ExternalBackupSafeDigestAdapter $digest,
        ExternalBackupReceiptAcceptanceService $receipts
    ): void {
        $scan = ['directory_present' => false, 'scanned_entries' => 0, 'files' => []];
        $reason = 'access';
        $filename = null;
        $wait = true;
        try {
            $scan = $scanner->scan(
                (string) config('external-backups.intake_root', ''),
                (int) $rule->device_id,
                $rule->filename_pattern,
                $rule->pattern_mode,
                (int) $rule->max_entries,
                (int) $rule->max_matches,
                (int) $rule->max_scan_millis
            );

            $decision = $policy->evaluate(
                $previousScan,
                $scan,
                $scheduled->getTimestamp(),
                $deadline->getTimestamp(),
                $generation,
                $now->getTimestamp(),
                (int) $rule->quiet_seconds,
                (int) $rule->minimum_bytes,
                (int) $rule->clock_skew_seconds
            );
            $reason = $decision['reason'];
            $filename = $decision['filename'];

            if ($decision['status'] === ExternalBackupObservationPolicy::STATUS_CANDIDATE) {
                $candidate = collect($scan['files'])->firstWhere('filename', $filename);
                if (! is_array($candidate)) {
                    throw new RuntimeException('F02 scanner candidate disappeared.');
                }

                $evidence = $digest->inspect($rule, $candidate);
                $verifiedAt = CarbonImmutable::now('UTC')->startOfSecond();
                if ($verifiedAt->greaterThanOrEqualTo($deadline)) {
                    $runStates->advanceFollowUp($run->id, $generation, $verifiedAt, 'deadline_elapsed', $filename, terminal: true);

                    return;
                }
                if ($verifiedAt->lessThan($now)) {
                    throw new RuntimeException('F02 clock moved backwards during verification.');
                }

                $reason = 'requires_safe_open';
                $wait = false;

                // A deliberately disabled gate leaves a diagnostic candidate,
                // but an attempted finalization must not discard the recoverable
                // generation before receipt and SUCCESS commit together.
                if (config('external-backups.receipt_acceptance_enabled', false) === true
                    && config('external-backups.finalization_approved', false) === true) {
                    try {
                        $acceptedAt = CarbonImmutable::now('UTC')->startOfSecond();
                        if ($acceptedAt->greaterThanOrEqualTo($deadline)) {
                            $runStates->advanceFollowUp($run->id, $generation, $acceptedAt, 'deadline_elapsed', $filename, terminal: true);

                            return;
                        }
                        if ($acceptedAt->lessThan($verifiedAt)) {
                            throw new DomainException('F02 clock moved backwards before receipt acceptance.');
                        }

                        $receipts->acceptObserved($run->id, $generation, $now, $acceptedAt, $filename, $scan, $evidence);
                    } catch (DomainException|InvalidArgumentException|RuntimeException) {
                        // Refusal or rollback retains the original generation;
                        // recovery must scan and verify again, never replay a digest.
                    }

                    return;
                }
            }
        } catch (InvalidArgumentException|RuntimeException) {
            $reason = 'access';
        }

        $finishedAt = CarbonImmutable::now('UTC')->startOfSecond();
        if ($finishedAt->greaterThanOrEqualTo($deadline)) {
            $runStates->advanceFollowUp($run->id, $generation, $finishedAt, $reason, $filename, terminal: true);

            return;
        }

        if ($wait && $now->addSeconds((int) $rule->quiet_seconds)->lessThan($deadline)) {
            $files = $scan['files'];
            usort($files, static fn (array $a, array $b): int => ($b['mtime'] <=> $a['mtime']) ?: strcmp($a['filename'], $b['filename']));
            $snapshot = [
                'directory_present' => $scan['directory_present'],
                'scanned_entries' => $scan['scanned_entries'],
                'files' => array_slice($files, 0, 1),
            ];

            $runStates->advanceFollowUp($run->id, $generation, $now, $reason, $filename, $snapshot);
            app(ExternalBackupFollowUpDispatch::class)->publish($run->id, $now->format('Y-m-d H:i:s'));
        } else {
            $runStates->advanceFollowUp($run->id, $generation, $now, $reason, $filename);
        }
    }
}
