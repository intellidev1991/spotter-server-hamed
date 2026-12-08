"""Open-Meteo forecast client.

Weather is pulled in hourly batches. Checkpoints are de-duplicated down to
``(rounded coordinate, ETA hour)`` pairs before hitting the network, so a
1,000 mile trip sampled every 10 miles across three routes still costs a
handful of upstream calls rather than hundreds. Responses are cached because
the hourly forecast does not change on a 15 minute horizon.

Units are requested explicitly: ``wind_speed_unit=mph`` and
``precipitation_unit=inch``. Open-Meteo hourly buckets are accumulations per
hour, so the returned rain/snow values are exactly the ``in/hr`` rates the risk
table expects.
"""
from __future__ import annotations

import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Iterable, Sequence

from django.conf import settings
from django.core.cache import cache

from .http import UpstreamError, get_json

logger = logging.getLogger(__name__)

VARIABLES = (
    'wind_speed_10m',
    'wind_gusts_10m',
    'rain',
    'showers',
    'snowfall',
    'precipitation',
    'temperature_2m',
    'weather_code',
)

# The corridor heatmap only needs the four values that feed the risk table.
# Asking Open-Meteo for fewer variables (over 60+ locations) roughly halves the
# weighted API cost of a heatmap request.
HEATMAP_VARIABLES = ('wind_speed_10m', 'rain', 'showers', 'snowfall')
MAX_LOCATIONS_PER_REQUEST = 40
MAX_PARALLEL_REQUESTS = 6
HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class WeatherSample:
    """Hourly weather plus the derived rates used by the risk engine."""

    hour: datetime
    wind_mph: float
    gust_mph: float
    rain_in_hr: float
    snow_in_hr: float
    precipitation_in_hr: float
    temp_f: float
    weather_code: int

    def as_dict(self) -> dict:
        return {
            'hour': self.hour.isoformat(),
            'wind_mph': self.wind_mph,
            'gust_mph': self.gust_mph,
            'rain_in_hr': self.rain_in_hr,
            'snow_in_hr': self.snow_in_hr,
            'precipitation_in_hr': self.precipitation_in_hr,
            'temp_f': self.temp_f,
            'weather_code': self.weather_code,
        }

    @classmethod
    def from_dict(cls, payload: dict) -> 'WeatherSample':
        return cls(
            hour=datetime.fromisoformat(payload['hour']),
            wind_mph=payload['wind_mph'],
            gust_mph=payload['gust_mph'],
            rain_in_hr=payload['rain_in_hr'],
            snow_in_hr=payload['snow_in_hr'],
            precipitation_in_hr=payload['precipitation_in_hr'],
            temp_f=payload['temp_f'],
            weather_code=payload['weather_code'],
        )


@dataclass(frozen=True)
class HourlySeries:
    """A contiguous hourly forecast for one coordinate."""

    times: tuple[datetime, ...]
    wind: tuple[float, ...]
    gusts: tuple[float, ...]
    rain: tuple[float, ...]
    snow: tuple[float, ...]
    precipitation: tuple[float, ...]
    temperature: tuple[float, ...]
    weather_code: tuple[int, ...]

    def sample(self, hour: datetime) -> WeatherSample | None:
        """Return the forecast for the hour bucket nearest ``hour``."""
        if not self.times:
            return None
        target = floor_hour(hour)
        index = int((target - self.times[0]) / HOUR)
        if not 0 <= index < len(self.times):
            index = min(
                range(len(self.times)), key=lambda position: abs(self.times[position] - target)
            )
        return WeatherSample(
            hour=self.times[index],
            wind_mph=self.wind[index],
            gust_mph=self.gusts[index],
            rain_in_hr=self.rain[index],
            snow_in_hr=self.snow[index],
            precipitation_in_hr=self.precipitation[index],
            temp_f=self.temperature[index] * 9 / 5 + 32,
            weather_code=int(self.weather_code[index]),
        )

    def as_dict(self) -> dict:
        return {
            'times': [moment.isoformat() for moment in self.times],
            'wind': list(self.wind),
            'gusts': list(self.gusts),
            'rain': list(self.rain),
            'snow': list(self.snow),
            'precipitation': list(self.precipitation),
            'temperature': list(self.temperature),
            'weather_code': list(self.weather_code),
        }

    @classmethod
    def from_dict(cls, payload: dict) -> 'HourlySeries':
        return cls(
            times=tuple(datetime.fromisoformat(item) for item in payload['times']),
            wind=tuple(payload['wind']),
            gusts=tuple(payload['gusts']),
            rain=tuple(payload['rain']),
            snow=tuple(payload['snow']),
            precipitation=tuple(payload['precipitation']),
            temperature=tuple(payload['temperature']),
            weather_code=tuple(payload['weather_code']),
        )


