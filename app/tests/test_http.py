"""Upstream HTTP error mapping (quota, provider errors, retries)."""
from unittest import mock

from django.test import SimpleTestCase

from app.services import http


class FakeResponse:
    def __init__(self, status_code: int, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response
        self.calls = 0

    def request(self, *_args, **_kwargs):
        self.calls += 1
        return self.response


class QuotaErrorTests(SimpleTestCase):
    def test_rate_limit_surfaces_reason_and_is_not_retried(self):
        session = FakeSession(
            FakeResponse(
                429,
                {
                    "error": True,
                    "reason": "Daily API request limit exceeded. Please try again tomorrow.",
                },
            )
        )
        with mock.patch.object(http, "session", return_value=session):
            with self.assertRaises(http.UpstreamError) as context:
                http.request_json("Open-Meteo forecast", "GET", "https://example.test")

        self.assertEqual(session.calls, 1)
        self.assertEqual(context.exception.status, 429)
        self.assertIn("Daily API request limit exceeded", str(context.exception))
        self.assertIn("rate limit reached", str(context.exception))

    def test_error_payload_returned_with_200_is_raised(self):
        session = FakeSession(FakeResponse(200, {"error": True, "reason": "Bad parameter"}))
        with mock.patch.object(http, "session", return_value=session):
            with self.assertRaises(http.UpstreamError) as context:
                http.request_json("Open-Meteo forecast", "GET", "https://example.test")
        self.assertIn("Bad parameter", str(context.exception))

    def test_server_errors_are_retried(self):
        session = FakeSession(FakeResponse(503, {"error": True}))
        with mock.patch.object(http, "session", return_value=session):
            with mock.patch.object(http.time, "sleep", return_value=None):
                with self.assertRaises(http.UpstreamError):
                    http.request_json("OSRM routing", "GET", "https://example.test", attempts=3)
        self.assertEqual(session.calls, 3)
