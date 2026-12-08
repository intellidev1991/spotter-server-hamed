"""Tests for geometry sampling, ETA interpolation and simplification."""
from django.test import SimpleTestCase

from app.services import routing


def _candidate(distance=100.0, duration=2.0, lat=40.0):
    return routing.RouteCandidate(
        geometry=[(lat, -90.0), (lat, -88.0)],
        cumulative_miles=[0.0, distance],
        cumulative_hours=[0.0, duration],
        distance_miles=distance,
        duration_hours=duration,
        strategy='osrm',
    )


class SamplingTests(SimpleTestCase):
    def test_interval_marks_and_final_point(self):
        positions = routing.sample_positions(_candidate(), 25)
        self.assertEqual([round(point.mile, 1) for point in positions], [0.0, 25.0, 50.0, 75.0, 100.0])
        self.assertAlmostEqual(positions[-1].hours_from_start, 2.0)

    def test_eta_interpolates_between_waypoints(self):
        positions = routing.sample_positions(_candidate(), 50)
        self.assertAlmostEqual(positions[1].hours_from_start, 1.0)

    def test_max_points_thins_without_losing_the_destination(self):
        positions = routing.sample_positions(_candidate(distance=1000.0), 10, max_points=20)
        self.assertLessEqual(len(positions), 20)
        self.assertAlmostEqual(positions[-1].mile, 1000.0)

    def test_zero_distance_route(self):
        candidate = routing.RouteCandidate(
            geometry=[(40.0, -90.0)],
            cumulative_miles=[0.0],
            cumulative_hours=[0.0],
            distance_miles=0.0,
            duration_hours=0.0,
            strategy='osrm',
        )
        self.assertEqual(len(routing.sample_positions(candidate, 25)), 1)


class GeometryTests(SimpleTestCase):
    def test_cumulative_miles(self):
        geometry = [(40.0, -90.0), (40.0, -89.0), (41.0, -89.0)]
        cumulative = routing.geometry_cumulative_miles(geometry)
        self.assertEqual(len(cumulative), 3)
        self.assertAlmostEqual(cumulative[0], 0.0)
        self.assertTrue(52.0 < cumulative[1] < 54.0)  # one degree of longitude at 40N
        self.assertTrue(120.0 < cumulative[2] < 124.0)

    def test_simplify_removes_collinear_points(self):
        geometry = [(40.0, -90.0 + index * 0.1) for index in range(10)]
        simplified = routing.simplify_geometry(geometry, tolerance=0.001)
        self.assertEqual(len(simplified), 2)
        self.assertEqual(simplified[0], geometry[0])
        self.assertEqual(simplified[-1], geometry[-1])

    def test_simplify_keeps_detours(self):
        geometry = [(40.0, -90.0), (41.0, -89.0), (40.0, -88.0)]
        self.assertEqual(len(routing.simplify_geometry(geometry, tolerance=0.001)), 3)

    def test_destination_point_is_distance_aware(self):
        lat, lon = routing.destination_point((40.0, -90.0), 90.0, 60.0)
        self.assertAlmostEqual(lat, 40.0, delta=0.05)
        self.assertGreater(lon, -90.0)
        self.assertAlmostEqual(
            routing.haversine_miles((40.0, -90.0), (lat, lon)), 60.0, places=2
        )


class SegmentTests(SimpleTestCase):
    def test_osrm_annotations_are_used(self):
        raw = {
            'distance': 3218.688,
            'duration': 7200,
            'legs': [
                {'annotation': {'distance': [1609.344, 1609.344], 'duration': [3600, 3600]}}
            ],
        }
        miles, hours = routing._route_segments(raw, [(0.0, 0.0), (0.0, 1.0), (0.0, 2.0)])
        self.assertEqual(miles, [1.0, 1.0])
        self.assertEqual(hours, [1.0, 1.0])

    def test_fallback_scales_haversine_to_route_total(self):
        raw = {'distance': 16093.44, 'duration': 3600}
        miles, hours = routing._route_segments(raw, [(40.0, -90.0), (40.0, -89.0)])
        self.assertEqual(len(miles), 1)
        self.assertAlmostEqual(miles[0], 10.0)
        self.assertAlmostEqual(hours[0], 1.0)
