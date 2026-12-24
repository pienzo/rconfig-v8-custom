<?php

namespace App\Http\Controllers\Api;

use App\Http\Controllers\Controller;
use App\Services\Deployment\PortableSetupPlanner;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;
use Illuminate\Validation\Rule;

final class PortableSetupController extends Controller
{
    public function index(Request $request, PortableSetupPlanner $planner): JsonResponse
    {
        abort_unless($request->user()?->isAdmin(), 403);

        return response()->json([
            'resources' => $planner->resources(),
            'runtime' => [
                'managed' => config('external-backups.runtime_enabled') === true
                    && config('external-backups.queue_enabled') === true
                    && config('external-backups.receipt_acceptance_enabled') === true
                    && config('external-backups.finalization_approved') === true
                    && config('external-backups.trusted_delivery_required') === true,
                'local_presence' => config('local-backup-presence.runtime_enabled') === true
                    && config('local-backup-presence.queue_enabled') === true,
                'automatic_notifications' => config('custom-backup-notifications.enabled') === true,
            ],
        ])->header('Cache-Control', 'no-store');
    }

    public function plan(Request $request, PortableSetupPlanner $planner): JsonResponse
    {
        abort_unless($request->user()?->isAdmin(), 403);

        $data = $request->validate([
            'devices' => ['required', 'integer', 'min:1', 'max:10000'],
            'backups_per_device_per_day' => ['required', 'integer', 'min:1', 'max:24'],
            'average_backup_kib' => ['required', 'integer', 'min:1', 'max:102400'],
            'retention_days' => ['required', 'integer', 'min:1', 'max:3650'],
            'storage' => ['required', Rule::in(['named_volume', 'existing_directory'])],
            'backup_modes' => ['required', 'array', 'min:1', 'max:3', 'list'],
            'backup_modes.*' => ['required', 'string', 'distinct', Rule::in(['native', 'local_presence', 'managed_sftp'])],
            'notification_channels' => ['present', 'array', 'max:3', 'list'],
            'notification_channels.*' => ['required', 'string', 'distinct', Rule::in(['email', 'telegram', 'whatsapp'])],
        ]);
        $workload = [
            'devices' => (int) $data['devices'],
            'backups_per_device_per_day' => (int) $data['backups_per_device_per_day'],
            'average_backup_kib' => (int) $data['average_backup_kib'],
            'retention_days' => (int) $data['retention_days'],
            'storage' => $data['storage'],
            'backup_modes' => $data['backup_modes'],
            'notification_channels' => $data['notification_channels'],
        ];

        return response()->json($planner->plan($planner->resources(), $workload))
            ->header('Cache-Control', 'no-store');
    }
}
