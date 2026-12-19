"""Plain helpers shared by the collector tests: a fake Carbon Intensity API,
slots in the API's JSON format, and a sample forecast response.

Fixtures live in conftest.py.
"""

from datetime import datetime, timedelta, timezone

import httpx

HALF_HOUR = timedelta(minutes=30)

def fake_api(*responses):
    """A fake API that returns `responses` in turn and records each request."""
    requests = []

    # answer with the responses in order, then keep repeating the last one
    def handler(request):
        requests.append(request)
        return responses[min(len(requests), len(responses)) - 1]

    return httpx.MockTransport(handler), requests

def slot(start, forecast, actual=None):
    """One slot in the API's JSON format."""
    end = start + timedelta(minutes=30)
    return {"from": f"{start:%Y-%m-%dT%H:%MZ}", "to": f"{end:%Y-%m-%dT%H:%MZ}",
            "intensity": {"forecast": forecast, "actual": actual, "index": "moderate"}}

NOW = datetime(2026, 12, 14, 22, 7, 15, tzinfo=timezone.utc)
SLOT_0 = datetime(2026, 12, 14, 22, 0, tzinfo=timezone.utc)
SLOT_1 = SLOT_0 + HALF_HOUR
SLOT_2 = SLOT_0 + HALF_HOUR * 2

RESPONSE = {"data": [slot(SLOT_0, 150), slot(SLOT_1, 140)]}

def ok(body=RESPONSE):
    """A 200 response with `body` as its json"""
    return httpx.Response(200, json=body)
