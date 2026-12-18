"""Tests for forecast.py: validating and storing a snapshot, its raw body and its slots.

These need the local Postgres (see conftest.py) and are skipped without it.
"""

import psycopg
import pytest

import forecast
from helpers import NOW, RESPONSE, SLOT_0, SLOT_1, SLOT_2, fake_api, ok, slot
from schemas import ForecastResponse


RESPONSE_WITH_GAP = {"data": [slot(SLOT_0, 150), slot(SLOT_1, None), slot(SLOT_2, 130)]}
INVALID_RESPONSE = {"data": [{"to": "2026-12-14T22:00Z"}]}   # missing "from" and "intensity"

def stored(url):
    """Everything the collector stored: snapshots, values and raw bodies."""
    with psycopg.connect(url) as conn:
        return (
            conn.execute(
                "SELECT fetched_at, runner, triggered_by, slot_count, first_slot FROM forecast_snapshot"
            ).fetchall(),
            conn.execute("SELECT slot_start, forecast FROM forecast_value ORDER BY slot_start").fetchall(),
            conn.execute("SELECT body FROM forecast_raw").fetchall(),
        )


def test_stores_snapshot_slots_and_raw_body(collector_url):
    transport, _ = fake_api(ok())
    assert forecast.collect_forecast(
        collector_url,
        runner="test",
        triggered_by="cron-job.org",
        now=NOW,
        transport=transport,
    ) == 0

    snapshots, values, raws = stored(collector_url)
    assert snapshots == [(NOW, "test", "cron-job.org", 2, SLOT_0)]
    assert values == [(SLOT_0, 150), (SLOT_1, 140)]
    assert raws == [(RESPONSE,)]


def test_slots_after_a_missing_forecast_are_stored(collector_url, capsys):
    transport, _ = fake_api(ok(RESPONSE_WITH_GAP))
    assert forecast.collect_forecast(
        collector_url,
        runner="test",
        triggered_by="manual",
        now=NOW,
        transport=transport,
    ) == 0
    assert f"skipped 1 slot(s) without a forecast: {SLOT_1:%Y-%m-%d %H:%M}" in capsys.readouterr().err

    snapshots, values, raws = stored(collector_url)
    assert snapshots == [(NOW, "test", "manual", 2, SLOT_0)]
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
    assert forecast.collect_forecast(
        collector_url,
        runner="test",
        triggered_by="manual",
        now=NOW,
        transport=transport,
    ) == 1
    assert message in capsys.readouterr().err
    assert len(requests) == 1                     # bad data is not retried

    snapshots, values, raws = stored(collector_url)
    assert snapshots == [(NOW, "test", "manual", 0, None)]
    assert values == []
    assert raws == [(body,)]


def test_same_snapshot_twice_is_stored_once(collector_url):
    slots = ForecastResponse.model_validate(RESPONSE).data

    with psycopg.connect(collector_url, autocommit=True) as conn:
        first = forecast.store_snapshot(conn, NOW, RESPONSE, slots, runner="test", triggered_by="manual")
        second = forecast.store_snapshot(conn, NOW, RESPONSE, slots, runner="test", triggered_by="manual")

    assert first is not None
    assert second is None
    snapshots, values, raws = stored(collector_url)
    assert (len(snapshots), len(values), len(raws)) == (1, 2, 1)


def test_other_runner_at_same_time_is_a_separate_snapshot(collector_url):
    slots = ForecastResponse.model_validate(RESPONSE).data

    with psycopg.connect(collector_url, autocommit=True) as conn:
        first = forecast.store_snapshot(conn, NOW, RESPONSE, slots, runner="github-actions", triggered_by="schedule")
        second = forecast.store_snapshot(conn, NOW, RESPONSE, slots, runner="manual", triggered_by="manual")
    assert first is not None
    assert second is not None
    assert len(stored(collector_url)[0]) == 2

def test_triggered_by_values_match_the_database_check(collector_url):
    with psycopg.connect(collector_url) as conn:
        check = conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
            " WHERE conname = 'triggered_by_known'"
        ).fetchone()
    assert check is not None
    # Expected: "CHECK ((triggered_by = ANY (ARRAY['manual'::text, 'schedule'::text, 'cron-job.org'::text])))"
    assert set(check[0].split("'")[1::2]) == set(forecast.TRIGGERED_BY_VALUES)
