"""Open-Meteo geocoding client.

The frontend calls ``GET /api/geocode?q=...`` while the user types, so this
module stays deliberately tiny: one upstream call, a normalised result shape
and no caching (the browser caches per keystroke query via React Query).
"""
from __future__ import annotations

from django.conf import settings

from .http import get_json


def geocode(query: str, limit: int = 5) -> list[dict]:
    """Return matching places for ``query`` ordered by relevance."""
    payload = get_json(
        'Open-Meteo geocoding',
        settings.OPEN_METEO_GEOCODING_URL,
        params={
            'name': query,
            'count': max(1, min(limit, 10)),
            'language': 'en',
            'format': 'json',
        },
    )

    results: list[dict] = []
    for item in payload.get('results') or []:
        name = item.get('name') or ''
        admin1 = item.get('admin1') or ''
        country = item.get('country') or ''
        label = ', '.join(part for part in (name, admin1, country) if part)
        results.append(
            {
                'name': name,
                'label': label or name,
                'lat': float(item['latitude']),
                'lon': float(item['longitude']),
                'country_code': item.get('country_code') or '',
                'admin1': admin1,
                'timezone': item.get('timezone') or 'UTC',
            }
        )
    return results
