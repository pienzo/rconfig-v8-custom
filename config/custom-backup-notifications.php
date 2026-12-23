<?php

require_once dirname(__DIR__) . '/docker/production/notification-config.php';

return productionNotificationSection('custom-backup-notifications', [
    // Independent from administrator-triggered synthetic test notifications.
    // Enable only after approved recipients, dispatcher and staging validation.
    'enabled' => env('RCONFIG_CUSTOM_BACKUP_NOTIFICATIONS_ENABLED', false),
    // Explicit UTC activation floor; blank refuses automatic reconciliation.
    'f02_from_utc' => env('RCONFIG_F02_NOTIFICATIONS_FROM_UTC', ''),
    // Independent source approval, UTC floor and exact event preferences.
    'local_presence_enabled' => env('RCONFIG_LOCAL_PRESENCE_NOTIFICATIONS_ENABLED', false),
    'local_presence_from_utc' => env('RCONFIG_LOCAL_PRESENCE_NOTIFICATIONS_FROM_UTC', ''),
    'local_presence_events_email' => env('RCONFIG_LOCAL_PRESENCE_NOTIFICATION_EVENTS_EMAIL', ''),
    'local_presence_events_telegram' => env('RCONFIG_LOCAL_PRESENCE_NOTIFICATION_EVENTS_TELEGRAM', ''),
    'local_presence_events_whatsapp' => env('RCONFIG_LOCAL_PRESENCE_NOTIFICATION_EVENTS_WHATSAPP', ''),
]);
