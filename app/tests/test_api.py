"""HTTP level tests for the JSON API and CORS middleware."""
import json
from datetime import datetime, timedelta, timezone
from unittest import mock

from django.test import SimpleTestCase

from app.services.http import UpstreamError


def _plan_payload(**overrides):
    departure = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    payload = {
        'origin': {'lat': 41.8781, 'lon': -87.6298, 'label': 'Chicago, IL'},
        'destination': {'lat': 29.7604, 'lon': -95.3698, 'label': 'Houston, TX'},
        'departure': departure,
        'load_lbs': 36000,
        'sample_interval_miles': 25,
    }
    payload.update(overrides)
    return payload


class HealthTests(SimpleTestCase):
    def test_health(self):
        response = self.client.get('/api/health')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'ok')

    def test_index_lists_endpoints(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('endpoints', response.json())


class GeocodeViewTests(SimpleTestCase):
    def test_query_is_required(self):
        self.assertEqual(self.client.get('/api/geocode').status_code, 400)
        self.assertEqual(self.client.get('/api/geocode?q=C').status_code, 400)

    def test_results_are_proxied(self):
        result = {
            'name': 'Chicago',
            'label': 'Chicago, Illinois, United States',
            'lat': 41.85,
            'lon': -87.65,
            'country_code': 'US',
            'admin1': 'Illinois',
            'timezone': 'America/Chicago',
        }
        with mock.patch('app.views.geocoding.geocode', return_value=[result]):
            response = self.client.get('/api/geocode?q=Chicago')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['results'][0]['name'], 'Chicago')

    def test_upstream_failure_maps_to_502(self):
        with mock.patch(
            'app.views.geocoding.geocode',
            side_effect=UpstreamError('Open-Meteo geocoding', 'boom'),
        ):
            response = self.client.get('/api/geocode?q=Chicago')
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()['error']['code'], 'upstream_unavailable')


class PlanRoutesViewTests(SimpleTestCase):
    def test_post_is_required(self):
        self.assertEqual(self.client.get('/api/routes').status_code, 405)

    def test_missing_origin_is_reported(self):
        response = self.client.post(
            '/api/routes', data=json.dumps({}), content_type='application/json'
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error']['field'], 'origin')

    def test_invalid_interval_is_reported(self):
        response = self.client.post(
            '/api/routes',
            data=json.dumps(_plan_payload(sample_interval_miles=42)),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error']['field'], 'sample_interval_miles')

    def test_invalid_json_is_rejected(self):
        response = self.client.post(
            '/api/routes', data='{not json', content_type='application/json'
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error']['code'], 'invalid_request')

    def test_service_result_is_returned(self):
        with mock.patch(
            'app.views.planner.plan',
            return_value={'routes': [], 'recommended_route_id': None, 'warnings': []},
        ) as planner_mock:
            response = self.client.post(
                '/api/routes',
                data=json.dumps(_plan_payload()),
                content_type='application/json',
            )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()['recommended_route_id'])
        self.assertTrue(planner_mock.called)

    def test_upstream_failure_maps_to_502(self):
        with mock.patch(
            'app.views.planner.plan',
            side_effect=UpstreamError('OSRM routing', 'no route'),
        ):
            response = self.client.post(
                '/api/routes',
                data=json.dumps(_plan_payload()),
                content_type='application/json',
            )
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()['error']['provider'], 'OSRM routing')


class HeatmapViewTests(SimpleTestCase):
    def test_geometry_is_required(self):
        response = self.client.post(
            '/api/heatmap',
            data=json.dumps({'departure': _plan_payload()['departure'], 'load_lbs': 1000}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error']['field'], 'geometry')

    def test_result_is_returned(self):
        with mock.patch('app.views.heatmap.build', return_value={'hours': 49, 'cells': []}):
            response = self.client.post(
                '/api/heatmap',
                data=json.dumps(
                    {
                        'geometry': [[40.0, -90.0], [40.0, -89.0]],
                        'departure': _plan_payload()['departure'],
                        'load_lbs': 1000,
                    }
                ),
                content_type='application/json',
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['hours'], 49)


class CorsTests(SimpleTestCase):
    def test_preflight_is_answered(self):
        response = self.client.options(
            '/api/routes',
            HTTP_ORIGIN='http://localhost:3001',
            HTTP_ACCESS_CONTROL_REQUEST_METHOD='POST',
        )
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response['Access-Control-Allow-Origin'], 'http://localhost:3001')
        self.assertIn('POST', response['Access-Control-Allow-Methods'])

    def test_vercel_origins_are_allowed(self):
        origin = 'https://spotter-frontend-hamed-git-main.vercel.app'
        response = self.client.get('/api/health', HTTP_ORIGIN=origin)
        self.assertEqual(response['Access-Control-Allow-Origin'], origin)

    def test_unknown_origin_is_not_allowed(self):
        response = self.client.get('/api/health', HTTP_ORIGIN='https://evil.example.com')
        self.assertNotIn('Access-Control-Allow-Origin', response)
