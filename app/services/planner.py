"""Route planning orchestration.

Flow: OSRM candidates -> checkpoint sampling -> batched weather lookup ->
per-checkpoint risk -> route summaries -> recommendation. Keeping the pipeline
in one place makes the recommendation easy to audit and test with mocked
upstreams.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Sequence

from django.conf import settings

from . import risk, routing, weather
from .http import UpstreamError
from .payloads import PlanRequest

ATTRIBUTION = {
    'routing': 'OSRM demo server · © OpenStreetMap contributors',
    'weather': 'Open-Meteo · CC BY 4.0',
    'geocoding': 'Open-Meteo Geocoding · GeoNames',
}


def plan(request: PlanRequest) -> dict:
    """Build the full plan response for a validated request."""
    candidates = routing.plan_candidates(
        request.origin, request.destination, limit=settings.MAX_ROUTE_OPTIONS
    )
    if not candidates:
        raise UpstreamError('OSRM routing', 'No route could be found between these locations')

    sampled: list[list[routing.RoutePosition]] = [
        routing.sample_positions(
            candidate, request.sample_interval_miles, settings.MAX_CHECKPOINTS_PER_ROUTE
        )
        for candidate in candidates
    ]

    weather_points: list[tuple[float, float, datetime]] = []
    for positions in sampled:
        for position in positions:
            eta = request.departure + timedelta(hours=position.hours_from_start)
            weather_points.append((position.lat, position.lon, eta))
    weather_samples = weather.weather_at_points(weather_points)

    routes: list[dict] = []
    cursor = 0
    for index, (candidate, positions) in enumerate(zip(candidates, sampled)):
        count = len(positions)
        route_samples = weather_samples[cursor : cursor + count]
        cursor += count

        checkpoints = _build_checkpoints(positions, route_samples, request)
        summary = risk.summarize(checkpoints, candidate.distance_miles, candidate.duration_hours)
        routes.append(
            {
                'id': f'route-{index + 1}',
                'label': f'Route {index + 1}',
                'strategy': candidate.strategy,
                'distance_miles': round(candidate.distance_miles, 1),
                'duration_hours': round(candidate.duration_hours, 2),
                'eta': iso(request.departure + timedelta(hours=candidate.duration_hours)),
                'geometry': candidate.display_geometry(),
                'checkpoints': checkpoints,
                'summary': summary,
                'tags': [],
                'via': candidate.via.as_dict() if candidate.via else None,
                'recommended': False,
            }
        )

    _apply_tags(routes)
    recommendation = _recommend(routes)
    for route in routes:
        route['recommended'] = route['id'] == recommendation['route_id']

    warnings = list(request.warnings)
    warnings.extend(_route_warnings(routes, recommendation, request.load_lbs))

    return {
        'request': {
            'origin': request.origin.as_dict(),
            'destination': request.destination.as_dict(),
            'departure': iso(request.departure),
            'load_lbs': request.load_lbs,
            'sample_interval_miles': request.sample_interval_miles,
        },
        'routes': routes,
        'recommended_route_id': recommendation['route_id'],
        'recommendation': recommendation,
        'load_rules': risk.describe_load_rules(request.load_lbs),
        'warnings': warnings,
        'attribution': ATTRIBUTION,
        'generated_at': iso(datetime.now(dt_timezone.utc)),
    }


def iso(moment: datetime) -> str:
    """Serialise an aware datetime as a compact ISO 8601 UTC string."""
    return moment.astimezone(dt_timezone.utc).isoformat().replace('+00:00', 'Z')


def _build_checkpoints(
    positions: Sequence[routing.RoutePosition],
    samples: Sequence[weather.WeatherSample | None],
    request: PlanRequest,
) -> list[dict]:
    checkpoints: list[dict] = []
    for position, sample in zip(positions, samples):
        eta = request.departure + timedelta(hours=position.hours_from_start)
        verdict = risk.classify_checkpoint(
            wind_mph=sample.wind_mph if sample else None,
            rain_in_hr=sample.rain_in_hr if sample else None,
            snow_in_hr=sample.snow_in_hr if sample else None,
            load_lbs=request.load_lbs,
        )
        checkpoints.append(
            {
                'mile': round(position.mile, 1),
                'lat': round(position.lat, 5),
                'lon': round(position.lon, 5),
                'eta': iso(eta),
                'hours_from_start': round(position.hours_from_start, 2),
                'wind_mph': round(sample.wind_mph, 1) if sample else None,
                'gust_mph': round(sample.gust_mph, 1) if sample else None,
                'rain_in_hr': round(sample.rain_in_hr, 2) if sample else None,
                'snow_in_hr': round(sample.snow_in_hr, 2) if sample else None,
                'temp_f': round(sample.temp_f, 1) if sample else None,
                'weather_code': sample.weather_code if sample else None,
                'weather_available': sample is not None,
                'risk': verdict.risk,
                'risk_score': verdict.score,
                'wind_risk': verdict.wind_risk,
                'conditions': verdict.conditions,
                'hazards': list(verdict.hazards),
                'load_rule': verdict.load_rule,
            }
        )
    return checkpoints


def _apply_tags(routes: list[dict]) -> None:
    """Attach short badges shown on the route cards."""
    if not routes:
        return
    fastest = min(routes, key=lambda route: route['duration_hours'])
    shortest = min(routes, key=lambda route: route['distance_miles'])
    calmest = min(
        routes,
        key=lambda route: (
            route['summary']['severe_miles'] + route['summary']['no_travel_miles'],
            route['summary']['high_miles'],
            route['summary']['average_risk_score'],
        ),
    )
    fastest['tags'].append('Fastest')
    if shortest is not fastest:
        shortest['tags'].append('Shortest')
    if shortest is fastest:
        fastest['tags'].append('Shortest')
    if calmest is not fastest and calmest is not shortest:
        calmest['tags'].append('Calmest weather')
    for route in routes:
        if route['strategy'] == 'via-point':
            route['tags'].append('Alternate corridor')


def _recommend(routes: list[dict]) -> dict:
    """Rank routes with the specification's priority order."""
    ranked = sorted(
        routes,
        key=lambda route: risk.ranking_key(
            route['summary'], route['duration_hours'], route['distance_miles']
        ),
    )
    if not ranked:
        return {'route_id': None, 'ranked_route_ids': [], 'reasoning': '', 'criteria': []}

    best = ranked[0]
    runner_up = ranked[1] if len(ranked) > 1 else None
    summary = best['summary']
    return {
        'route_id': best['id'],
        'ranked_route_ids': [route['id'] for route in ranked],
        'reasoning': _reasoning(best, runner_up),
        'criteria': [
            'Fewest severe miles (no-travel miles count as severe or worse)',
            'Fewest high risk miles',
            'Lowest mileage weighted average risk',
            'Shortest travel time',
        ],
        'score': {
            'severe_or_worse_miles': round(
                summary['severe_miles'] + summary['no_travel_miles'], 1
            ),
            'high_miles': summary['high_miles'],
            'average_risk_score': summary['average_risk_score'],
            'duration_hours': best['duration_hours'],
        },
    }

    return moment.astimezone(dt_timezone.utc).isoformat().replace('+00:00', 'Z')



