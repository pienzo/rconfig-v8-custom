<?php

use App\Services\Notifications\SecureBackupEmailTransport;
use App\Services\Notifications\TelegramBotTransport;
use App\Services\Notifications\WhatsAppBackupTemplateParameters;
use App\Services\Notifications\WhatsAppCloudTemplateTransport;

function productionNotificationFloor(mixed $value): bool
{
    if (! is_string($value)) {
        return false;
    }
    $date = DateTimeImmutable::createFromFormat('!Y-m-d H:i:s', $value, new DateTimeZone('UTC'));

    return $date !== false && $date->format('Y-m-d H:i:s') === $value;
}

function productionNotificationPreflight(bool $managed, bool $presence, bool $checkSupervisor = true): void
{
    $native = config('rconfig-native-backup-notifications.enabled');
    $presenceOn = config('custom-backup-notifications.local_presence_enabled');
    $managedFloor = config('custom-backup-notifications.f02_from_utc');
    $managedOn = $managedFloor !== '';
    productionRequire(config('custom-backup-notifications.enabled') === true
        && ($native || $managedOn || $presenceOn)
        && (! $managedOn || ($managed && productionNotificationFloor($managedFloor)))
        && (! $native || productionNotificationFloor(config('rconfig-native-backup-notifications.from_utc')))
        && (! $presenceOn || ($presence && productionNotificationFloor(config('custom-backup-notifications.local_presence_from_utc'))))
        && ($native || config('rconfig-native-backup-notifications.from_utc') === '')
        && ($presenceOn || config('custom-backup-notifications.local_presence_from_utc') === ''), 'notification source and UTC floor mismatch');

    $email = config('rconfig-backup-email.enabled');
    $telegram = config('rconfig-telegram.enabled');
    $whatsapp = config('rconfig-whatsapp.enabled');
    productionRequire($email || $telegram || $whatsapp, 'notification channel required');
    $events = [];
    foreach (['email' => $email, 'telegram' => $telegram, 'whatsapp' => $whatsapp] as $channel => $enabled) {
        $raw = config('custom-backup-notifications.local_presence_events_' . $channel);
        $events[$channel] = $raw === '' ? [] : explode(',', $raw);
        productionRequire(array_diff($events[$channel], ['presence.present', 'presence.absent', 'presence.error']) === []
            && ($events[$channel] === [] || ($presenceOn && $enabled))
            && (! $enabled || $native || $managedOn || $events[$channel] !== []), 'notification presence event mismatch');
    }
    productionRequire(! $presenceOn || array_filter($events) !== [], 'presence notification events required');
    productionRequire(config('rconfig-whatsapp.policy_approved') === $whatsapp
        && config('rconfig-whatsapp.presence_policy_approved') === ($events['whatsapp'] !== [])
        && ($whatsapp ? productionNotificationFloor(config('rconfig-whatsapp.from_utc')) : config('rconfig-whatsapp.from_utc') === ''),
        'WhatsApp approval or UTC floor mismatch');

    // Prepare only. Do not invoke any returned send closure or provider API.
    if ($email) {
        app(SecureBackupEmailTransport::class)->prepare('Configuration preflight', 'Synthetic preflight');
    }
    if ($telegram) {
        app(TelegramBotTransport::class)->automaticDestinationKey('Synthetic preflight');
    }
    if ($whatsapp) {
        $values = array_fill_keys(WhatsAppBackupTemplateParameters::FIELDS, 'synthetic');
        $required = ($native || $managedOn) ? ['backup.success', 'backup.failed'] : [];
        foreach (array_merge($required, $events['whatsapp']) as $event) {
            $parameters = app(WhatsAppBackupTemplateParameters::class)->render($event, $values);
            app(WhatsAppCloudTemplateTransport::class)->prepareAutomatic($event, $parameters);
        }
    }
    productionRequire(! $checkSupervisor || isset(config('horizon.environments.production')['HorizonBackupNotifications']), 'notification queue supervisor required');
}
