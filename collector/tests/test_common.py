"""Tests for common.with_retries: which errors are retried, how often, and the waits between attempts.

No database needed.
"""

import httpx
import psycopg
import pytest

import common
from helpers import NOW, RESPONSE, fake_api, ok
import neso


def test_retries_server_errors_then_succeeds():
    transport, requests = fake_api(httpx.Response(503), httpx.Response(503), ok())
    delays: list[float] = []

    body = common.with_retries(
        lambda: neso.fetch_body(NOW, transport), neso.http_is_transient, "test", delays.append
    )

    assert body == RESPONSE
    assert len(requests) == 3
    assert delays == [2, 4]


def test_gives_up_after_three_attempts():
    transport, requests = fake_api(httpx.Response(503))
    with pytest.raises(httpx.HTTPStatusError):
        common.with_retries(
            lambda: neso.fetch_body(NOW, transport), neso.http_is_transient, "test", lambda s: None
        )
    assert len(requests) == 3


def test_does_not_retry_client_errors():
    transport, requests = fake_api(httpx.Response(404))
    with pytest.raises(httpx.HTTPStatusError):
        common.with_retries(
            lambda: neso.fetch_body(NOW, transport), neso.http_is_transient, "test", lambda s: None
        )
    assert len(requests) == 1


def test_retried_failures_are_recorded_without_the_host(capsys):
    calls = []

    def connect():
        calls.append(1)
        if len(calls) < 3:
            raise psycopg.OperationalError("failed to resolve host 'db-host.invalid'")
        return "connected"

    retried: list[str] = []
    result = common.with_retries(connect, common.db_is_transient, "Database write", lambda s: None, retried)

    assert result == "connected"
    assert retried == ["Database write failed (OperationalError)"] * 2
    assert "db-host" not in capsys.readouterr().err


def test_retried_list_stays_empty_when_nothing_fails():
    retried: list[str] = []
    result = common.with_retries(lambda: "connected", common.db_is_transient, "Database write", lambda s: None, retried)

    assert result == "connected"
    assert retried == []
