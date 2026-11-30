<?php

namespace App\Casts;

use DateTimeInterface;
use Illuminate\Contracts\Database\Eloquent\CastsAttributes;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Support\Carbon;
use InvalidArgumentException;

/**
 * External backup and Local Presence DATETIME columns store UTC values, not application
 * wall time. Eloquent's normal datetime cast can normalize nonexistent local
 * times at DST transitions before writing an otherwise valid UTC value.
 */
final class LocalBackupPresenceUtcDateTime implements CastsAttributes
{
    public $withoutObjectCaching = true;

    public function get(Model $model, string $key, mixed $value, array $attributes): ?Carbon
    {
        return $this->normalize($value);
    }

    public function set(Model $model, string $key, mixed $value, array $attributes): ?string
    {
        return $this->normalize($value)?->format('Y-m-d H:i:s');
    }

    private function normalize(mixed $value): ?Carbon
    {
        if ($value === null) {
            return null;
        }
        if ($value instanceof DateTimeInterface) {
            return Carbon::instance($value)->utc();
        }
        if (! is_string($value)) {
            throw new InvalidArgumentException('Backup UTC datetime must be a string or date instance.');
        }

        return Carbon::parse($value, 'UTC')->utc();
    }
}
