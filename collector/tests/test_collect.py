"""Tests for collector/collect.py, with a fake API (httpx.MockTransport) and a fixed clock.

The tests that need Postgres use your local Docker database and are skipped
unless TEST_ADMIN_DATABASE_URL is set to a superuser connection string, e.g.

    $env:TEST_ADMIN_DATABASE_URL = "postgresql://postgres:localdev@localhost:5432/postgres"

Each of those tests gets its own brand-new database, which is dropped afterwards.
"""

from datetime import datetime, timedelta, timezone

import httpx
import psycopg
import pytest

import collect
from schemas import ForecastResponse

NOW = datetime(2026, 12, 14, 22, 7, 15, tzinfo=timezone.utc)
SLOT_0 = datetime(2026, 12, 14, 22, 0, tzinfo=timezone.utc)
SLOT_1 = SLOT_0 + timedelta(minutes=30)
SLOT_2 = SLOT_0 + timedelta(minutes=60)


def slot(start, forecast, actual=None):
    """One slot in the API's JSON format."""
    end = start + timedelta(minutes=30)
    return {"from": f"{start:%Y-%m-%dT%H:%MZ}", "to": f"{end:%Y-%m-%dT%H:%MZ}",
            "intensity": {"forecast": forecast, "actual": actual, "index": "moderate"}}


RESPONSE = {"data": [slot(SLOT_0, 150), slot(SLOT_1, 140)]}
RESPONSE_WITH_GAP = {"data": [slot(SLOT_0, 150), slot(SLOT_1, None), slot(SLOT_2, 130)]}
INVALID_RESPONSE = {"data": [{"to": "2026-12-14T22:00Z"}]}   # missing "from" and "intensity"


def fake_api(*responses):
    """A fake API that returns `responses` in turn and records each request."""
    requests = []

    # answer with the responses in order, then keep repeating the last one
    def handler(request):
        requests.append(request)
        return responses[min(len(requests), len(responses)) - 1]

    return httpx.MockTransport(handler), requests


def ok(body=RESPONSE):
    return httpx.Response(200, json=body)


def stored(url):
    """Everything the collector stored: snapshots, values and raw bodies."""
    with psycopg.connect(url) as conn:
        return (
            conn.execute(
                "SELECT fetched_at, runner, slot_count, first_slot FROM forecast_snapshot"
            ).fetchall(),
            conn.execute("SELECT slot_start, forecast FROM forecast_value ORDER BY slot_start").fetchall(),
            conn.execute("SELECT body FROM forecast_raw").fetchall(),
        )


# ---- fetching (no database) ----

def test_fetch_body_uses_given_time_and_names_itself():
    transport, requests = fake_api(ok())
    assert collect.fetch_body(NOW, transport) == RESPONSE
    assert requests[0].url.host == "api.carbonintensity.org.uk"
    assert requests[0].url.path == f"/intensity/{NOW:%Y-%m-%dT%H:%MZ}/fw48h"
    assert "ev-charge-planner" in requests[0].headers["User-Agent"]


@pytest.mark.parametrize(("status", "transient"), [
    (429, True),  # Too many requests
    (500, True),  # Internal server error
    (503, True),  # Service unavailable
    (400, False),  # Bad request
    (404, False),  # Not found
])
def test_which_http_errors_are_retried(status, transient):
    request = httpx.Request("GET", "https://example.org")
    error = httpx.HTTPStatusError("x", request=request, response=httpx.Response(status, request=request))
    assert collect.http_is_transient(error) is transient


def test_retries_server_errors_then_succeeds():
    transport, requests = fake_api(httpx.Response(503), httpx.Response(503), ok())
    delays: list[float] = []

    body = collect.with_retries(
        lambda: collect.fetch_body(NOW, transport), collect.http_is_transient, "test", delays.append
    )

    assert body == RESPONSE
    assert len(requests) == 3
    assert delays == [2, 4]


