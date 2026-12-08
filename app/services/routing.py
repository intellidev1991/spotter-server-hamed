"""OSRM client and route candidate generation.

Why this module does more than "call an API": the public OSRM demo server
usually returns one or two routes for ``alternatives=true`` (verified against
several US city pairs). To honour the "3 route options" requirement we
synthesise extra candidates by routing through a via point pushed sideways off
the primary corridor, then de-duplicate them.

Every candidate keeps OSRM's per-segment ``distance``/``duration`` annotations
concatenated across legs (verified: annotation segments == geometry points - 1
for multi-via routes), so checkpoint ETAs are interpolated from real travel
times instead of a constant average speed.
"""
from __future__ import annotations

import bisect
import hashlib
import json
import math
from dataclasses import dataclass
from typing import Iterable, Iterator, Sequence

from django.conf import settings
from django.core.cache import cache

from .http import UpstreamError, get_json

METERS_PER_MILE = 1609.344
EARTH_RADIUS_MILES = 3958.7613
DISTINCT_LENGTH_RATIO = 0.01  # routes closer than 1% in length are duplicates
MAX_DETOUR_RATIO = 1.75  # a synthesised option may not be 75% longer
DEFAULT_SIMPLIFY_TOLERANCE = 0.0008  # ~90 m, plenty for country level zoom
MAX_DISPLAY_POINTS = 1200


@dataclass(frozen=True)
class Coordinate:
    """A WGS84 point with an optional human readable label."""

    lat: float
    lon: float
    label: str = ''

    def as_dict(self) -> dict:
        payload: dict = {'lat': round(self.lat, 5), 'lon': round(self.lon, 5)}
        if self.label:
            payload['label'] = self.label
        return payload


@dataclass(frozen=True)
class RoutePosition:
    """A point along a route with its distance and elapsed time from the start."""

    mile: float
    lat: float
    lon: float
    hours_from_start: float


@dataclass
class RouteCandidate:
    """A routing option with full resolution geometry and per-point timings."""

    geometry: list[tuple[float, float]]
    cumulative_miles: list[float]
    cumulative_hours: list[float]
    distance_miles: float
    duration_hours: float
    strategy: str
    via: Coordinate | None = None

    def display_geometry(self) -> list[list[float]]:
        """Return a down-sampled ``[[lat, lon], ...]`` payload for the browser."""
        simplified = simplify_geometry(self.geometry)
        return [[round(lat, 5), round(lon, 5)] for lat, lon in simplified]


