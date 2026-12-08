"""JSON API for the Weather-Aware Truck Routing app.

Every endpoint returns JSON; errors use ``{"error": {"code", "message"}}`` so
the Next.js client can surface a toast without parsing HTML.
"""
from __future__ import annotations

import json
import logging

from django.http import JsonResponse
from django.views.decorators.http import require_GET, require_POST

from .services import geocoding, heatmap, planner
from .services.http import UpstreamError
from .services.payloads import ValidationError, parse_heatmap_request, parse_plan_request

logger = logging.getLogger(__name__)


def index(request):
    """Human friendly API index -- handy for a quick deployment smoke test."""
    return JsonResponse(
        {
            'service': 'spotter-weather-routing',
            'version': 1,
            'description': 'Weather-aware truck routing API',
            'endpoints': {
                'GET /api/health': 'Service heartbeat',
                'GET /api/geocode?q=Chicago&limit=5': 'Location search (Open-Meteo geocoding)',
                'POST /api/routes': 'Plan up to three routes with weather risk and a recommendation',
                'POST /api/heatmap': 'Hourly corridor risk matrix for the 0-48 h forecast slider',
            },
            'providers': planner.ATTRIBUTION,
        }
    )


@require_GET
def health(request):
    return JsonResponse({'status': 'ok', 'service': 'spotter-weather-routing', 'version': 1})


@require_GET
def geocode(request):
    query = (request.GET.get('q') or '').strip()
    if len(query) < 2:
        return _error('invalid_request', 'q must contain at least 2 characters', 400, 'q')

    limit = _int_param(request, 'limit', 5)
    if limit is None or not 1 <= limit <= 10:
        return _error('invalid_request', 'limit must be between 1 and 10', 400, 'limit')

    try:
        results = geocoding.geocode(query, limit)
    except UpstreamError as exc:
        logger.warning('Geocoding failed: %s', exc)
        return _upstream_error(exc)
    return JsonResponse({'query': query, 'results': results})


@require_POST
def plan_routes(request):
    payload, error = _json_body(request)
    if error is not None:
        return error

    try:
        plan_request = parse_plan_request(payload)
        result = planner.plan(plan_request)
    except ValidationError as exc:
        return _error('invalid_request', str(exc), 400, exc.field_name)
    except UpstreamError as exc:
        logger.warning('Route planning failed: %s', exc)
        return _upstream_error(exc)
    return JsonResponse(result)


@require_POST
def corridor_heatmap(request):
    payload, error = _json_body(request)
    if error is not None:
        return error

    try:
        heatmap_request = parse_heatmap_request(payload)
        result = heatmap.build(heatmap_request)
    except ValidationError as exc:
        return _error('invalid_request', str(exc), 400, exc.field_name)
    except UpstreamError as exc:
        logger.warning('Corridor heatmap failed: %s', exc)
        return _upstream_error(exc)
    return JsonResponse(result)


def _json_body(request):
    if not request.body:
        return None, _error('invalid_request', 'A JSON body is required', 400)
    try:
        return json.loads(request.body), None
    except json.JSONDecodeError:
        return None, _error('invalid_request', 'Request body must be valid JSON', 400)


def _int_param(request, name, default):
    raw = request.GET.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _error(code: str, message: str, status: int, field_name: str | None = None):
    payload: dict = {'error': {'code': code, 'message': message}}
    if field_name:
        payload['error']['field'] = field_name
    return JsonResponse(payload, status=status)


def _upstream_error(exc: UpstreamError):
    return JsonResponse(
        {
            'error': {
                'code': 'upstream_unavailable',
                'provider': exc.service,
                'message': str(exc),
            }
        },
        status=502,
    )
