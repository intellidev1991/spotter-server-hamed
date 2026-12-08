"""Validation for the JSON API payloads.

The frontend sends one plan request and one heatmap request, so validation is
centralised here and raises :class:`ValidationError` with the offending field
name; the views translate it into a 400 response.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Any, Sequence

from django.conf import settings

from .routing import Coordinate


class ValidationError(ValueError):
    """Raised when a request payload is unusable."""

    def __init__(self, message: str, field_name: str | None = None) -> None:
        self.field_name = field_name
        super().__init__(message)


@dataclass(frozen=True)
class PlanRequest:
    """A normalised ``POST /api/routes`` request."""

    origin: Coordinate
    destination: Coordinate
    departure: datetime
    load_lbs: float
    sample_interval_miles: int
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class HeatmapRequest:
    """A normalised ``POST /api/heatmap`` request."""

    geometry: list[tuple[float, float]]
    departure: datetime
    load_lbs: float
    hours: int
    step_miles: float
    lateral_offsets_miles: tuple[float, ...]
    warnings: tuple[str, ...] = field(default_factory=tuple)


def parse_plan_request(payload: Any) -> PlanRequest:
    """Validate a route planning payload."""
    if not isinstance(payload, dict):
        raise ValidationError('Request body must be a JSON object')

    warnings: list[str] = []
    origin = _coordinate(payload.get('origin'), 'origin')
    destination = _coordinate(payload.get('destination'), 'destination')
    if abs(origin.lat - destination.lat) < 1e-6 and abs(origin.lon - destination.lon) < 1e-6:
        raise ValidationError('origin and destination must be different', 'destination')

    departure = _departure(payload.get('departure'), warnings)
    load_lbs = _load(payload.get('load_lbs'), warnings)
    interval = _sample_interval(payload.get('sample_interval_miles'))

    return PlanRequest(
        origin=origin,
        destination=destination,
        departure=departure,
        load_lbs=load_lbs,
        sample_interval_miles=interval,
        warnings=tuple(warnings),
    )


def parse_heatmap_request(payload: Any) -> HeatmapRequest:
    """Validate a corridor heatmap payload (the frontend echoes a route)."""
    if not isinstance(payload, dict):
        raise ValidationError('Request body must be a JSON object')

    warnings: list[str] = []
    geometry = _geometry(payload.get('geometry'))
    departure = _departure(payload.get('departure'), warnings)
    load_lbs = _load(payload.get('load_lbs'), warnings)
    hours = _heatmap_hours(payload.get('hours'))
    step_miles = _corridor_step(payload.get('corridor_step_miles'))
    offsets = _lateral_offsets(payload.get('lateral_offsets_miles'))

    return HeatmapRequest(
        geometry=geometry,
        departure=departure,
        load_lbs=load_lbs,
        hours=hours,
        step_miles=step_miles,
        lateral_offsets_miles=offsets,
        warnings=tuple(warnings),
    )


def _coordinate(value: Any, field_name: str) -> Coordinate:
    if not isinstance(value, dict):
        raise ValidationError(f'{field_name} must be an object with lat/lon', field_name)
    try:
        lat = float(value['lat'])
        lon = float(value['lon'])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValidationError(f'{field_name} must include numeric lat/lon', field_name) from exc
    if not -90.0 <= lat <= 90.0:
        raise ValidationError(f'{field_name}.lat must be between -90 and 90', f'{field_name}.lat')
    if not -180.0 <= lon <= 180.0:
        raise ValidationError(f'{field_name}.lon must be between -180 and 180', f'{field_name}.lon')
    label = value.get('label')
    return Coordinate(lat=lat, lon=lon, label=str(label)[:120] if label else '')


def _departure(value: Any, warnings: list[str]) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError('departure must be an ISO 8601 timestamp', 'departure')
    text = value.strip().replace('Z', '+00:00')
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError('departure must be an ISO 8601 timestamp', 'departure') from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt_timezone.utc)
    moment = moment.astimezone(dt_timezone.utc)

    now = datetime.now(dt_timezone.utc)
    current_hour = now.replace(minute=0, second=0, microsecond=0)
    if moment < now - timedelta(hours=1):
        warnings.append('Departure was in the past; planning from the current hour instead.')
        moment = current_hour

    horizon = (now + timedelta(days=settings.FORECAST_HORIZON_DAYS - 1)).replace(
        minute=0, second=0, microsecond=0
    )
    if moment > horizon:
        warnings.append(
            'Departure is beyond the 16 day forecast horizon; clamped to '
            f'{horizon:%Y-%m-%d %H:%M} UTC.'
        )
        moment = horizon
    return moment


def _load(value: Any, warnings: list[str]) -> float:
    if value is None:
        raise ValidationError('load_lbs is required', 'load_lbs')
    try:
        load = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError('load_lbs must be a number', 'load_lbs') from exc
    if load < 0:
        raise ValidationError('load_lbs cannot be negative', 'load_lbs')
    if load > settings.MAX_LOAD_LBS:
        raise ValidationError(
            f'load_lbs must be at most {settings.MAX_LOAD_LBS:,} lb', 'load_lbs'
        )
    if load == 0:
        warnings.append('Load weight is 0 lb, so only the weather table applies.')
    return load


def _sample_interval(value: Any) -> int:
    if value is None:
        return settings.DEFAULT_SAMPLE_INTERVAL_MILES
    try:
        interval = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            'sample_interval_miles must be one of 10, 25 or 50', 'sample_interval_miles'
        ) from exc
    if interval not in settings.SAMPLE_INTERVAL_OPTIONS:
        raise ValidationError(
            'sample_interval_miles must be one of 10, 25 or 50', 'sample_interval_miles'
        )
    return interval


def _geometry(value: Any) -> list[tuple[float, float]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ValidationError('geometry must be an array of [lat, lon] points', 'geometry')
    if not 2 <= len(value) <= 6000:
        raise ValidationError('geometry must contain between 2 and 6000 points', 'geometry')

    geometry: list[tuple[float, float]] = []
    for point in value:
        if not isinstance(point, Sequence) or isinstance(point, (str, bytes)) or len(point) != 2:
            raise ValidationError('geometry points must be [lat, lon] pairs', 'geometry')
        try:
            lat, lon = float(point[0]), float(point[1])
        except (TypeError, ValueError) as exc:
            raise ValidationError('geometry points must be numeric', 'geometry') from exc
        if not -90.0 <= lat <= 90.0 or not -180.0 <= lon <= 180.0:
            raise ValidationError('geometry point out of range', 'geometry')
        geometry.append((lat, lon))
    return geometry


def _heatmap_hours(value: Any) -> int:
    if value is None:
        return settings.HEATMAP_MAX_HOURS
    try:
        hours = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError('hours must be an integer', 'hours') from exc
    return max(1, min(hours, settings.HEATMAP_MAX_HOURS))


def _corridor_step(value: Any) -> float:
    if value is None:
        return 50.0
    try:
        step = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            'corridor_step_miles must be a number', 'corridor_step_miles'
        ) from exc
    return max(10.0, min(step, 100.0))


def _lateral_offsets(value: Any) -> tuple[float, ...]:
    if value is None:
        return (-12.0, 0.0, 12.0)
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ValidationError('lateral_offsets_miles must be an array', 'lateral_offsets_miles')
    offsets: list[float] = []
    for item in list(value)[:5]:
        try:
            offsets.append(max(-60.0, min(float(item), 60.0)))
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                'lateral_offsets_miles must contain numbers', 'lateral_offsets_miles'
            ) from exc
    return tuple(sorted(set(offsets))) or (0.0,)

    return moment
