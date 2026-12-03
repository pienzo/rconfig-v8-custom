<?php

namespace App\Console\Commands;

use App\Services\ExternalBackups\ExternalBackupPublicationAdmission;
use Illuminate\Console\Command;
use Throwable;

/**
 * Trusted local bridge only. The bounded signed envelope comes on a closed
 * stdin pipe, never in argv, HTTP, job payloads, logs or command output.
 */
final class ExternalBackupAdmitPublicationCommand extends Command
{
    protected $signature = 'rconfig:f02-admit-publication';
    protected $description = 'Admit one authenticated F02 publication from standard input';

    public function handle(ExternalBackupPublicationAdmission $publications): int
    {
        if (PHP_SAPI !== 'cli' || ! defined('STDIN')) {
            return self::FAILURE;
        }
        try {
            $input = stream_get_contents(STDIN, ExternalBackupPublicationAdmission::MAX_ENVELOPE_BYTES + 2);
            if (! is_string($input) || ! str_ends_with($input, "\n")
                || strlen($input) > ExternalBackupPublicationAdmission::MAX_ENVELOPE_BYTES + 1) {
                return $this->refuse();
            }
            $publications->admit(substr($input, 0, -1));
        } catch (Throwable) {
            // Never disclose claims, paths, digests, exceptions or SQL.
            return $this->refuse();
        }

        $this->info('F02 publication admission recorded (not backup SUCCESS).');

        return self::SUCCESS;
    }

    private function refuse(): int
    {
        $this->error('F02 publication admission refused.');

        return self::FAILURE;
    }
}