def floor_hour(moment: datetime) -> datetime:
    """Drop minutes/seconds from an aware datetime (UTC)."""
    utc = moment.astimezone(dt_timezone.utc)
    return utc.replace(minute=0, second=0, microsecond=0)


def iso_hour(moment: datetime) -> str:
    """Open-Meteo ``start_hour``/``end_hour`` format (UTC, no offset)."""
    return floor_hour(moment).strftime('%Y-%m-%dT%H:00')



def hour_range(start: datetime, hours: int) -> list[datetime]:
    """Return ``hours + 1`` consecutive hour buckets starting at ``start``."""
    first = floor_hour(start)
    return [first + index * HOUR for index in range(hours + 1)]


def weather_at_points(
    points: Sequence[tuple[float, float, datetime]],
) -> list[WeatherSample | None]:
    """Return the hourly forecast for each ``(lat, lon, moment)`` tuple.

    Points are grouped by hour so each upstream call fetches the narrowest
    possible time window.
    """
    if not points:
        return []

    results: list[WeatherSample | None] = [None] * len(points)
    keys = [_point_key(lat, lon, moment) for lat, lon, moment in points]
    cached = cache.get_many(keys)

    pending: dict[datetime, list[tuple[int, float, float]]] = {}
    for index, (lat, lon, moment) in enumerate(points):
        payload = cached.get(keys[index])
        if payload:
            results[index] = WeatherSample.from_dict(payload)
        else:
            pending.setdefault(floor_hour(moment), []).append((index, lat, lon))

    if not pending:
        return results

    tasks: list[tuple[datetime, list[tuple[int, float, float]]]] = []
    for hour, entries in pending.items():
        for start in range(0, len(entries), MAX_LOCATIONS_PER_REQUEST):
            tasks.append((hour, entries[start : start + MAX_LOCATIONS_PER_REQUEST]))

    failures = 0
    to_cache: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL_REQUESTS, max(1, len(tasks)))) as pool:
        futures = [
            pool.submit(_fetch_series, [(lat, lon) for _, lat, lon in chunk], hour, hour)
            for hour, chunk in tasks
        ]
        for (hour, chunk), future in zip(tasks, futures):
            try:
                series_list = future.result()
            except UpstreamError:
                failures += 1
                continue
            for (index, _lat, _lon), series in zip(chunk, series_list):
                sample = series.sample(hour) if series else None
                if sample is None:
                    continue
                results[index] = sample
                to_cache[keys[index]] = sample.as_dict()

    if to_cache:
        cache.set_many(to_cache, settings.WEATHER_CACHE_SECONDS)
    if failures and not any(result is not None for result in results):
        raise UpstreamError('Open-Meteo forecast', 'Weather data is temporarily unavailable')
    return results