def haversine_miles(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great circle distance between two ``(lat, lon)`` pairs in miles."""
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    delta_lat = lat2 - lat1
    delta_lon = lon2 - lon1
    h = math.sin(delta_lat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lon / 2) ** 2
    return 2 * EARTH_RADIUS_MILES * math.asin(min(1.0, math.sqrt(h)))


def bearing_degrees(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Initial bearing from ``a`` to ``b`` in degrees clockwise from north."""
    lat1, lat2 = math.radians(a[0]), math.radians(b[0])
    delta_lon = math.radians(b[1] - a[1])
    x = math.sin(delta_lon) * math.cos(lat2)
    y = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(delta_lon)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def destination_point(
    origin: tuple[float, float], bearing: float, distance_miles: float
) -> tuple[float, float]:
    """Point ``distance_miles`` away from ``origin`` along ``bearing``."""
    angular = distance_miles / EARTH_RADIUS_MILES
    theta = math.radians(bearing)
    lat1, lon1 = math.radians(origin[0]), math.radians(origin[1])
    lat2 = math.asin(
        math.sin(lat1) * math.cos(angular) + math.cos(lat1) * math.sin(angular) * math.cos(theta)
    )
    lon2 = lon1 + math.atan2(
        math.sin(theta) * math.sin(angular) * math.cos(lat1),
        math.cos(angular) - math.sin(lat1) * math.sin(lat2),
    )
    return math.degrees(lat2), (math.degrees(lon2) + 540.0) % 360.0 - 180.0


def interpolate_position(
    geometry: Sequence[tuple[float, float]],
    cumulative_miles: Sequence[float],
    cumulative_hours: Sequence[float],
    target_mile: float,
) -> RoutePosition:
    """Interpolate the position/timing at ``target_mile`` along the route."""
    if len(geometry) == 1:
        return RoutePosition(0.0, geometry[0][0], geometry[0][1], 0.0)

    index = bisect.bisect_right(cumulative_miles, target_mile) - 1
    index = min(max(index, 0), len(geometry) - 2)
    span = cumulative_miles[index + 1] - cumulative_miles[index]
    fraction = 0.0 if span <= 0 else (target_mile - cumulative_miles[index]) / span
    fraction = min(max(fraction, 0.0), 1.0)

    start, end = geometry[index], geometry[index + 1]
    hours = cumulative_hours[index] + fraction * (
        cumulative_hours[index + 1] - cumulative_hours[index]
    )
    return RoutePosition(
        mile=target_mile,
        lat=start[0] + fraction * (end[0] - start[0]),
        lon=start[1] + fraction * (end[1] - start[1]),
        hours_from_start=hours,
    )


def sample_positions(
    candidate: RouteCandidate,
    interval_miles: float,
    max_points: int | None = None,
) -> list[RoutePosition]:
    """Sample a candidate every ``interval_miles`` starting at the origin.

    The destination is always included so the final segment is represented.
    """
    distance = max(candidate.distance_miles, 0.0)
    step = float(interval_miles) if interval_miles and interval_miles > 0 else 25.0
    if distance <= 0:
        return [interpolate_position(candidate.geometry, candidate.cumulative_miles, candidate.cumulative_hours, 0.0)]

    targets = [index * step for index in range(int(math.floor(distance / step)) + 1)]
    if distance - targets[-1] > 0.5:
        targets.append(distance)
    if max_points and len(targets) > max_points:
        ratio = (len(targets) - 1) / max(max_points - 1, 1)
        thinned = [targets[int(index * ratio)] for index in range(max_points - 1)]
        targets = sorted({*thinned, distance})

    return [
        interpolate_position(
            candidate.geometry, candidate.cumulative_miles, candidate.cumulative_hours, target
        )
        for target in targets
    ]


def sample_geometry(
    geometry: Sequence[tuple[float, float]], interval_miles: float, max_points: int | None = None
) -> list[RoutePosition]:
    """Sample a bare geometry (used by the corridor heatmap)."""
    cumulative = geometry_cumulative_miles(geometry)
    total = cumulative[-1] if cumulative else 0.0
    pseudo = RouteCandidate(
        geometry=list(geometry),
        cumulative_miles=cumulative,
        cumulative_hours=[0.0 for _ in cumulative],
        distance_miles=total,
        duration_hours=0.0,
        strategy='geometry',
    )
    return sample_positions(pseudo, interval_miles, max_points)


def simplify_geometry(
    geometry: Sequence[tuple[float, float]],
    tolerance: float = DEFAULT_SIMPLIFY_TOLERANCE,
    max_points: int = MAX_DISPLAY_POINTS,
) -> list[tuple[float, float]]:
    """Douglas-Peucker simplification for the browser payload."""
    if len(geometry) <= 2:
        return list(geometry)

    simplified = _douglas_peucker(geometry, tolerance)
    current = tolerance
    while len(simplified) > max_points and current < 0.2:
        current *= 1.6
        simplified = _douglas_peucker(geometry, current)
    return simplified


def _douglas_peucker(
    points: Sequence[tuple[float, float]], tolerance: float
) -> list[tuple[float, float]]:
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack: list[tuple[int, int]] = [(0, len(points) - 1)]

    while stack:
        start, end = stack.pop()
        if end <= start + 1:
            continue
        worst_distance = -1.0
        worst_index = -1
        for index in range(start + 1, end):
            distance = _point_to_segment_distance(points[index], points[start], points[end])
            if distance > worst_distance:
                worst_distance = distance
                worst_index = index
        if worst_distance > tolerance and worst_index > 0:
            keep[worst_index] = True
            stack.append((start, worst_index))
            stack.append((worst_index, end))

    return [point for point, marked in zip(points, keep) if marked]


def _point_to_segment_distance(
    point: tuple[float, float], start: tuple[float, float], end: tuple[float, float]
) -> float:
    """Planar point/segment distance in degrees, longitude scaled by latitude."""
    scale = math.cos(math.radians(point[0])) or 1e-6
    px, py = point[1] * scale, point[0]
    ax, ay = start[1] * scale, start[0]
    bx, by = end[1] * scale, end[0]
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)
    t = min(max(t, 0.0), 1.0)
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def geometry_cumulative_miles(geometry: Sequence[tuple[float, float]]) -> list[float]:
    """Haversine cumulative mileage for a geometry without provider metadata."""
    cumulative = [0.0]
    for index in range(1, len(geometry)):
        cumulative.append(cumulative[-1] + haversine_miles(geometry[index - 1], geometry[index]))
    return cumulative


