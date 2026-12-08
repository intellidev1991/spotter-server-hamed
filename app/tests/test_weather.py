"""Tests for the Open-Meteo client parsing, batching and caching."""
from datetime import datetime, timedelta, timezone
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase

from app.services import weather
from app.services.http import UpstreamError

PAYLOAD = {
    'latitude': 40.0,
    'longitude': -90.0,
    'hourly_units': {'time': 'iso8601', 'wind_speed_10m': 'mp/h'},
    'hourly': {
        'time': ['2026-06-01T12:00', '2026-06-01T13:00', '2026-06-01T14:00'],
        'wind_speed_10m': [10.0, 12.5, 20.0],
        'wind_gusts_10m': [18.0, 20.0, 30.0],
        'rain': [0.0, 0.1, 0.02],
        'showers': [0.0, 0.05, 0.0],
        'snowfall': [0.0, 0.0, 0.5],
        'precipitation': [0.0, 0.15, 0.52],
        'temperature_2m': [10.0, 11.0, None],
        'weather_code': [1, 61, 71],
    },
}


class SeriesParsingTests(SimpleTestCase):
    def test_parse_series_derives_rates(self):
        series = weather._parse_series(PAYLOAD)
        self.assertEqual(len(series.times), 3)
        self.assertEqual(series.rain[1], 0.15)  # rain + showers

        sample = series.sample(datetime(2026, 6, 1, 13, 45, tzinfo=timezone.utc))
        self.assertEqual(sample.hour, datetime(2026, 6, 1, 13, tzinfo=timezone.utc))
        self.assertEqual(sample.wind_mph, 12.5)
        self.assertAlmostEqual(sample.temp_f, 51.8)
        self.assertEqual(sample.weather_code, 61)

    def test_parse_series_handles_missing_values(self):
        series = weather._parse_series(PAYLOAD)
        sample = series.sample(datetime(2026, 6, 1, 14, tzinfo=timezone.utc))
        self.assertEqual(sample.temp_f, 32.0)
        self.assertEqual(sample.snow_in_hr, 0.5)

    def test_empty_payload(self):
        self.assertIsNone(weather._parse_series({'hourly': {}}))


class WeatherAtPointsTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.hour = datetime(2026, 6, 1, 12, tzinfo=timezone.utc)
        self.series = weather._parse_series(PAYLOAD)

    def test_points_are_batched_by_hour(self):
        calls = []

        def fake_fetch(locations, start, end):
            calls.append((len(locations), start))
            return [self.series for _ in locations]

        with mock.patch.object(weather, '_fetch_series', side_effect=fake_fetch):
            samples = weather.weather_at_points(
                [(40.0, -90.0, self.hour), (40.1, -90.1, self.hour)]
            )

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], 2)
        self.assertEqual(len(samples), 2)
        self.assertEqual(samples[0].wind_mph, 10.0)

    def test_results_are_cached_per_point(self):
        def fake_fetch(locations, start, end):
            return [self.series for _ in locations]

        with mock.patch.object(weather, '_fetch_series', side_effect=fake_fetch) as patched:
            weather.weather_at_points([(40.0, -90.0, self.hour)])
            weather.weather_at_points([(40.0, -90.0, self.hour)])

        self.assertEqual(patched.call_count, 1)

    def test_window_at_locations_returns_aligned_series(self):
        with mock.patch.object(
            weather,
            '_fetch_series',
            side_effect=lambda locations, start, end, variables=None: [
                self.series for _ in locations
            ],
        ):
            series = weather.window_at_locations(
                [(40.0, -90.0), (41.0, -91.0)], self.hour, self.hour + timedelta(hours=2)
            )

        self.assertEqual(len(series), 2)
        self.assertIsNotNone(series[0])
        self.assertEqual(series[1].times, self.series.times)


class UpstreamFailureTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def test_total_failure_raises(self):
        hour = datetime(2026, 6, 1, 12, tzinfo=timezone.utc)
        with mock.patch.object(
            weather, '_fetch_series', side_effect=UpstreamError('Open-Meteo forecast', 'down')
        ):
            with self.assertRaises(UpstreamError):
                weather.weather_at_points([(40.0, -90.0, hour)])


class HeatmapVariableTests(SimpleTestCase):
    def test_heatmap_variables_cover_only_risk_inputs(self):
        self.assertTrue(set(weather.HEATMAP_VARIABLES).issubset(weather.VARIABLES))
        self.assertEqual(
            set(weather.HEATMAP_VARIABLES),
            {"wind_speed_10m", "rain", "showers", "snowfall"},
        )

    def test_window_requests_use_the_narrow_variable_set(self):
        cache.clear()
        captured: dict = {}

        def fake_fetch(locations, start, end, variables=None):
            captured["variables"] = variables
            return [None for _ in locations]

        start = datetime(2026, 6, 1, 12, tzinfo=timezone.utc)
        with mock.patch.object(weather, "_fetch_series", side_effect=fake_fetch):
            weather.window_at_locations([(40.0, -90.0)], start, start + timedelta(hours=48))

        self.assertEqual(captured["variables"], weather.HEATMAP_VARIABLES)

    def test_window_cache_keys_differ_per_variable_set(self):
        start = datetime(2026, 6, 1, 12, tzinfo=timezone.utc)
        narrow = weather._window_key(40.0, -90.0, start, start, weather.HEATMAP_VARIABLES)
        full = weather._window_key(40.0, -90.0, start, start, weather.VARIABLES)
        self.assertNotEqual(narrow, full)

