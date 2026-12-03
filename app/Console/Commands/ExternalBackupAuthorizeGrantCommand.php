<?php

namespace App\Console\Commands;

use App\Services\ExternalBackups\ExternalBackupGrantAuthorization;
use Illuminate\Console\Command;
use Throwable;

/**
 * Local trusted controller only: closed stdin pipe carrying a positional
 * request [version, run, authenticated device, basename]. No public endpoint.
 * The result authorizes scope only, not a nonce or backup SUCCESS.
 */
final class ExternalBackupAuthorizeGrantCommand extends Command
{
    protected $signature = 'rconfig:f02-authorize-grant';
    protected $description = 'Authorize one managed F02 occurrence for the local grant authority';

    public function handle(ExternalBackupGrantAuthorization $authorization): int
    {
        if (PHP_SAPI !== 'cli' || ! defined('STDIN')) {
            return self::FAILURE;
        }
        try {
            $input = stream_get_contents(STDIN, 4098);
            if (! is_string($input) || strlen($input) > 4097 || ! str_ends_with($input, "\n")) {
                return $this->refuse();
            }
            $request = json_decode(substr($input, 0, -1), false, 4, JSON_THROW_ON_ERROR);
            if (! is_array($request) || ! array_is_list($request) || count($request) !== 4
                || $request[0] !== 1 || ! is_int($request[1]) || ! is_int($request[2]) || ! is_string($request[3])) {
                return $this->refuse();
            }

            $scope = $authorization->authorize($request[1], $request[2], $request[3]);
            // Machine-readable private output; controller must not log it.
            fwrite(STDOUT, json_encode($scope, JSON_THROW_ON_ERROR) . "\n");
        } catch (Throwable) {
            return $this->refuse();
        }

        return self::SUCCESS;
    }

    private function refuse(): int
    {
        $this->error('F02 grant authorization refused.');

        return self::FAILURE;
    }
}
