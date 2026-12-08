"""Planner orchestration tests with mocked upstream services."""
from datetime import datetime, timezone
from unittest import mock

from django.test import SimpleTestCase

from app.services import planner, routing, weather
from app.services.payloads import PlanRequest


def _candidate(lat, distance=300.0, duration=5.0, strategy='osrm'):
    return routing.RouteCandidate(
        geometry=[(lat, -90.0), (lat, -86.0)],
        cumulative_miles=[0.0, distance],
        cumulative_hours=[0.0, duration],
        distance_miles=distance,
        duration_hours=duration,
        strategy=strategy,
    )


def _sample(hour, wind):
    return weather.WeatherSample(
        hour=hour,
        wind_mph=wind,
        gust_mph=wind + 5,
        rain_in_hr=0.0,
        snow_in_hr=0.0,
        precipitation_in_hr=0.0,
        temp_f=40.0,
        weather_code=1,
    )


class PlannerTests(SimpleTestCase):
    def setUp(self):
        self.departure = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        self.request = PlanRequest(
            origin=routing.Coordinate(40.0, -90.0, 'Origin'),
            destination=routing.Coordinate(34.0, -86.0, 'Destination'),
            departure=self.departure,
            load_lbs=36_000,
            sample_interval_miles=50,
        )

    def _run(self, wind_by_lat):
        candidates = [
            _candidate(40.0),
            _candidate(38.0, distance=320.0, duration=5.4, strategy='osrm-alternative'),
            _candidate(36.0, distance=340.0, duration=5.9, strategy='via-point'),
        ]

        def fake_weather(points):
            return [_sample(self.departure, wind_by_lat[round(lat)]) for lat, _lon, _eta in points]

        with mock.patch.object(routing, 'plan_candidates', return_value=candidates):
            with mock.patch.object(weather, 'weather_at_points', side_effect=fake_weather):
                return planner.plan(self.request)

    def test_builds_three_routes_with_checkpoints(self):
        result = self._run({40: 10.0, 38: 10.0, 36: 10.0})

        self.assertEqual(len(result['routes']), 3)
        for route in result['routes']:
            self.assertGreaterEqual(len(route['checkpoints']), 2)
            self.assertEqual(route['checkpoints'][0]['mile'], 0.0)
            self.assertEqual(route['summary']['worst_risk'], 'low')
            self.assertTrue(route['geometry'])

        ranking = result['recommendation']['ranked_route_ids']
        self.assertEqual(ranking[0], result['recommended_route_id'])
        self.assertEqual(len(ranking), 3)
        self.assertTrue(any(route['recommended'] for route in result['routes']))

    def test_heavy_wind_route_is_penalised(self):
        result = self._run({40: 50.0, 38: 8.0, 36: 40.0})
        routes = {route['id']: route for route in result['routes']}

        self.assertGreater(routes['route-1']['summary']['no_travel_miles'], 0)
        self.assertEqual(result['recommended_route_id'], 'route-2')
        self.assertTrue(routes['route-2']['recommended'])
        self.assertIn('Route 2', result['recommendation']['reasoning'])
        self.assertEqual(result['recommendation']['score']['severe_or_worse_miles'], 0.0)

    def test_warns_when_no_travel_conditions_exist(self):
        result = self._run({40: 60.0, 38: 60.0, 36: 60.0})
        self.assertTrue(any('no-travel' in warning for warning in result['warnings']))

    def test_checkpoints_carry_load_rule_hazards(self):
        result = self._run({40: 48.0, 38: 48.0, 36: 48.0})
        hazards = [hazard for route in result['routes'] for cp in route['checkpoints'] for hazard in cp['hazards']]
        self.assertTrue(any('no travel' in hazard for hazard in hazards))

    def test_tags_reflect_route_characteristics(self):
        result = self._run({40: 10.0, 38: 10.0, 36: 10.0})
        tags = {route['id']: route['tags'] for route in result['routes']}
        self.assertIn('Fastest', tags['route-1'])
        self.assertIn('Shortest', tags['route-1'])


    def test_checkpoints_carry_load_rule_metadata(self):
        result = self._run({40: 48.0, 38: 48.0, 36: 48.0})
        route = result['routes'][0]
        checkpoint = route['checkpoints'][0]

        self.assertEqual(checkpoint['load_rule'], 'wind_45_54_heavy_load')
        self.assertEqual(checkpoint['wind_risk'], 'no_travel')
        self.assertGreater(route['summary']['escalated_checkpoints'], 0)
        self.assertEqual(
            route['summary']['load_rule_hits'].get('wind_45_54_heavy_load'),
            route['summary']['checkpoint_count'],
        )
        self.assertTrue(any('Load rules escalated' in warning for warning in result['warnings']))

        described = result['load_rules']
        self.assertEqual(described['load_lbs'], 36000.0)
        self.assertEqual(len(described['rules']), 3)
        rules = {rule['id']: rule for rule in described['rules']}
        self.assertTrue(rules['wind_45_54_heavy_load']['load_condition_met'])
        self.assertFalse(rules['wind_35_44_very_heavy_load']['load_condition_met'])

    def test_calm_weather_has_no_escalations(self):
        result = self._run({40: 12.0, 38: 12.0, 36: 12.0})
        for route in result['routes']:
            self.assertEqual(route['summary']['escalated_checkpoints'], 0)
            self.assertEqual(route['summary']['load_rule_hits'], {})
            for checkpoint in route['checkpoints']:
                self.assertIsNone(checkpoint['load_rule'])
