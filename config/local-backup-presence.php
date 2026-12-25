<?php

// An operator-approved production overlay supplies only a protected, fixed
// marker, not executable configuration, arbitrary paths or environment gates.
// Staging can still bind its separately reviewed configuration file.
$approval = getenv('RCONFIG_PORTABLE_CONFIG') === 'portable-v1'
    ? '/run/rconfig-presence/presence_runtime_approval'
    : '/run/secrets/presence_runtime_approval';
$marker = "local-presence-production-v1\n";
// Absence is the normal dormant state. Do not issue a failing stat syscall:
// PHPUnit reports even suppressed warnings from lstat on a missing marker.
$info = is_file($approval) && ! is_link($approval) ? @lstat($approval) : false;
$approved = is_array($info) && ($info['mode'] & 0177777) === 0100444
    && $info['uid'] === 0 && $info['gid'] === 0
    && $info['size'] === strlen($marker)
    && file_get_contents($approval) === $marker;

return [
    'runtime_enabled' => $approved,
    'queue_enabled' => $approved,
    'scheduler_enabled' => $approved,
    'dispatch_enabled' => $approved,
    'catchup_enabled' => false,
    'activation_api_enabled' => $approved,
    'manual_probe_enabled' => $approved,
    'manual_dispatch_enabled' => $approved,
    'manual_api_enabled' => $approved,
    'max_rules_per_tick' => 100,
    'roots' => $approved ? ['local_backups' => '/run/rconfig-local-presence'] : [],
];
