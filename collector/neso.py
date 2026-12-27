"""Functions for fetching forecasts and actuals from NESO's Carbon Intensity API,
used in `forecast.py` and `settle.py`"""

from datetime import datetime, timedelta
from typing import Any

import httpx

from planner import BASE_URL

USER_AGENT = "ev-charge-planner forecast collector (https://github.com/edosim/ev-charge-planner)"


def get_json(path: str, transport: httpx.BaseTransport | None = None) -> Any:
    """GET `path` from the Carbon Intensity API and return the JSON exactly as received."""
    with httpx.Client(transport=transport, headers={"User-Agent": USER_AGENT}, timeout=10) as client:
        resp = client.get(f"{BASE_URL}{path}")
        resp.raise_for_status()
    return resp.json()


def fetch_body(now: datetime, transport: httpx.BaseTransport | None = None) -> Any:
    """The 48-hour forecast as of `now`."""
    return get_json(f"/intensity/{now:%Y-%m-%dT%H:%MZ}/fw48h", transport)


def fetch_settled(now: datetime, lookback: timedelta, transport: httpx.BaseTransport | None = None) -> Any:
    """Actual values and final forecasts for `lookback` before `now`."""
    start = now - lookback
    return get_json(f"/intensity/{start:%Y-%m-%dT%H:%MZ}/{now:%Y-%m-%dT%H:%MZ}", transport)


def http_is_transient(exc: Exception) -> bool:
    """Network errors, 429 (too many requests) and 5xx (server errors) may pass on a retry."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status == 429 or status >= 500
    return isinstance(
        exc, httpx.TransportError
    )  # the server did not answer: no network, timeout, connection dropped...
