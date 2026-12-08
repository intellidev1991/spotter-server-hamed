"""Corridor weather heatmap backing the 0-48 hour forecast slider.

Cells are sampled along the selected route and pushed sideways to form a
corridor. Each cell stores one risk score per forecast hour so the browser can
re-render the heatmap instantly while the slider moves, without any further
network calls.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone as dt_timezone
from typing import Sequence

from django.conf import settings
from django.core.cache import cache

from . import risk, routing, weather
from .payloads import HeatmapRequest

ATTRIBUTION = 'Weather: Open-Meteo (CC BY 4.0) · Corridor sampled along the selected route'


@dataclass(frozen=True)
class CorridorCell:
    mile: float
    lat: float
    lon: float
    offset_miles: float


def build(request: HeatmapRequest) -> dict:
    """Build (or reuse) the corridor heat matrix for a request."""
    cache_key = _cache_key(request)
    cached = cache.get(cache_key)
    if cached:
        return cached

    cells = _corridor_cells(request)
    hours = weather.hour_range(request.departure, request.hours)
    series = weather.window_at_locations(
        [(cell.lat, cell.lon) for cell in cells], hours[0], hours[-1]
    )

    payload_cells: list[dict] = []
    available = 0
    for cell, hourly in zip(cells, series):
        if hourly is None:
            payload_cells.append(_empty_cell(cell, len(hours)))
            continue
        available += 1
        scores: list[int] = []
        winds: list[int] = []
        rains: list[float] = []
        snows: list[float] = []
        for moment in hours:
            sample = hourly.sample(moment)
            if sample is None:
                scores.append(0)
                winds.append(0)
                rains.append(0.0)
                snows.append(0.0)
                continue
            verdict = risk.classify_checkpoint(
                wind_mph=sample.wind_mph,
                rain_in_hr=sample.rain_in_hr,
                snow_in_hr=sample.snow_in_hr,
                load_lbs=request.load_lbs,
            )
            scores.append(verdict.score)
            winds.append(int(round(sample.wind_mph)))
            rains.append(round(sample.rain_in_hr, 2))
            snows.append(round(sample.snow_in_hr, 2))

        payload_cells.append(
            {
                'mile': round(cell.mile, 1),
                'lat': round(cell.lat, 5),
                'lon': round(cell.lon, 5),
                'offset_miles': cell.offset_miles,
                'risk': scores,
                'wind_mph': winds,
                'rain_in_hr': rains,
                'snow_in_hr': snows,
                'weather_available': True,
            }
        )

    warnings = list(request.warnings)
    if cells and available == 0:
        warnings.append('Corridor weather is unavailable right now; try again shortly.')

    result = {
        'start': hours[0].isoformat().replace('+00:00', 'Z'),
        'hours': len(hours),
        'step_miles': request.step_miles,
        'lateral_offsets_miles': list(request.lateral_offsets_miles),
        'cells': payload_cells,
        'legend': [
            {'level': level, 'label': risk.RISK_LABELS[level], 'score': risk.RISK_SCORE[level]}
            for level in risk.RISK_LEVELS
        ],
        'warnings': warnings,
        'attribution': ATTRIBUTION,
        'generated_at': datetime.now(dt_timezone.utc).isoformat().replace('+00:00', 'Z'),
    }
    cache.set(cache_key, result, settings.HEATMAP_CACHE_SECONDS)
    return result


def _corridor_cells(request: HeatmapRequest) -> list[CorridorCell]:
    """Sample the route and offset each sample sideways to form a corridor."""
    offsets = request.lateral_offsets_miles or (0.0,)
    # Keep the total number of cells (and Open-Meteo locations) bounded.
    max_samples = max(2, settings.HEATMAP_MAX_CELLS // max(len(offsets), 1))
    positions = routing.sample_geometry(request.geometry, request.step_miles, max_samples)

    cells: list[CorridorCell] = []
    for index, position in enumerate(positions):
        previous = positions[max(index - 1, 0)]
        following = positions[min(index + 1, len(positions) - 1)]
        bearing = routing.bearing_degrees(
            (previous.lat, previous.lon), (following.lat, following.lon)
        )
        for offset in offsets:
            if abs(offset) < 0.01:
                cells.append(CorridorCell(position.mile, position.lat, position.lon, 0.0))
                continue
            lat, lon = routing.destination_point(
                (position.lat, position.lon), bearing + 90.0, offset
            )
            cells.append(CorridorCell(position.mile, lat, lon, offset))
    return cells


def _empty_cell(cell: CorridorCell, hours: int) -> dict:
    return {
        'mile': round(cell.mile, 1),
        'lat': round(cell.lat, 5),
        'lon': round(cell.lon, 5),
        'offset_miles': cell.offset_miles,
        'risk': [0] * hours,
        'wind_mph': [0] * hours,
        'rain_in_hr': [0.0] * hours,
        'snow_in_hr': [0.0] * hours,
        'weather_available': False,
    }


def _cache_key(request: HeatmapRequest) -> str:
    digest = hashlib.sha1(
        json.dumps(
            {
                'geometry': [[round(lat, 4), round(lon, 4)] for lat, lon in request.geometry],
                'departure': weather.iso_hour(request.departure),
                'load_lbs': request.load_lbs,
                'hours': request.hours,
                'step': request.step_miles,
                'offsets': list(request.lateral_offsets_miles),
            },
            sort_keys=True,
        ).encode('utf-8')
    ).hexdigest()
    return f'heatmap:{digest}'