def window_at_locations(
    locations: Sequence[tuple[float, float]],
    start: datetime,
    end: datetime,
    variables: Sequence[str] = HEATMAP_VARIABLES,
) -> list[HourlySeries | None]:
    """Return hourly series for many coordinates over one shared time window."""
    if not locations:
        return []

    start_hour = floor_hour(start)
    end_hour = floor_hour(end)
    keys = [
        _window_key(lat, lon, start_hour, end_hour, variables) for lat, lon in locations
    ]
    cached = cache.get_many(keys)

    results: list[HourlySeries | None] = [None] * len(locations)
    missing: list[int] = []
    for index, key in enumerate(keys):
        payload = cached.get(key)
        if payload:
            results[index] = HourlySeries.from_dict(payload)
        else:
            missing.append(index)

    if missing:
        chunks = [
            missing[index : index + MAX_LOCATIONS_PER_REQUEST]
            for index in range(0, len(missing), MAX_LOCATIONS_PER_REQUEST)
        ]
        with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL_REQUESTS, len(chunks))) as pool:
            futures = [
                pool.submit(
                    _fetch_series,
                    [locations[index] for index in chunk],
                    start_hour,
                    end_hour,
                    variables,
                )
                for chunk in chunks
            ]
            for chunk, future in zip(chunks, futures):
                try:
                    series_list = future.result()
                except UpstreamError:
                    logger.warning('Open-Meteo window request failed for %d locations', len(chunk))
                    continue
                to_cache: dict[str, dict] = {}
                for index, series in zip(chunk, series_list):
                    if series is None:
                        continue
                    results[index] = series
                    to_cache[keys[index]] = series.as_dict()
                if to_cache:
                    cache.set_many(to_cache, settings.WEATHER_CACHE_SECONDS)

    return results


def _fetch_series(
    locations: Sequence[tuple[float, float]],
    start: datetime,
    end: datetime,
    variables: Sequence[str] = VARIABLES,
) -> list[HourlySeries | None]:
    """Call Open-Meteo once for up to ``MAX_LOCATIONS_PER_REQUEST`` points."""
    payload = get_json(
        'Open-Meteo forecast',
        settings.OPEN_METEO_FORECAST_URL,
        params={
            'latitude': ','.join(f'{lat:.4f}' for lat, _ in locations),
            'longitude': ','.join(f'{lon:.4f}' for _, lon in locations),
            'hourly': ','.join(variables),
            'wind_speed_unit': 'mph',
            'precipitation_unit': 'inch',
            'timezone': 'UTC',
            'start_hour': iso_hour(start),
            'end_hour': iso_hour(end),
        },
        timeout=settings.WEATHER_TIMEOUT_SECONDS,
    )

    entries = payload if isinstance(payload, list) else [payload]
    series = [_parse_series(entry) for entry in entries]
    while len(series) < len(locations):
        series.append(None)
    return series


def _parse_series(entry: dict) -> HourlySeries | None:
    hourly = (entry or {}).get('hourly') or {}
    raw_times = hourly.get('time') or []
    if not raw_times:
        return None
    times = tuple(
        datetime.fromisoformat(value).replace(tzinfo=dt_timezone.utc) for value in raw_times
    )

    def values(name: str) -> list[float]:
        raw = hourly.get(name) or []
        return [_number(raw[index] if index < len(raw) else None) for index in range(len(times))]

    rain = values('rain')
    showers = values('showers')
    return HourlySeries(
        times=times,
        wind=tuple(values('wind_speed_10m')),
        gusts=tuple(values('wind_gusts_10m')),
        rain=tuple(round(r + s, 4) for r, s in zip(rain, showers)),
        snow=tuple(values('snowfall')),
        precipitation=tuple(values('precipitation')),
        temperature=tuple(values('temperature_2m')),
        weather_code=tuple(int(value) for value in values('weather_code')),
    )


def _number(value: object) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if number != number else number


def _point_key(lat: float, lon: float, moment: datetime) -> str:
    return f'wx:point:{lat:.3f}:{lon:.3f}:{iso_hour(moment)}'


def _window_key(
    lat: float,
    lon: float,
    start: datetime,
    end: datetime,
    variables: Sequence[str] = VARIABLES,
) -> str:
    variable_digest = hashlib.sha1(','.join(variables).encode('utf-8')).hexdigest()[:8]
    return (
        f'wx:window:{lat:.3f}:{lon:.3f}:{iso_hour(start)}:{iso_hour(end)}:{variable_digest}'
    )

    return results
