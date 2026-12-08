"""Tests for the corridor heatmap matrix."""
from datetime import datetime, timedelta, timezone
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase

from app.services import heatmap, weather
from app.services.payloads import HeatmapRequest


def _series(start, hours, wind=10.0):
    times = tuple(start + timedelta(hours=index) for index in range(hours))
    zeros = tuple(0.0 for _ in times)
    return weather.HourlySeries(
        times=times,
        wind=tuple(wind for _ in times),
        gusts=tuple(wind + 5 for _ in times),
        rain=zeros,
        snow=zeros,
        precipitation=zeros,
        temperature=tuple(10.0 for _ in times),
        weather_code=tuple(0 for _ in times),
    )


class HeatmapTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.departure = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        self.request = HeatmapRequest(
            geometry=[(40.0, -90.0), (40.0, -89.0), (40.0, -88.0)],
            departure=self.departure,
            load_lbs=36_000,
            hours=6,
            step_miles=25.0,
            lateral_offsets_miles=(-12.0, 0.0, 12.0),
        )

    def _patch(self, wind):
        def fake(locations, start, end):
            return [_series(start, 7, wind) for _ in locations]

        return mock.patch.object(weather, 'window_at_locations', side_effect=fake)

    def test_cells_cover_offsets_and_hours(self):
        with self._patch(10.0):
            result = heatmap.build(self.request)

        self.assertEqual(result['hours'], 7)
        self.assertTrue(result['cells'])
        self.assertEqual(len(result['cells']) % 3, 0)
        for cell in result['cells']:
            self.assertEqual(len(cell['risk']), 7)
            self.assertEqual(set(cell['risk']), {1})
        self.assertEqual(len(result['legend']), 6)
        self.assertEqual(result['start'], self.departure.isoformat().replace('+00:00', 'Z'))

    def test_heavy_wind_cells_are_no_travel(self):
        with self._patch(50.0):
            result = heatmap.build(self.request)
        self.assertEqual(result['cells'][0]['risk'][0], 5)

    def test_result_is_cached(self):
        calls = []

        def fake(locations, start, end):
            calls.append(len(locations))
            return [_series(start, 7, 10.0) for _ in locations]

        with mock.patch.object(weather, 'window_at_locations', side_effect=fake):
            heatmap.build(self.request)
            heatmap.build(self.request)

        self.assertEqual(len(calls), 1)

    def test_missing_upstream_data_is_reported(self):
        with mock.patch.object(weather, 'window_at_locations', return_value=[None, None, None]):
            result = heatmap.build(self.request)
        self.assertTrue(result['warnings'])
        self.assertFalse(result['cells'][0]['weather_available'])
