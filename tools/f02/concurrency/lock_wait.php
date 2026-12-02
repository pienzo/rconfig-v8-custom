<?php

/**
 * Read-only lock evidence for the hosted F02 concurrency probes.
 * Engine selection is explicit; missing instrumentation fails the probe.
 */

use Illuminate\Support\Facades\DB;

function f02LockEngine(): string
{
    static $engine = null;
    if ($engine !== null) {
        return $engine;
    }

    $expected = getenv('F02_SYNTHETIC_SQL_ENGINE');
    $expected = $expected === false ? 'mysql8' : $expected;
    $version = (string) DB::selectOne('SELECT VERSION() AS server_version')->server_version;
    $valid = match ($expected) {
        'mysql8' => preg_match('/\A8\./', $version) === 1 && stripos($version, 'MariaDB') === false,
        'mariadb10.11' => preg_match('/\A10\.11\.\d+-MariaDB\b/i', $version) === 1,
        default => false,
    };
    if (! $valid) {
        throw new RuntimeException('F02 SQL probe engine does not match expected disposable server.');
    }

    return $engine = $expected;
}

function f02RecordLockWaiting(int $waiter, int $holder, string $table): bool
{
    if ($waiter < 1 || $holder < 1 || $waiter === $holder
        || ! in_array($table, ['external_backup_check_runs', 'external_backup_rules'], true)) {
        throw new InvalidArgumentException('Invalid F02 lock evidence scope.');
    }

    if (f02LockEngine() === 'mariadb10.11') {
        // InnoDB refreshes the common lock metadata cache only after an
        // idle interval. The outer probes poll every 10 ms; allow a full
        // 250 ms quiet interval here, including before the first read.
        usleep(250000);

        return DB::selectOne(
            "SELECT 1 AS waiting FROM information_schema.INNODB_LOCK_WAITS w
             JOIN information_schema.INNODB_TRX r ON r.TRX_ID = w.REQUESTING_TRX_ID
             JOIN information_schema.INNODB_TRX b ON b.TRX_ID = w.BLOCKING_TRX_ID
             JOIN information_schema.INNODB_LOCKS l ON l.LOCK_ID = w.REQUESTED_LOCK_ID
             WHERE r.TRX_MYSQL_THREAD_ID = ? AND b.TRX_MYSQL_THREAD_ID = ?
               AND l.LOCK_TRX_ID = r.TRX_ID AND l.LOCK_TYPE = 'RECORD'
               AND l.LOCK_TABLE = CONCAT(CHAR(96), 'v8core_test', CHAR(96), '.', CHAR(96), ?, CHAR(96))
             LIMIT 1",
            [$waiter, $holder, $table]
        ) !== null;
    }

    return DB::selectOne(
        "SELECT 1 AS waiting FROM performance_schema.data_lock_waits w
         JOIN performance_schema.data_locks l ON l.ENGINE = w.ENGINE AND l.ENGINE_LOCK_ID = w.REQUESTING_ENGINE_LOCK_ID
         JOIN performance_schema.threads r ON r.THREAD_ID = w.REQUESTING_THREAD_ID
         JOIN performance_schema.threads b ON b.THREAD_ID = w.BLOCKING_THREAD_ID
         WHERE r.PROCESSLIST_ID = ? AND b.PROCESSLIST_ID = ?
           AND l.OBJECT_SCHEMA = 'v8core_test' AND l.OBJECT_NAME = ?
           AND l.LOCK_TYPE = 'RECORD' LIMIT 1",
        [$waiter, $holder, $table]
    ) !== null;
}