# ---------------------------------------------------------------------------
# OSRM client and candidate generation
# ---------------------------------------------------------------------------


def plan_candidates(
    origin: Coordinate, destination: Coordinate, limit: int | None = None
) -> list[RouteCandidate]:
    """Return up to ``limit`` distinct routing options, fastest first."""
    max_routes = limit or settings.MAX_ROUTE_OPTIONS
    raw_routes = _osrm_routes([origin, destination], alternatives=max_routes > 1)

    candidates: list[RouteCandidate] = []
    for index, raw in enumerate(raw_routes[:max_routes]):
        candidates.append(_build_candidate(raw, 'osrm' if index == 0 else 'osrm-alternative'))
    if not candidates:
        raise UpstreamError('OSRM routing', 'No route could be found between these locations')

    primary = candidates[0]
    if len(candidates) < max_routes:
        for via in _via_candidates(primary):
            try:
                via_routes = _osrm_routes([origin, via, destination], alternatives=False)
            except UpstreamError:
                continue  # one shaped attempt failing must not break the whole plan
            if not via_routes:
                continue
            shaped = _build_candidate(via_routes[0], 'via-point', via)
            if _is_acceptable(shaped, candidates, primary):
                candidates.append(shaped)
                if len(candidates) >= max_routes:
                    break

    candidates.sort(key=lambda candidate: candidate.duration_hours)
    return candidates[:max_routes]


def _osrm_routes(coordinates: Sequence[Coordinate], *, alternatives: bool) -> list[dict]:
    """Call the OSRM route service and return its raw route objects."""
    path = ';'.join(f'{point.lon:.6f},{point.lat:.6f}' for point in coordinates)
    url = f'{settings.OSRM_BASE_URL}/route/v1/{settings.OSRM_PROFILE}/{path}'
    payload = get_json(
        'OSRM routing',
        url,
        params={
            'alternatives': 'true' if alternatives else 'false',
            'overview': 'full',
            'geometries': 'geojson',
            'steps': 'false',
            'annotations': 'distance,duration',
        },
        timeout=settings.ROUTING_TIMEOUT_SECONDS,
    )
    if payload.get('code') != 'Ok':
        raise UpstreamError(
            'OSRM routing', payload.get('message') or 'OSRM could not find a route'
        )
    return payload.get('routes') or []


