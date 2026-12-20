<?php

namespace App\Jobs;

use App\Services\Notifications\LocalPresenceNotificationDispatcher;
use Illuminate\Bus\Queueable;
use Illuminate\Contracts\Queue\ShouldBeUnique;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Bus\Dispatchable;
use Illuminate\Queue\InteractsWithQueue;
use Illuminate\Queue\SerializesModels;
use Illuminate\Support\Facades\Log;
use Throwable;

final class LocalPresenceNotificationJob implements ShouldBeUnique, ShouldQueue
{
    use Dispatchable, InteractsWithQueue, Queueable, SerializesModels;

    public int $uniqueFor = 180;
    public int $tries = 1;
    public int $timeout = 60;

    public function __construct(public readonly int $runId, public readonly string $channel)
    {
        $this->onConnection('redis_backup_notifications');
        $this->onQueue('BackupNotifications');
    }

    public function uniqueId(): string
    {
        return $this->runId . ':' . $this->channel;
    }

    public function handle(LocalPresenceNotificationDispatcher $dispatcher): void
    {
        try {
            $dispatcher->dispatch($this->runId, $this->channel);
        } catch (Throwable) {
            Log::warning('Local presence notification dispatch could not complete.', [
                'run_id' => $this->runId,
                'channel' => $this->channel,
            ]);
        }
    }
}
