<?php

namespace App\Services\Notifications;

use App\Models\CustomBackupNotificationTemplate;
use App\Models\LocalBackupPresenceRun;
use Illuminate\Support\Facades\DB;
use LogicException;

final class LocalPresenceNotificationDispatcher
{
    public function __construct(
        private readonly LocalPresenceNotificationReconciler $reconciler,
        private readonly BackupMessageTemplateRenderer $renderer,
        private readonly LocalPresenceNotificationMessage $messages,
        private readonly BackupNotificationDeliveryAttempt $attempts,
        private readonly SecureBackupEmailTransport $email,
        private readonly TelegramBotTransport $telegram,
    ) {}

    public function dispatch(int $runId, string $channel): string
    {
        if ($this->reconciler->cutoff($channel) === null) {
            return 'skipped';
        }

        if (DB::connection()->transactionLevel() !== 0) {
            throw new LogicException('Dispatch requires a committed local presence observation.');
        }

        if (! $this->reconciler->eligible($runId, $channel)) {
            return 'skipped';
        }

        $run = LocalBackupPresenceRun::query()->findOrFail($runId);
        ['event' => $event, 'values' => $values] = $this->messages->metadata($run);

        if ($channel === 'whatsapp') {
            $parameters = app(WhatsAppBackupTemplateParameters::class)->render($event, $values);
            $prepared = app(WhatsAppCloudTemplateTransport::class)->prepareAutomatic($event, $parameters);
            $destination = $prepared['destination'];
            $send = $prepared['send'];
        } else {
            $stored = CustomBackupNotificationTemplate::query()
                ->where('channel', $channel)->where('event_type', $event)->first();
            $template = $stored === null
                ? $this->renderer->defaults($channel, $event)
                : ['title' => (string) $stored->title, 'body' => (string) $stored->body];
            $body = $template['body'];
            if (! str_contains($body, LocalPresenceNotificationMessage::EVIDENCE_NOTICE)) {
                $body .= "\n\n" . LocalPresenceNotificationMessage::EVIDENCE_NOTICE;
            }
            $message = $this->renderer->render($channel, $template['title'], $body, $values);
            if ($channel === 'email') {
                $prepared = $this->email->prepare($message['title'], $message['body']);
                $destination = $prepared['destination'];
                $send = $prepared['send'];
            } else {
                $text = $message['formatted_text'];
                $destination = $this->telegram->automaticDestinationKey($text);
                $send = function () use ($text, $destination): void {
                    if (! hash_equals($destination, $this->telegram->automaticDestinationKey($text))) {
                        throw new LogicException('Telegram destination changed.');
                    }

                    $this->telegram->send($text);
                };
            }
        }

        $deliveryId = $this->intent($runId, $event, $channel, $destination);
        if ($deliveryId === null) {
            return 'skipped';
        }

        return $this->attempts->attempt($deliveryId, function () use ($runId, $channel, $send): void {
            if ($this->reconciler->cutoff($channel) === null) {
                throw new LogicException('Local presence notification approval changed.');
            }

            $send();
        });
    }

    private function intent(int $id, string $event, string $channel, string $destination): ?int
    {
        return DB::transaction(function () use ($id, $event, $channel, $destination): ?int {
            $run = LocalBackupPresenceRun::query()->whereKey($id)->lockForUpdate()->first();
            if ($run === null || 'presence.' . $run->status !== $event
                || ! $this->reconciler->eligible($id, $channel)) {
                return null;
            }

            $identity = [
                'source_type' => 'local-presence',
                'source_id' => $id,
                'event_type' => $event,
                'channel' => $channel,
                'destination_key' => $destination,
            ];
            $existing = DB::table('custom_backup_notification_deliveries')
                ->where('source_type', 'local-presence')->where('source_id', $id)->where('channel', $channel)->first();
            if ($existing !== null) {
                return $existing->destination_key === $destination && $existing->event_type === $event
                    ? (int) $existing->id : null;
            }

            return (int) DB::table('custom_backup_notification_deliveries')->insertGetId([
                ...$identity,
                'status' => 'pending',
                'created_at' => now(),
                'updated_at' => now(),
            ]);
        }, 3);
    }
}