def _build_candidate(raw: dict, strategy: str, via: Coordinate | None = None) -> RouteCandidate:
    """Turn an OSRM route object into a :class:`RouteCandidate`."""
    try:
        coordinates = raw['geometry']['coordinates']
    except (KeyError, TypeError) as exc:
        raise UpstreamError('OSRM routing', 'OSRM returned an unexpected payload') from exc

    geometry = [(float(lat), float(lon)) for lon, lat in coordinates]
    if len(geometry) < 2:
        raise UpstreamError('OSRM routing', 'OSRM returned a route without geometry')

    segment_miles, segment_hours = _route_segments(raw, geometry)
    cumulative_miles = [0.0]
    cumulative_hours = [0.0]
    for miles, hours in zip(segment_miles, segment_hours):
        cumulative_miles.append(cumulative_miles[-1] + miles)
        cumulative_hours.append(cumulative_hours[-1] + hours)

    raw_distance = float(raw.get('distance') or 0.0)
    distance_miles = raw_distance / METERS_PER_MILE if raw_distance > 0 else cumulative_miles[-1]
    raw_duration = float(raw.get('duration') or 0.0)
    duration_hours = raw_duration / 3600 if raw_duration > 0 else cumulative_hours[-1]

    return RouteCandidate(
        geometry=geometry,
        cumulative_miles=cumulative_miles,
        cumulative_hours=cumulative_hours,
        distance_miles=distance_miles,
        duration_hours=duration_hours,
        strategy=strategy,
        via=via,
    )




def _route_segments(
    raw: dict, geometry: Sequence[tuple[float, float]]
) -> tuple[list[float], list[float]]:
    """Return per-segment miles/hours, preferring OSRM's own annotations."""
    annotation_miles: list[float] = []
    annotation_hours: list[float] = []
    for leg in raw.get('legs') or []:
        annotation = leg.get('annotation') or {}
        annotation_miles.extend(float(value) for value in annotation.get('distance') or [])
        annotation_hours.extend(float(value) for value in annotation.get('duration') or [])

    expected = len(geometry) - 1
    if len(annotation_miles) == expected and len(annotation_hours) == expected:
        return (
            [value / METERS_PER_MILE for value in annotation_miles],
            [value / 3600 for value in annotation_hours],
        )

    # Fallback: haversine distances scaled to OSRM's authoritative totals.
    miles = [haversine_miles(geometry[index], geometry[index + 1]) for index in range(expected)]
    measured = sum(miles) or 1.0
    raw_distance = float(raw.get('distance') or 0.0)
    if raw_distance > 0:
        miles = [value * (raw_distance / METERS_PER_MILE) / measured for value in miles]
    total_miles = sum(miles) or 1.0
    total_hours = float(raw.get('duration') or 0.0) / 3600
    hours = [total_hours * value / total_miles for value in miles]
    return miles, hours


def _via_candidates(primary: RouteCandidate) -> Iterator[Coordinate]:
    """Yield shaped via points perpendicular to the primary corridor."""
    total = primary.distance_miles
    if total <= 0:
        return

    base_offset = min(max(total * 0.12, 5.0), 90.0)
    midpoint_mile = total / 2
    midpoint = interpolate_position(
        primary.geometry, primary.cumulative_miles, primary.cumulative_hours, midpoint_mile
    )
    behind = interpolate_position(
        primary.geometry,
        primary.cumulative_miles,
        primary.cumulative_hours,
        max(midpoint_mile - 30, 0.0),
    )
    ahead = interpolate_position(
        primary.geometry,
        primary.cumulative_miles,
        primary.cumulative_hours,
        min(midpoint_mile + 30, total),
    )
    route_bearing = bearing_degrees((behind.lat, behind.lon), (ahead.lat, ahead.lon))

    for factor, sign in ((1.0, 1), (1.0, -1), (1.6, 1), (1.6, -1), (0.6, 1), (0.6, -1)):
        lat, lon = destination_point(
            (midpoint.lat, midpoint.lon), route_bearing + sign * 90.0, base_offset * factor
        )
        yield Coordinate(lat=lat, lon=lon, label='via')


def _is_acceptable(
    shaped: RouteCandidate, existing: Sequence[RouteCandidate], primary: RouteCandidate
) -> bool:
    """Reject shaped candidates that duplicate an option or detour absurdly."""
    if (
        primary.distance_miles > 0
        and shaped.distance_miles / primary.distance_miles > MAX_DETOUR_RATIO
    ):
        return False
    for candidate in existing:
        reference = max(candidate.distance_miles, 1.0)
        if abs(shaped.distance_miles - candidate.distance_miles) / reference < DISTINCT_LENGTH_RATIO:
            return False
    return True
