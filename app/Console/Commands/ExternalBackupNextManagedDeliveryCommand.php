<?php

namespace App\Console\Commands;

use App\Services\ExternalBackups\ExternalBackupGrantAuthorization;
use Illuminate\Console\Command;
use Throwable;

/**
 * Local trusted controller only: closed stdin [1, device, enrolled rule].
 * Read-only hint, not reservation, grant or SUCCESS.
 */
final class ExternalBackupNextManagedDeliveryCommand extends Command
{
    protected $signature = 'rconfig:f02-next-managed-delivery';
    protected $description = 'Find the oldest active pending managed F02 occurrence';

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
            if (! is_array($request) || ! array_is_list($request) || count($request) !== 3
                || $request[0] !== 1 || ! is_int($request[1]) || ! is_int($request[2])) {
                return $this->refuse();
            }

            fwrite(STDOUT, json_encode($authorization->next($request[1], $request[2]), JSON_THROW_ON_ERROR) . "\n");
        } catch (Throwable) {
            return $this->refuse();
        }

        return self::SUCCESS;
    }

    private function refuse(): int
    {
        $this->error('F02 managed occurrence discovery refused.');

        return self::FAILURE;
    }
}
