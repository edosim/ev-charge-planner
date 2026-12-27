"""Tests for neso.py, the Carbon Intensity API client, against a fake API (httpx.MockTransport).

No database needed.
"""

import httpx
import pytest

import neso
from helpers import NOW, RESPONSE, fake_api, ok


def test_fetch_body_uses_given_time_and_names_itself():
    transport, requests = fake_api(ok())
    assert neso.fetch_body(NOW, transport) == RESPONSE
    assert requests[0].url.host == "api.carbonintensity.org.uk"
    assert requests[0].url.path == f"/intensity/{NOW:%Y-%m-%dT%H:%MZ}/fw48h"
    assert "ev-charge-planner" in requests[0].headers["User-Agent"]


@pytest.mark.parametrize(
    ("status", "transient"),
    [
        (429, True),  # Too many requests
        (500, True),  # Internal server error
        (503, True),  # Service unavailable
        (400, False),  # Bad request
        (404, False),  # Not found
    ],
)
def test_which_http_errors_are_retried(status, transient):
    request = httpx.Request("GET", "https://example.org")
    error = httpx.HTTPStatusError("x", request=request, response=httpx.Response(status, request=request))
    assert neso.http_is_transient(error) is transient
