<?php

namespace App\Services\Deployment;

final class PortableSetupPlanner
{
    /** Collect only bounded, numeric observations from the current application process. */
    public function resources(): array
    {
        $free = is_dir(storage_path()) ? @disk_free_space(storage_path()) : false;
        // Only use the mounted cgroup v2 root when it is this process's
        // namespace root. Host/nested or older cgroups remain unverified.
        $localCgroup = preg_match('/^0::\/$/m', $this->read('/proc/self/cgroup') ?? '') === 1;

        return $this->summarize(
            $this->read('/proc/self/status'),
            $this->read('/proc/meminfo'),
            $localCgroup ? $this->read('/sys/fs/cgroup/cpu.max') : null,
            $localCgroup ? $this->read('/sys/fs/cgroup/memory.max') : null,
            $free === false ? null : (int) floor($free / 1048576),
        );
    }

    private function read(string $path): ?string
    {
        $value = is_readable($path) ? @file_get_contents($path, false, null, 0, 65536) : false;

        return $value === false ? null : $value;
    }

    /** Parse Linux observations without assuming a missing limit means unlimited. */
    public function summarize(?string $status, ?string $meminfo, ?string $cpuMax, ?string $memoryMax, ?int $freeMiB): array
    {
        $affinity = null;
        if (preg_match('/^Cpus_allowed_list:\s*([0-9,-]+)$/m', $status ?? '', $matches)) {
            $count = 0;
            $last = -1;
            foreach (explode(',', $matches[1]) as $range) {
                if (! preg_match('/^(\d{1,6})(?:-(\d{1,6}))?$/D', $range, $parts)) {
                    $count = 0;
                    break;
                }
                $first = (int) $parts[1];
                $end = (int) ($parts[2] ?? $parts[1]);
                if ($first <= $last || $end < $first) {
                    $count = 0;
                    break;
                }
                $count += $end - $first + 1;
                $last = $end;
            }
            $affinity = $count > 0 ? $count * 1000 : null;
        }

        $quota = null;
        $cpuKnown = false;
        if (preg_match('/^(max|[1-9]\d{0,14}) ([1-9]\d{0,14})$/D', trim($cpuMax ?? ''), $matches)) {
            $cpuKnown = true;
            if ($matches[1] !== 'max') {
                $quota = intdiv((int) $matches[1] * 1000, (int) $matches[2]);
            }
        }

        $total = null;
        $available = null;
        if (preg_match('/^MemTotal:\s+([1-9]\d{0,14}) kB$/m', $meminfo ?? '', $matches)) {
            $total = intdiv((int) $matches[1], 1024);
        }
        if (preg_match('/^MemAvailable:\s+(\d{1,15}) kB$/m', $meminfo ?? '', $matches)) {
            $available = intdiv((int) $matches[1], 1024);
        }

        $limit = null;
        $memoryKnown = trim($memoryMax ?? '') === 'max';
        if (preg_match('/^[1-9]\d{0,17}$/D', trim($memoryMax ?? ''), $matches)) {
            $memoryKnown = true;
            $limit = intdiv((int) $matches[0], 1048576);
        }

        return [
            'cpu_affinity_millicores' => $affinity,
            'cpu_quota_millicores' => $quota,
            'cpu_quota_observed' => $cpuKnown,
            'cpu_visible_ceiling_millicores' => $affinity !== null && $cpuKnown ? min($affinity, $quota ?? $affinity) : null,
            'memory_visible_total_mib' => $total,
            'memory_visible_available_mib' => $available,
            'memory_limit_mib' => $limit,
            'memory_limit_observed' => $memoryKnown,
            'memory_visible_ceiling_mib' => $total !== null && $memoryKnown ? min($total, $limit ?? $total) : null,
            'application_storage_free_mib' => $freeMiB,
        ];
    }

    /**
     * Inputs here are normalized by the administrator-only HTTP contract.
     * The result is deliberately not a Compose configuration or an approval.
     */
    public function plan(array $resources, array $workload): array
    {
        $payloadKiB = $workload['devices'] * $workload['backups_per_device_per_day']
            * $workload['average_backup_kib'] * $workload['retention_days'];
        $payloadMiB = intdiv($payloadKiB + 1023, 1024);
        // Initial estimate: payload + equal allowance for transient/copy overhead,
        // plus 5 GiB headroom. It is not a quota or a retention setting.
        $storageMiB = $payloadMiB * 2 + 5120;
        $cpu = $resources['cpu_visible_ceiling_millicores'];
        $ram = $resources['memory_visible_ceiling_mib'];
        $available = $resources['memory_visible_available_mib'];
        $tier = match (true) {
            $cpu === null || $ram === null || $available === null => 'unverified',
            $cpu < 2000 || min($ram, $available) < 4096 => 'constrained',
            $cpu >= 8000 && min($ram, $available) >= 16384 => 'expanded',
            $cpu >= 4000 && min($ram, $available) >= 8192 => 'balanced',
            default => 'compact',
        };
        // This is a conservative suggestion only; worker settings are unchanged.
        $workers = match ($tier) {
            'expanded' => 5,
            'balanced' => 3,
            'compact' => 2,
            default => 1,
        };
        $free = $resources['application_storage_free_mib'];

        return [
            'version' => 1,
            'plan_only' => true,
            'applied' => false,
            'workload' => $workload,
            'resources' => $resources,
            'recommendation' => [
                'resource_tier' => $tier,
                'native_workers_per_supervisor_hint' => $workers,
                'estimated_payload_mib' => $payloadMiB,
                'suggested_backup_space_mib' => $storageMiB,
                'application_storage_comparison' => $free === null ? 'unverified' : ($free >= $storageMiB ? 'above_estimate' : 'below_estimate'),
                'selected_storage_requires_separate_check' => true,
            ],
        ];
    }
}
