<?php

use App\Services\SocialAuth\Saml2Auth;
use Laravel\Socialite\Facades\Socialite;

test('unconfigured saml routes refuse before invoking the provider or auth service', function () {
    Socialite::shouldReceive('driver')->never();
    $this->mock(Saml2Auth::class)->shouldReceive('register')->never();

    foreach ([null, '', '   '] as $metadata) {
        config(['services.saml2.metadata' => $metadata]);

        $this->get('/auth/saml2/logout')->assertNotFound();
        $this->get('/auth/redirect/saml2')->assertNotFound();
        $this->get('/auth/callback/saml2?SAMLResponse=synthetic')->assertNotFound();
        $this->post('/auth/callback/saml2', [
            'SAMLResponse' => base64_encode('<synthetic/>'),
        ])->assertNotFound();
    }
});

test('configured saml redirect and logout still reach the selected provider', function () {
    config(['services.saml2.metadata' => 'https://idp.invalid/metadata']);

    $provider = Mockery::mock();
    $provider->shouldReceive('redirect')->once()->andReturn(redirect('https://idp.invalid/login'));
    $provider->shouldReceive('logoutResponse')->once()->andReturn(response('synthetic logout'));
    Socialite::shouldReceive('driver')->with('saml2')->twice()->andReturn($provider);

    $this->get('/auth/redirect/saml2')->assertRedirect('https://idp.invalid/login');
    $this->get('/auth/saml2/logout')->assertSuccessful();
});

test('configured saml callbacks still dispatch both supported methods to the service', function () {
    config(['services.saml2.metadata' => 'https://idp.invalid/metadata']);

    $this->mock(Saml2Auth::class)->shouldReceive('register')->twice()->andReturn(redirect('/login'));

    $this->get('/auth/callback/saml2?SAMLResponse=synthetic')->assertRedirect('/login');
    $this->post('/auth/callback/saml2', ['SAMLResponse' => 'synthetic'])->assertRedirect('/login');
});

test('disabled saml configuration does not block the oauth redirect', function () {
    config([
        'services.saml2.metadata' => null,
        'services.google.redirect' => 'https://rconfig.invalid/auth/callback/google',
    ]);

    $provider = Mockery::mock();
    $provider->shouldReceive('redirect')->once()->andReturn(redirect('https://oauth.invalid/login'));
    Socialite::shouldReceive('driver')->with('google')->once()->andReturn($provider);

    $this->get('/auth/redirect/google')->assertRedirect('https://oauth.invalid/login');
});

test('local service provider metadata remains available for initial idp configuration', function () {
    config(['services.saml2.metadata' => null]);

    $provider = Mockery::mock();
    $provider->shouldReceive('getServiceProviderMetadata')->once()->andReturn(response('synthetic metadata'));
    Socialite::shouldReceive('driver')->with('saml2')->once()->andReturn($provider);

    $this->get('/auth/saml2/metadata')->assertOk()->assertSeeText('synthetic metadata');
});
