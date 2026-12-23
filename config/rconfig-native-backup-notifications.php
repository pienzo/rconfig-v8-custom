<?php

require_once dirname(__DIR__) . '/docker/production/notification-config.php';

return productionNotificationSection('rconfig-native-backup-notifications', [
    // Capture future native outcomes only; never replay existing configs.
    'enabled' => env('RCONFIG_NATIVE_BACKUP_NOTIFICATIONS_ENABLED', false),
    'from_utc' => env('RCONFIG_NATIVE_BACKUP_NOTIFICATIONS_FROM_UTC', ''),
]);