def _reasoning(best: dict, runner_up: dict | None) -> str:
    summary = best['summary']
    severe_or_worse = summary['severe_miles'] + summary['no_travel_miles']
    parts = [
        f"{best['label']} ranks first with {severe_or_worse:.0f} mi at severe or worse "
        f"({summary['no_travel_miles']:.0f} mi no-travel), "
        f"{summary['high_miles']:.0f} mi high risk, an average risk score of "
        f"{summary['average_risk_score']:.2f} and {format_duration(best['duration_hours'])} of driving."
    ]

    if runner_up is None:
        parts.append('No alternative routes were available for this lane.')
        return ' '.join(parts)

    other = runner_up['summary']
    other_severe = other['severe_miles'] + other['no_travel_miles']
    if other_severe > severe_or_worse:
        parts.append(
            f'It cuts {other_severe - severe_or_worse:.0f} mi of severe/no-travel exposure '
            f"compared with {runner_up['label']}."
        )
    elif other['high_miles'] > summary['high_miles']:
        parts.append(
            f"It has {other['high_miles'] - summary['high_miles']:.0f} fewer high risk miles "
            f"than {runner_up['label']}."
        )
    elif other['average_risk_score'] > summary['average_risk_score']:
        parts.append(
            f"Its average risk score is lower than {runner_up['label']} "
            f"({summary['average_risk_score']:.2f} vs {other['average_risk_score']:.2f})."
        )
    else:
        parts.append(
            f"It is {abs(runner_up['duration_hours'] - best['duration_hours']):.1f} h faster "
            f"than {runner_up['label']} with equal weather exposure."
        )
    return ' '.join(parts)


def _route_warnings(routes: list[dict], recommendation: dict, load_lbs: float) -> list[str]:
    warnings: list[str] = []
    if len(routes) < settings.MAX_ROUTE_OPTIONS:
        warnings.append(
            f'Only {len(routes)} distinct routing option(s) were available for this lane.'
        )

    escalated = sum(route['summary'].get('escalated_checkpoints', 0) for route in routes)
    if escalated:
        warnings.append(
            f'Load rules escalated the wind risk at {escalated} checkpoint(s) for a '
            f'{load_lbs:,.0f} lb load.'
        )

    if any(route['summary']['no_travel_miles'] > 0 for route in routes):
        warnings.append(
            'At least one option crosses no-travel conditions; consider shifting the departure time.'
        )

    recommended = next(
        (route for route in routes if route['id'] == recommendation.get('route_id')), None
    )
    if recommended and recommended['summary']['no_travel_miles'] > 0:
        warnings.append(
            'The recommended route still includes '
            f"{recommended['summary']['no_travel_miles']:.0f} mi of no-travel conditions."
        )

    missing = sum(
        1
        for route in routes
        for checkpoint in route['checkpoints']
        if not checkpoint['weather_available']
    )
    if missing:
        warnings.append(
            f'Weather data was unavailable for {missing} checkpoint(s); they were treated as low risk.'
        )
    return warnings


def format_duration(hours: float) -> str:
    """Format a decimal hour count as ``Xh YYm``."""
    total_minutes = int(round(max(hours, 0.0) * 60))
    return f'{total_minutes // 60}h {total_minutes % 60:02d}m'
