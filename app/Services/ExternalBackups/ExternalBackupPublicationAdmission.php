<?php

namespace App\Services\ExternalBackups;

use App\Models\ExternalBackupCheckRun;
use Carbon\CarbonImmutable;
use DomainException;
use JsonException;

/**
 * Local authenticated publisher-to-reader bridge. Only the publisher holds
 * the Ed25519 signing key. An uploader manifest is never publication proof.
 * Inspect the final file in the reader namespace; the SQL admission service
 * independently rechecks the occurrence under lock. No HTTP entrypoint.
 */
final class ExternalBackupPublicationAdmission
{
    public const MAX_ENVELOPE_BYTES = 4096;

    public function __construct(
        private readonly ExternalBackupDirectoryScanner $scanner,
        private readonly ExternalBackupSafeDigestAdapter $digest,
        private readonly ExternalBackupDeliveryAdmission $admissions
    ) {}

    public function admit(string $envelope): void
    {
        if (config('rConfig.is_demo', false)) {
            throw new DomainException('F02 publication admission is unavailable.');
        }
        foreach (['trusted_delivery_required', 'finalization_approved', 'runtime_enabled', 'queue_enabled', 'receipt_acceptance_enabled'] as $gate) {
            if (config('external-backups.' . $gate, false) !== true) {
                throw new DomainException('F02 publication admission is not approved.');
            }
        }

        $claim = $this->authenticatedClaim($envelope);
        [, $runId, $ruleId, $deviceId, $start, $end, $nonce, $filename, $sha256, $size, $device, $inode, $mtime, $ctime, $mtimeNs, $ctimeNs] = $claim;

        $scheduled = CarbonImmutable::createFromTimestampUTC($start);
        $deadline = CarbonImmutable::createFromTimestampUTC($end);
        $now = CarbonImmutable::now('UTC')->startOfSecond();
        if ($now->lessThan($scheduled) || $now->greaterThanOrEqualTo($deadline)) {
            throw new DomainException('F02 publication is outside its original window.');
        }

        $run = ExternalBackupCheckRun::query()->with('rule.task')->find($runId);
        if ($run === null || ! in_array($run->status, ['pending', 'success'], true)
            || (int) $run->rule_id !== $ruleId || (int) $run->device_id !== $deviceId
            || $run->getRawOriginal('scheduled_at_utc') !== $scheduled->format('Y-m-d H:i:s')
            || $run->getRawOriginal('deadline_at_utc') !== $deadline->format('Y-m-d H:i:s')) {
            throw new DomainException('F02 publication occurrence does not match.');
        }
        $rule = $run->rule;
        if ($rule === null || (int) $rule->device_id !== $deviceId
            || $rule->enabled !== true || $rule->task === null || $rule->task->is_paused
            || $rule->task->task_command !== 'rconfig:check-external-backup') {
            throw new DomainException('F02 publication rule is not active.');
        }

        $scan = $this->scanner->scan(
            (string) config('external-backups.intake_root', ''),
            $deviceId,
            $rule->filename_pattern,
            $rule->pattern_mode,
            (int) $rule->max_entries,
            (int) $rule->max_matches,
            (int) $rule->max_scan_millis
        );
        $expected = [
            'filename' => $filename,
            'size' => $size,
            'device' => $device,
            'inode' => $inode,
            'mtime' => $mtime,
            'ctime' => $ctime,
        ];
        $candidate = collect($scan['files'])->first(static fn (array $file): bool => $file['filename'] === $filename);
        // Compare by field, not by associative-array insertion order.
        if (! is_array($candidate)) {
            throw new DomainException('F02 publication file is not an eligible candidate.');
        }
        foreach ($expected as $field => $value) {
            if (($candidate[$field] ?? null) !== $value) {
                throw new DomainException('F02 publication descriptor does not match.');
            }
        }

        $evidence = $this->digest->inspect($rule, $candidate);
        if (! hash_equals($sha256, $evidence['sha256'])
            || $evidence['mtime_ns'] !== $mtimeNs || $evidence['ctime_ns'] !== $ctimeNs) {
            throw new DomainException('F02 publication descriptor does not match.');
        }

        $finishedAt = CarbonImmutable::now('UTC')->startOfSecond();
        if ($finishedAt->lessThan($now) || $finishedAt->greaterThanOrEqualTo($deadline)) {
            throw new DomainException('F02 publication verification exceeded its original window.');
        }

        // Do not register caller-supplied digest evidence or a pre-rename
        // inode snapshot. The receipt must later reverify the final file.
        $this->admissions->register($runId, $deviceId, $ruleId, $scheduled, $deadline, $nonce, $filename, $evidence);
    }

    /** @return array{int, int, int, int, int, int, string, string, string, int, int, int, int, int, int, int} */
    private function authenticatedClaim(string $envelope): array
    {
        $configured = config('external-backups.publisher_public_key', '');
        $key = is_string($configured) && str_starts_with($configured, 'base64:')
            ? base64_decode(substr($configured, 7), true) : false;

        if (! function_exists('sodium_crypto_sign_verify_detached') || $key === false || strlen($key) !== 32) {
            throw new DomainException('F02 publication verification key is unavailable.');
        }
        if (strlen($envelope) > self::MAX_ENVELOPE_BYTES
            || preg_match('/\A([A-Za-z0-9+\/=]+)\.([A-Za-z0-9+\/=]+)\z/D', $envelope, $parts) !== 1) {
            throw new DomainException('F02 publication envelope is invalid.');
        }
        $payload = base64_decode($parts[1], true);
        $signature = base64_decode($parts[2], true);
        if ($payload === false || $signature === false || strlen($signature) !== 64
            || base64_encode($payload) !== $parts[1] || base64_encode($signature) !== $parts[2]
            || ! sodium_crypto_sign_verify_detached($signature, "rconfig-f02-publication-v1\0" . $payload, $key)) {
            throw new DomainException('F02 publication signature is invalid.');
        }

        try {
            // Fixed positional JSON list: no duplicate object keys or
            // canonicalization ambiguity between producer and verifier.
            $claim = json_decode($payload, false, 4, JSON_THROW_ON_ERROR);
        } catch (JsonException) {
            throw new DomainException('F02 publication payload is invalid.');
        }
        if (! is_array($claim) || ! array_is_list($claim) || count($claim) !== 16 || $claim[0] !== 1) {
            throw new DomainException('F02 publication payload is invalid.');
        }

        foreach ([1, 2, 3, 4, 5, 9, 10, 11, 12, 13, 14, 15] as $index) {
            if (! is_int($claim[$index]) || $claim[$index] < 0) {
                throw new DomainException('F02 publication numeric field is invalid.');
            }
        }
        if (min($claim[1], $claim[2], $claim[3], $claim[9], $claim[11]) < 1
            || $claim[4] >= $claim[5] || $claim[5] > 253402300799
            || $claim[14] >= 1000000000 || $claim[15] >= 1000000000
            || ! is_string($claim[6]) || preg_match('/\A[a-f0-9]{32}\z/D', $claim[6]) !== 1
            || ! is_string($claim[8]) || preg_match('/\A[a-f0-9]{64}\z/D', $claim[8]) !== 1
            || ! is_string($claim[7]) || $claim[7] === '' || in_array($claim[7], ['.', '..'], true)
            || strlen($claim[7]) > 255 || str_contains($claim[7], '/') || str_contains($claim[7], '\\')
            || preg_match('/[\x00-\x1F\x7F]/', $claim[7]) !== 0 || preg_match('//u', $claim[7]) !== 1) {
            throw new DomainException('F02 publication payload fields are invalid.');
        }

        return $claim;
    }
}
