"""Minimal CORS middleware for the Spotter JSON API.

The Next.js frontend is served from a different origin (``localhost:3001`` in
development, Vercel in production), so the API must answer CORS preflights and
attach ``Access-Control-Allow-Origin`` headers. The rule set is a plain origin
allow list, so a ~40 line middleware keeps the serverless bundle small instead
of pulling in ``django-cors-headers``.
"""
from __future__ import annotations

import re

from django.conf import settings
from django.http import HttpResponse

_VERCEL_ORIGIN = re.compile(r'^https://[a-z0-9-]+(?:\.[a-z0-9-]+)*\.vercel\.app$')

ALLOWED_METHODS = 'GET, POST, OPTIONS'
ALLOWED_HEADERS = 'Content-Type, Accept'
MAX_AGE_SECONDS = '86400'


class CorsMiddleware:
    """Allow the configured frontend origins to call the JSON API."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        origin = request.headers.get('Origin', '')
        allowed = is_allowed_origin(origin)

        wants_preflight = (
            request.method == 'OPTIONS'
            and 'Access-Control-Request-Method' in request.headers
        )
        if allowed and wants_preflight:
            response = HttpResponse(status=204)
        else:
            response = self.get_response(request)

        if allowed:
            response['Access-Control-Allow-Origin'] = origin
            response['Access-Control-Allow-Methods'] = ALLOWED_METHODS
            response['Access-Control-Allow-Headers'] = ALLOWED_HEADERS
            response['Access-Control-Max-Age'] = MAX_AGE_SECONDS
            response['Vary'] = 'Origin'
        return response


def is_allowed_origin(origin: str) -> bool:
    """Return True when ``origin`` may call the API."""
    if not origin:
        return False
    if origin in settings.FRONTEND_ALLOWED_ORIGINS:
        return True
    if settings.ALLOW_VERCEL_APP_ORIGINS and _VERCEL_ORIGIN.match(origin):
        return True
    return False
