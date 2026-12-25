<?php

// Read-only operator profile. Never consult request parameters or override
// the sealed dotenv. Apache requests and CLI roles use the same mounted pair.
function productionNotificationProfile(): array
{
    static $profile = null;
    if ($profile !== null) {
        return $profile;
    }

    $portable = getenv('RCONFIG_PORTABLE_CONFIG') === 'portable-v1';
    $directory = $portable ? '/run/rconfig-notifications' : '/run/secrets';
    $path = $directory . '/notification_runtime_config';
    $approval = $directory . '/notification_runtime_approval';
    if (! file_exists($path) && ! is_link($path) && ! file_exists($approval) && ! is_link($approval)) {
        return $profile = [];
    }

    $require = static function (bool $valid): void {
        if (! $valid) {
            throw new RuntimeException('Invalid production notification profile.');
        }
    };
    foreach ([$path => [33, 0440, 16384], $approval => [0, 0444, 160]] as $file => [$gid, $mode, $limit]) {
        $require(is_file($file) && ! is_link($file) && fileowner($file) === 0
            && filegroup($file) === $gid && (fileperms($file) & 0777) === $mode
            && filesize($file) <= $limit && is_readable($file));
    }
    $raw = file_get_contents($path);
    $dotenv = $portable ? '/run/rconfig-config/.env' : dirname(__DIR__, 2) . '/.env';
    $require(is_file($dotenv) && ! is_link($dotenv) && is_readable($dotenv));
    $envHash = hash_file('sha256', $dotenv);
    $require(is_string($raw) && is_string($envHash));
    $require(file_get_contents($approval) === "production-notifications-v1\n" . $envHash . "\n" . hash('sha256', $raw) . "\n");
    try {
        $parsed = json_decode($raw, true, 16, JSON_THROW_ON_ERROR);
    } catch (JsonException) {
        throw new RuntimeException('Invalid production notification profile.');
    }
    $require(is_array($parsed) && ($parsed['version'] ?? null) === 1 && count($parsed) === 2
        && is_array($parsed['settings'] ?? null));
    $sections = ['custom-backup-notifications', 'rconfig-native-backup-notifications',
        'rconfig-backup-email', 'rconfig-telegram', 'rconfig-whatsapp'];
    $require(array_diff(array_keys($parsed['settings']), $sections) === []);
    foreach ($parsed['settings'] as $values) {
        $require(is_array($values) && ($values === [] || ! array_is_list($values)));
    }

    return $profile = $parsed['settings'];
}

function productionNotificationSection(string $section, array $defaults): array
{
    $overrides = productionNotificationProfile()[$section] ?? [];
    foreach ($overrides as $key => $value) {
        if (! array_key_exists($key, $defaults) || gettype($value) !== gettype($defaults[$key])
            || (is_string($value) && (strlen($value) > 4096 || preg_match('/[\x00-\x1F\x7F]/', $value) !== 0))) {
            throw new RuntimeException('Invalid production notification setting.');
        }
    }

    return array_replace($defaults, $overrides);
}
