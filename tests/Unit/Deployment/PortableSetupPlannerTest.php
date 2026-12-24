<?php

use App\Services\Deployment\PortableSetupPlanner;

function portableSetupWorkload(array $changes = []): array
{
    return array_replace([
        'devices' => 100,
        'backups_per_device_per_day' => 2,
        'average_backup_kib' => 512,
        'retention_days' => 30,
        'storage' => 'named_volume',
        'backup_modes' => ['native', 'managed_sftp'],
        'notification_channels' => [],
    ], $changes);
}

test('portable setup uses the smaller of visible affinity memory and cgroup limits', function () {
    $planner = new PortableSetupPlanner;
    $facts = $planner->summarize(
        "Name:\tphp\nCpus_allowed_list:\t0-3,6-7\n",
        "MemTotal:       16777216 kB\nMemAvailable:    12582912 kB\n",
        "250000 100000\n",
        "4294967296\n",
        50000,
    );
    expect($facts['cpu_affinity_millicores'])->toBe(6000)
        ->and($facts['cpu_visible_ceiling_millicores'])->toBe(2500)
        ->and($facts['memory_visible_ceiling_mib'])->toBe(4096);
    $plan = $planner->plan($facts, portableSetupWorkload());
    expect($plan['recommendation']['resource_tier'])->toBe('compact')
        ->and($plan['recommendation']['native_workers_per_supervisor_hint'])->toBe(2)
        ->and($plan['recommendation']['estimated_payload_mib'])->toBe(3000)
        ->and($plan['recommendation']['suggested_backup_space_mib'])->toBe(11120)
        ->and($plan['recommendation']['application_storage_comparison'])->toBe('above_estimate')
        ->and($plan['plan_only'])->toBeTrue()
        ->and($plan['applied'])->toBeFalse();
});

test('missing or malformed observations never certify unlimited resources', function () {
    $planner = new PortableSetupPlanner;
    $facts = $planner->summarize(
        "Cpus_allowed_list:\t0-3,3-6\n",
        "MemTotal: 1048576 kB\n",
        '100 0',
        'not a memory limit',
        null,
    );
    expect($facts['cpu_affinity_millicores'])->toBeNull()
        ->and($facts['cpu_quota_observed'])->toBeFalse()
        ->and($facts['memory_limit_observed'])->toBeFalse();
    $plan = $planner->plan($facts, portableSetupWorkload());
    expect($plan['recommendation']['resource_tier'])->toBe('unverified')
        ->and($plan['recommendation']['application_storage_comparison'])->toBe('unverified')
        ->and($plan['recommendation']['native_workers_per_supervisor_hint'])->toBe(1);
});

test('low memory and free space do not disable functionality or imply a quota', function () {
    $planner = new PortableSetupPlanner;
    $facts = $planner->summarize(
        "Cpus_allowed_list:\t0-15\n",
        "MemTotal: 16777216 kB\nMemAvailable: 3145728 kB\n",
        'max 100000',
        'max',
        50,
    );
    $workload = portableSetupWorkload(['storage' => 'existing_directory']);
    $plan = $planner->plan($facts, $workload);
    expect($plan['recommendation']['resource_tier'])->toBe('constrained')
        ->and($plan['recommendation']['application_storage_comparison'])->toBe('below_estimate')
        ->and($plan['recommendation']['selected_storage_requires_separate_check'])->toBeTrue()
        ->and($plan['workload'])->toBe($workload);
});

test('fractional and explicitly unlimited cgroup values are distinct from unknown', function () {
    $planner = new PortableSetupPlanner;
    $facts = $planner->summarize(
        "Cpus_allowed_list:\t0-7\n",
        "MemTotal: 33554432 kB\nMemAvailable: 25165824 kB\n",
        '50000 100000',
        'max',
        0,
    );
    expect($facts['cpu_quota_observed'])->toBeTrue()
        ->and($facts['cpu_visible_ceiling_millicores'])->toBe(500)
        ->and($facts['memory_limit_observed'])->toBeTrue()
        ->and($facts['memory_visible_ceiling_mib'])->toBe(32768)
        ->and($facts['application_storage_free_mib'])->toBe(0);
    $facts = $planner->summarize(
        "Cpus_allowed_list:\t0-7\n",
        "MemTotal: 33554432 kB\nMemAvailable: 25165824 kB\n",
        'max 100000',
        'max',
        99999,
    );
    $plan = $planner->plan($facts, portableSetupWorkload());
    expect($plan['recommendation']['resource_tier'])->toBe('expanded')
        ->and($plan['recommendation']['native_workers_per_supervisor_hint'])->toBe(5);
});

test('maximum supported estimates stay exact and JSON safe', function () {
    $planner = new PortableSetupPlanner;
    $facts = $planner->summarize(null, null, null, null, null);
    $plan = $planner->plan($facts, portableSetupWorkload([
        'devices' => 10000,
        'backups_per_device_per_day' => 24,
        'average_backup_kib' => 102400,
        'retention_days' => 3650,
    ]));
    expect($plan['recommendation']['estimated_payload_mib'])->toBe(87600000000)
        ->and($plan['recommendation']['suggested_backup_space_mib'])->toBe(175200005120);
});
