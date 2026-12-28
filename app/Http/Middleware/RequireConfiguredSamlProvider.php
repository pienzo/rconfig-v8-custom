<?php

namespace App\Http\Middleware;

use Closure;
use Illuminate\Http\Request;
use Symfony\Component\HttpFoundation\Response;

class RequireConfiguredSamlProvider
{
    public function handle(Request $request, Closure $next): Response
    {
        $provider = $request->route('provider');

        // Apply only to the generic SAML dispatch and the static SAML logout
        // route that uses this middleware. Other OAuth providers are unchanged.
        if ($provider === null || $provider === 'saml2') {
            $metadata = config('services.saml2.metadata');

            // Refuse an unavailable provider before its binding/XML parser
            // can consume any request data. The login UI uses this same setting.
            abort_unless(is_string($metadata) && trim($metadata) !== '', 404);
        }

        return $next($request);
    }
}
