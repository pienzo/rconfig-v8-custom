<?php

use App\Services\Staging\BootstrapProfile;
use App\Services\Staging\StagingBootstrapAttemptGuard;
use App\Services\Staging\StagingBootstrapCompletionMarker;

function withProductionBootstrapFixture(Closure $exercise): void
{
    $temp = realpath(sys_get_temp_dir());
    if ($temp === false) {
        throw new RuntimeException('Cannot locate private fixture root.');
    }

    $root = $temp . '/rconfig-production-bootstrap-' . bin2hex(random_bytes(12));
    if (! mkdir($root, 0700)) {
        throw new RuntimeException('Cannot create private fixture.');
    }

    try {
        $exercise($root);
    } finally {
        foreach ([
            '.production-bootstrap-complete',
            '.production-bootstrap-attempt/completion-marker.ready',
            '.production-bootstrap-attempt',
            '.staging-bootstrap-complete',
            '.staging-bootstrap-attempt',
        ] as $name) {
            $path = $root . '/' . $name;
            if (is_link($path) || is_file($path)) {
                unlink($path);
            } elseif (is_dir($path)) {
                rmdir($path);
            }
        }
        rmdir($root);
    }
}

test('production uses its own one-shot record and completion marker', function () {
    withProductionBootstrapFixture(function (string $root): void {
        $profile = BootstrapProfile::Production;
        $guard = new StagingBootstrapAttemptGuard($profile);
        $marker = new StagingBootstrapCompletionMarker($profile);

        expect($marker->publish($root))->toBeFalse()
            ->and($guard->claim($root))->toBeTrue()
            ->and((new StagingBootstrapAttemptGuard)->claim($root))->toBeFalse()
            ->and($guard->claim($root))->toBeFalse()
            ->and($marker->publish($root))->toBeTrue()
            ->and(file_get_contents($root . '/.production-bootstrap-complete'))->toBe('production-bootstrap-v1')
            ->and(file_exists($root . '/.staging-bootstrap-complete'))->toBeFalse()
            ->and($marker->publish($root))->toBeFalse()
            ->and($guard->claim($root))->toBeFalse();
    });
});

test('a foreign staging marker including a dangling symlink prevents production claim', function () {
    withProductionBootstrapFixture(function (string $root): void {
        symlink($root . '/missing', $root . '/.staging-bootstrap-complete');

        expect((new StagingBootstrapAttemptGuard(BootstrapProfile::Production))->claim($root))->toBeFalse()
            ->and(is_link($root . '/.staging-bootstrap-complete'))->toBeTrue()
            ->and(file_exists($root . '/.production-bootstrap-attempt'))->toBeFalse();
    });
});
