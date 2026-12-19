<?php

namespace App\Services\Notifications;

use App\Jobs\LocalPresenceNotificationJob;
use Carbon\CarbonImmutable;
use Illuminate\Database\Query\Builder;

final class LocalPresenceNotificationReconciler
{
    private const CHANNEL_FLAGS = [
        'email' => 'rconfig-backup-email.enabled',
        'telegram' => 'rconfig-telegram.enabled',
        'whatsapp' => 'rconfig-whatsapp.enabled',
    ];

    public function cutoff(string $channel): ?string
    {
        if (config('rConfig.is_demo', false)
            || config('local-backup-presence.runtime_enabled', false) !== true
            || config('local-backup-presence.queue_enabled', false) !== true
            || config('custom-backup-notifications.enabled', false) !== true
            || config('custom-backup-notifications.local_presence_enabled', false) !== true
            || ! isset(self::CHANNEL_FLAGS[$channel])
            || config(self::CHANNEL_FLAGS[$channel], false) !== true) {
            return null;
        }

        $raw = config('custom-backup-notifications.local_presence_from_utc');
        if (! is_string($raw) || preg_match('/\A\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\z/', $raw) !== 1) {
            return null;
        }

        try {
            $date = CarbonImmutable::createFromFormat('!Y-m-d H:i:s', $raw, 'UTC');
        } catch (\InvalidArgumentException) {
            return null;
        }

        if (! $date || $date->format('Y-m-d H:i:s') !== $raw) {
            return null;
        }

        if ($this->events($channel) === []) {
            return null;
        }

        if ($channel === 'whatsapp') {
            if (config('rconfig-whatsapp.presence_policy_approved', false) !== true) {
                return null;
            }

            return app(WhatsAppNotificationActivation::class)->cutoff($raw);
        }

        return $raw;
    }

    /** @return list<string> */
    private function events(string $channel): array
    {
        $raw = config('custom-backup-notifications.local_presence_events_' . $channel);
        if (! is_string($raw) || trim($raw) === '') {
            return [];
        }

        $events = array_map('trim', explode(',', $raw));
        if (array_diff($events, BackupMessageTemplateRenderer::PRESENCE_EVENTS) !== []) {
            return [];
        }

        return array_values(array_unique($events));
    }

    private function candidates(string $channel, string $cutoff): Builder
    {
        return LocalPresenceNotificationOutcome::query()
            ->where('runs.scheduled_at_utc', '>=', $cutoff)
            ->whereIn('runs.status', array_map(static fn (string $event): string => substr($event, 9), $this->events($channel)))
            ->whereNotExists(function (Builder $query) use ($channel): void {
                $query->selectRaw('1')->from('custom_backup_notification_deliveries as deliveries')
                    ->where('deliveries.source_type', 'local-presence')
                    ->whereColumn('deliveries.source_id', 'runs.id')
                    ->where('deliveries.channel', $channel)
                    ->where('deliveries.status', '<>', 'pending');
            });
    }

    public function eligible(int $runId, string $channel): bool
    {
        $cutoff = $this->cutoff($channel);

        return $cutoff !== null && $this->candidates($channel, $cutoff)->where('runs.id', $runId)->exists();
    }

    public function enqueue(): void
    {
        foreach (array_keys(self::CHANNEL_FLAGS) as $channel) {
            $cutoff = $this->cutoff($channel);
            if ($cutoff === null) {
                continue;
            }

            // Limit each scheduler tick; the durable terminal rows are the
            // recovery source if Redis is unavailable or a worker disappears.
            $ids = app(BackupNotificationReconciliationBatch::class)->next(
                $this->candidates($channel, $cutoff), 'local-presence', $channel, 'runs.id'
            );
            foreach ($ids as $id) {
                LocalPresenceNotificationJob::dispatch((int) $id, $channel);
            }
        }
    }
}
