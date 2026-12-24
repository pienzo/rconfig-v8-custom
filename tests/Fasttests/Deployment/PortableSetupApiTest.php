<?php

use App\Models\User;
use Illuminate\Support\Facades\DB;
use Laravel\Sanctum\Sanctum;

function portableSetupApiInput(): array
{
    return [
        'devices' => 12,
        'backups_per_device_per_day' => 1,
        'average_backup_kib' => 256,
        'retention_days' => 90,
        'storage' => 'named_volume',
        'backup_modes' => ['native', 'local_presence', 'managed_sftp'],
        'notification_channels' => ['email', 'telegram', 'whatsapp'],
    ];
}

test('portable setup requires authentication and administrator rights', function () {
    $this->getJson('/api/settings/portable-setup')->assertUnauthorized();
    $this->postJson('/api/settings/portable-setup/plan', portableSetupApiInput())->assertUnauthorized();
    Sanctum::actingAs(new User(['id' => 91001, 'role' => 'User']), ['*'], 'api');
    $this->getJson('/api/settings/portable-setup')->assertForbidden();
    $this->postJson('/api/settings/portable-setup/plan', portableSetupApiInput())->assertForbidden();
});

test('administrator gets numeric observations and a nonmutating nonsecret commissioning plan', function () {
    Sanctum::actingAs(new User(['id' => 91002, 'role' => 'Admin']), ['*'], 'api');
    config()->set('external-backups.runtime_enabled', false);
    config()->set('external-backups.receipt_hmac_key', 'sentinel-never-exposed');
    config()->set('rconfig-telegram.bot_token', 'sentinel-never-exposed');
    $tables = ['devices', 'tasks', 'external_backup_rules', 'external_backup_check_runs', 'external_backup_delivery_admissions', 'external_backup_file_receipts'];
    $before = array_map(fn ($table) => DB::table($table)->count(), $tables);
    $snapshot = $this->getJson('/api/settings/portable-setup')
        ->assertOk()
        ->assertJsonStructure(['resources' => ['cpu_visible_ceiling_millicores', 'memory_visible_ceiling_mib', 'application_storage_free_mib'], 'runtime'])
        ->assertJsonPath('runtime.managed', false);
    expect($snapshot->getContent())->not->toContain('sentinel-never-exposed');

    $input = portableSetupApiInput();
    $input['approval'] = 'attempted-client-approval';
    $input['arbitrary_path'] = '/etc/shadow';
    $response = $this->postJson('/api/settings/portable-setup/plan', $input)
        ->assertOk()
        ->assertJsonPath('version', 1)
        ->assertJsonPath('plan_only', true)
        ->assertJsonPath('applied', false)
        ->assertJsonPath('workload', portableSetupApiInput())
        ->assertJsonPath('recommendation.estimated_payload_mib', 270)
        ->assertJsonPath('recommendation.selected_storage_requires_separate_check', true);
    expect($response->getContent())->not->toContain('sentinel-never-exposed', 'attempted-client-approval', '/etc/shadow')
        ->and(array_map(fn ($table) => DB::table($table)->count(), $tables))->toBe($before)
        ->and(config('external-backups.runtime_enabled'))->toBeFalse();
});

test('portable setup refuses unsupported modes paths duplicate channels and unbounded numbers', function () {
    Sanctum::actingAs(new User(['id' => 91003, 'role' => 'Admin']), ['*'], 'api');
    foreach ([
        ['devices' => 0],
        ['devices' => 10001],
        ['average_backup_kib' => 102401],
        ['retention_days' => -1],
        ['backups_per_device_per_day' => 25],
        ['storage' => '/etc'],
        ['backup_modes' => []],
        ['backup_modes' => ['unknown']],
        ['backup_modes' => ['native', 'native']],
        ['notification_channels' => ['telegram', 'telegram']],
        ['notification_channels' => ['bad' => 'email']],
    ] as $invalid) {
        $this->postJson('/api/settings/portable-setup/plan', array_replace(portableSetupApiInput(), $invalid))
            ->assertUnprocessable();
    }
});
