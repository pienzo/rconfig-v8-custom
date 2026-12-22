<?php

test('the default presence configuration is dormant without emitting a warning', function () {
    $approval = '/run/secrets/presence_runtime_approval';
    if (file_exists($approval) || is_link($approval)) {
        $this->markTestSkipped('This test requires the normal unapproved profile.');
    }

    // Treat even suppressed filesystem warnings as regressions, without
    // changing the production error handler or the real approval path.
    set_error_handler(static function (int $severity, string $message): never {
        throw new ErrorException($message, 0, $severity);
    });
    try {
        $config = require dirname(__DIR__, 4) . '/config/local-backup-presence.php';
    } finally {
        restore_error_handler();
    }

    expect($config)->toBe([
        'runtime_enabled' => false,
        'queue_enabled' => false,
        'scheduler_enabled' => false,
        'dispatch_enabled' => false,
        'catchup_enabled' => false,
        'activation_api_enabled' => false,
        'manual_probe_enabled' => false,
        'manual_dispatch_enabled' => false,
        'manual_api_enabled' => false,
        'max_rules_per_tick' => 100,
        'roots' => [],
    ]);
});