def test_gives_up_after_three_attempts():
    transport, requests = fake_api(httpx.Response(503))
    with pytest.raises(httpx.HTTPStatusError):
        collect.with_retries(
            lambda: collect.fetch_body(NOW, transport), collect.http_is_transient, "test", lambda s: None
        )
    assert len(requests) == 3


def test_does_not_retry_client_errors():
    transport, requests = fake_api(httpx.Response(404))
    with pytest.raises(httpx.HTTPStatusError):
        collect.with_retries(
            lambda: collect.fetch_body(NOW, transport), collect.http_is_transient, "test", lambda s: None
        )
    assert len(requests) == 1


def test_missing_database_url_exits_with_2(monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert collect.main(["forecast"]) == 2
    assert "DATABASE_URL" in capsys.readouterr().err


# ---- storing (database, as the collector role) ----

def test_stores_snapshot_slots_and_raw_body(collector_url):
    transport, _ = fake_api(ok())
    assert collect.collect_forecast(collector_url, "test", now=NOW, transport=transport) == 0

    snapshots, values, raws = stored(collector_url)
    assert snapshots == [(NOW, "test", 2, SLOT_0)]
    assert values == [(SLOT_0, 150), (SLOT_1, 140)]
    assert raws == [(RESPONSE,)]


def test_slots_after_a_missing_forecast_are_stored(collector_url, capsys):
    transport, _ = fake_api(ok(RESPONSE_WITH_GAP))
    assert collect.collect_forecast(collector_url, "test", now=NOW, transport=transport) == 0
    assert f"skipped 1 slot(s) without a forecast: {SLOT_1:%Y-%m-%d %H:%M}" in capsys.readouterr().err

    snapshots, values, raws = stored(collector_url)
    assert snapshots == [(NOW, "test", 2, SLOT_0)]
    assert values == [(SLOT_0, 150), (SLOT_2, 130)]
    assert raws == [(RESPONSE_WITH_GAP,)]


@pytest.mark.parametrize(("body", "message"), [
    (INVALID_RESPONSE, "failed validation"),
    ({"data": [slot(SLOT_0, 150), slot(SLOT_2, 130)]}, "failed validation"),   # 22:30 missing
    ({"data": [slot(SLOT_0, None)]}, "no slots with a forecast"),
    ({"data": []}, "no slots with a forecast"),
])
def test_unusable_response_is_kept_raw_and_the_run_fails(collector_url, capsys, body, message):
    transport, requests = fake_api(ok(body))
    assert collect.collect_forecast(collector_url, "test", now=NOW, transport=transport) == 1
    assert message in capsys.readouterr().err
    assert len(requests) == 1                     # bad data is not retried

    snapshots, values, raws = stored(collector_url)
    assert snapshots == [(NOW, "test", 0, None)]
    assert values == []
    assert raws == [(body,)]


def test_same_snapshot_twice_is_stored_once(collector_url):
    slots = ForecastResponse.model_validate(RESPONSE).data

    with psycopg.connect(collector_url, autocommit=True) as conn:
        first = collect.store_snapshot(conn, NOW, "test", RESPONSE, slots)
        second = collect.store_snapshot(conn, NOW, "test", RESPONSE, slots)

    assert first is not None
    assert second is None
    snapshots, values, raws = stored(collector_url)
    assert (len(snapshots), len(values), len(raws)) == (1, 2, 1)


def test_other_runner_at_same_time_is_a_separate_snapshot(collector_url):
    slots = ForecastResponse.model_validate(RESPONSE).data

    with psycopg.connect(collector_url, autocommit=True) as conn:
        assert collect.store_snapshot(conn, NOW, "github-actions", RESPONSE, slots) is not None
        assert collect.store_snapshot(conn, NOW, "cloud-run", RESPONSE, slots) is not None


# ---- settle ----

SETTLE_NOW = datetime(2026, 12, 15, 3, 17, tzinfo=timezone.utc)
PAST_0 = datetime(2026, 12, 15, 2, 0, tzinfo=timezone.utc)
PAST_1 = PAST_0 + timedelta(minutes=30)
PAST_2 = PAST_0 + timedelta(minutes=60)      # in progress at 03:17: no actual yet

SETTLED = {"data": [slot(PAST_0, 150, 148), slot(PAST_1, 140, 145), slot(PAST_2, 130)]}


def settled_rows(url):
    with psycopg.connect(url) as conn:
        return conn.execute(
            "SELECT slot_start, fetched_at, actual, final_forecast"
            " FROM settled_slot ORDER BY slot_start, fetched_at"
        ).fetchall()


def test_fetch_settled_asks_for_the_last_7_days():
    transport, requests = fake_api(ok(SETTLED))
    assert collect.fetch_settled(SETTLE_NOW, transport) == SETTLED
    past_7days = SETTLE_NOW - timedelta(days=7)
    assert requests[0].url.path == f"/intensity/{past_7days:%Y-%m-%dT%H:%MZ}/{SETTLE_NOW:%Y-%m-%dT%H:%MZ}"


def test_settle_without_actuals_exits_with_1_before_touching_the_database(capsys):
    transport, _ = fake_api(ok({"data": [slot(PAST_2, 130)]}))
    # "host=invalid.invalid" would return and OperationalError if it connects to the database
    # before validating the slots
    assert collect.settle("host=invalid.invalid", now=SETTLE_NOW, transport=transport) == 1
    assert "no slots with an actual" in capsys.readouterr().err


def test_settle_command_needs_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert collect.main(["settle"]) == 2


def test_settle_stores_slots_that_have_an_actual(collector_url, capsys):
    transport, _ = fake_api(ok(SETTLED))
    assert collect.settle(collector_url, now=SETTLE_NOW, transport=transport) == 0
    assert "Stored 2 new or revised slot(s), out of 2" in capsys.readouterr().out

    assert settled_rows(collector_url) == [
        (PAST_0, SETTLE_NOW, 148, 150),
        (PAST_1, SETTLE_NOW, 145, 140),
    ]


def test_settle_again_with_the_same_values_adds_nothing(collector_url, capsys):
    transport, _ = fake_api(ok(SETTLED))
    assert collect.settle(collector_url, now=SETTLE_NOW, transport=transport) == 0
    assert collect.settle(collector_url, now=SETTLE_NOW + timedelta(days=1), transport=transport) == 0
    assert "Stored 0 new or revised slot(s)" in capsys.readouterr().out
    assert len(settled_rows(collector_url)) == 2


@pytest.mark.parametrize("revised", [
    slot(PAST_1, 140, 147),      # actual revised
    slot(PAST_1, 139, 145),      # final forecast revised
])
def test_settle_keeps_both_versions_of_a_revised_slot(collector_url, revised):
    later = SETTLE_NOW + timedelta(days=1)
    first, _ = fake_api(ok(SETTLED))
    second, _ = fake_api(ok({"data": [slot(PAST_0, 150, 148), revised]}))

    assert collect.settle(collector_url, now=SETTLE_NOW, transport=first) == 0
    assert collect.settle(collector_url, now=later, transport=second) == 0

    rows = settled_rows(collector_url)
    assert [r for r in rows if r[0] == PAST_0] == [(PAST_0, SETTLE_NOW, 148, 150)]   # unchanged: one version
    past_1 = [r for r in rows if r[0] == PAST_1]
    assert [r[1] for r in past_1] == [SETTLE_NOW, later]                            # two versions

    with psycopg.connect(collector_url) as conn:
        latest = conn.execute(
            "SELECT actual, final_forecast FROM settled_latest WHERE slot_start = %s", (PAST_1,)
        ).fetchone()
    intensity = revised["intensity"]
    assert latest == (intensity["actual"], intensity["forecast"])
