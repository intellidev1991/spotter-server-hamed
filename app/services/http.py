"""Shared HTTP layer for the upstream (OSRM / Open-Meteo) clients."""
from __future__ import annotations

import logging
import time
from typing import Any

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

USER_AGENT = 'spotter-weather-routing/1.0 (+https://spotter-server-hamed.vercel.app)'
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}

_SESSION: requests.Session | None = None


class UpstreamError(RuntimeError):
    """Raised when a third-party API fails and the request cannot be served."""

    def __init__(self, service: str, message: str, status: int | None = None) -> None:
        self.service = service
        self.status = status
        super().__init__(message)


def session() -> requests.Session:
    """Return a shared ``requests`` session (connection pooling per instance)."""
    global _SESSION
    if _SESSION is None:
        prepared = requests.Session()
        prepared.headers.update({'User-Agent': USER_AGENT, 'Accept': 'application/json'})
        _SESSION = prepared
    return _SESSION


def request_json(
    service: str,
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: float | None = None,
    attempts: int | None = None,
) -> Any:
    """Perform a JSON HTTP request with bounded retries.

    ``service`` is only used for error messages so the API can tell the user
    which provider failed without leaking internals.
    """
    max_attempts = max(1, attempts if attempts is not None else settings.HTTP_RETRY_ATTEMPTS)
    last_error: Exception | None = None

    for attempt in range(max_attempts):
        try:
            response = session().request(
                method,
                url,
                params=params,
                json=json_body,
                timeout=timeout or settings.HTTP_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            last_error = exc
        else:
            if response.status_code == 429:
                # Quota errors are not worth retrying: surface the provider's
                # reason so the UI can explain what happened.
                reason = _error_reason(response)
                raise UpstreamError(
                    service,
                    f'{service} rate limit reached'
                    + (f': {reason}' if reason else '. Try again later.'),
                    429,
                )
            if response.status_code in _RETRYABLE_STATUS:
                last_error = UpstreamError(
                    service, f'{service} is unavailable right now', response.status_code
                )
            elif response.status_code >= 400:
                reason = _error_reason(response)
                raise UpstreamError(
                    service,
                    f'{service} rejected the request (HTTP {response.status_code})'
                    + (f': {reason}' if reason else ''),
                    response.status_code,
                )
            else:
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise UpstreamError(service, f'{service} returned invalid JSON') from exc
                if isinstance(payload, dict) and payload.get('error'):
                    reason = payload.get('reason') or 'unknown error'
                    raise UpstreamError(service, f'{service}: {reason}', response.status_code)
                return payload

        if attempt < max_attempts - 1:
            time.sleep(0.35 * (attempt + 1))

    logger.warning('Upstream failure for %s: %s', service, last_error)
    raise UpstreamError(service, f'Could not reach {service}') from last_error


def get_json(service: str, url: str, *, params: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
    return request_json(service, 'GET', url, params=params, timeout=timeout)


def _error_reason(response: requests.Response) -> str:
    """Best-effort extraction of a provider error message."""
    try:
        payload = response.json()
    except ValueError:
        return ''
    if isinstance(payload, dict):
        reason = payload.get('reason') or payload.get('message') or payload.get('error')
        if isinstance(reason, str):
            return reason[:200]
    return ''
