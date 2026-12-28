<?php

use App\Services\SocialAuth\SocialAuthHandler;
use Illuminate\Http\Request;
use Laravel\Socialite\Facades\Socialite;

/**
 * The SSO redirect must use the provider's default HTTP client, which
 * validates TLS certificates. For SAML2 that client downloads the identity
 * provider metadata, whose signing certificate is the trust anchor for every
 * SAML login, so it must never be fetched with verification turned off.
 */
test('sso redirect keeps the default tls verifying http client', function (string $provider) {
    if ($provider === 'saml2') {
        config(['services.saml2.metadata' => 'https://idp.example.test/metadata.xml']);
    }

    $driver = Mockery::mock();
    $driver->shouldNotReceive('setHttpClient');
    $driver->shouldReceive('redirect')->once()->andReturn(redirect()->away('https://idp.example.test/login'));

    Socialite::shouldReceive('driver')->once()->with($provider)->andReturn($driver);

    $this->get("/auth/redirect/{$provider}")->assertRedirect('https://idp.example.test/login');
})->with(['saml2', 'google', 'microsoft', 'okta']);

test('saml2 driver http client verifies tls certificates', function () {
    config(['services.saml2.metadata' => 'https://idp.example.test/metadata.xml']);

    $driver = Socialite::driver('saml2');
    $client = (fn () => $this->getHttpClient())->call($driver);

    expect($client->getConfig('verify'))->not->toBeFalse();
});

test('unsupported sso provider redirects to login without building a driver', function () {
    Socialite::shouldReceive('driver')->never();

    $this->get('/auth/redirect/github')->assertRedirect('/login');
});

test('relative oauth redirects use configured app url and not the request origin', function (string $provider) {
    config([
        'app.url' => 'https://rconfig.example.test/base/',
        'services.' . $provider . '.redirect' => '/auth/callback/' . $provider,
    ]);
    app('url')->forceRootUrl('https://untrusted.example.test');

    $driver = Mockery::mock();
    $driver->shouldReceive('redirect')->once()->andReturn(redirect()->away('https://idp.example.test/login'));
    Socialite::shouldReceive('driver')->once()->with($provider)->andReturnUsing(function () use ($provider, $driver) {
        expect(config('services.' . $provider . '.redirect'))->toBe('https://rconfig.example.test/base/auth/callback/' . $provider);

        return $driver;
    });

    $this->get("/auth/redirect/{$provider}")->assertRedirect('https://idp.example.test/login');
})->with(['google', 'microsoft', 'okta']);

test('relative oauth redirects refuse an invalid configured app url', function (string $appUrl) {
    config(['app.url' => $appUrl, 'services.google.redirect' => '/auth/callback/google']);
    expect(fn () => SocialAuthHandler::normalizeOAuthRedirect('google'))->toThrow(InvalidArgumentException::class);
})->with(['not-a-url', 'ftp://rconfig.example.test']);

test('absolute oauth redirect and non oauth configuration remain unchanged', function () {
    config([
        'services.google.redirect' => 'https://rconfig.example.test/callback',
        'services.saml2.redirect' => '/local-saml',
        'services.okta.redirect' => null,
    ]);
    SocialAuthHandler::normalizeOAuthRedirect('google');
    SocialAuthHandler::normalizeOAuthRedirect('saml2');
    SocialAuthHandler::normalizeOAuthRedirect('okta');

    expect(config('services.google.redirect'))->toBe('https://rconfig.example.test/callback')
        ->and(config('services.saml2.redirect'))->toBe('/local-saml')
        ->and(config('services.okta.redirect'))->toBeNull();
});

test('oauth callback resolves the same configured redirect before reading the provider user', function (string $provider) {
    config([
        'app.url' => 'https://rconfig.example.test',
        'services.' . $provider . '.redirect' => '/auth/callback/' . $provider,
    ]);
    $syntheticUser = new stdClass;
    $driver = Mockery::mock();
    $driver->shouldReceive('user')->once()->andReturn($syntheticUser);
    Socialite::shouldReceive('driver')->once()->with($provider)->andReturnUsing(function () use ($provider, $driver) {
        expect(config('services.' . $provider . '.redirect'))->toBe('https://rconfig.example.test/auth/callback/' . $provider);

        return $driver;
    });
    $request = Request::create('/auth/callback/' . $provider, 'GET', ['code' => 'synthetic-code']);

    expect(SocialAuthHandler::checkErrors($request, $provider))->toBe($syntheticUser);
})->with(['google', 'microsoft', 'okta']);
