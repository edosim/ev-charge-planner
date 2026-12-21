"""Tests for settle.py: storing new and revised actuals for the last 7 days.

Tests that use `collector_url` need the local Postgres (see conftest.py) and are skipped without it.
"""

from datetime import datetime, timedelta, timezone

import psycopg
import pytest

import neso
import settle
from helpers import fake_api, ok, slot
from schemas import ForecastResponse


SETTLE_NOW = datetime(2026, 12, 15, 3, 17, tzinfo=timezone.utc)
PAST_0 = datetime(2026, 12, 15, 2, 0, tzinfo=timezone.utc)
PAST_1 = PAST_0 + timedelta(minutes=30)
PAST_2 = PAST_0 + timedelta(minutes=60)      # in progress at 03:17: no actual yet

SETTLED = {"data": [slot(PAST_0, 150, 148), slot(PAST_1, 140, 145), slot(PAST_2, 130)]}


def settled_rows(url):
    """Every version stored in settled_slot, oldest first for each half-hour."""
    with psycopg.connect(url) as conn:
        return conn.execute(
            "SELECT slot_start, fetched_at, actual, final_forecast"
            " FROM settled_slot ORDER BY slot_start, fetched_at"
        ).fetchall()


def test_fetch_settled_asks_for_the_last_7_days():
    transport, requests = fake_api(ok(SETTLED))
    assert neso.fetch_settled(SETTLE_NOW, settle.SETTLE_LOOKBACK, transport) == SETTLED
    past_7days = SETTLE_NOW - timedelta(days=7)
    assert requests[0].url.path == f"/intensity/{past_7days:%Y-%m-%dT%H:%MZ}/{SETTLE_NOW:%Y-%m-%dT%H:%MZ}"


def test_settle_without_actuals_exits_with_1_before_touching_the_database(capsys):
    transport, _ = fake_api(ok({"data": [slot(PAST_2, 130)]}))
    # "host=invalid.invalid" would return an OperationalError if it connects to the database
    # before validating the slots
    assert settle.settle("host=invalid.invalid", now=SETTLE_NOW, transport=transport) == 1
    assert "no slots with an actual" in capsys.readouterr().err


def test_settle_stores_slots_that_have_an_actual(collector_url, capsys):
    transport, _ = fake_api(ok(SETTLED))
    assert settle.settle(collector_url, now=SETTLE_NOW, transport=transport) == 0
    assert (
        "Settled 2 slots with an actual value "
        "from 2026-12-15 02:00 to 2026-12-15 03:00 UTC: "
        "2 new, 0 revised, 0 unchanged."
    ) in capsys.readouterr().out

    assert settled_rows(collector_url) == [
        (PAST_0, SETTLE_NOW, 148, 150),
        (PAST_1, SETTLE_NOW, 145, 140),
    ]


def test_settle_again_with_the_same_values_adds_nothing(collector_url, capsys):
    transport, _ = fake_api(ok(SETTLED))
    assert settle.settle(collector_url, now=SETTLE_NOW, transport=transport) == 0
    assert settle.settle(collector_url, now=SETTLE_NOW + timedelta(days=1), transport=transport) == 0
    assert "0 new, 0 revised, 2 unchanged" in capsys.readouterr().out
    assert len(settled_rows(collector_url)) == 2


@pytest.mark.parametrize("revised", [
    slot(PAST_1, 140, 147),      # actual revised
    slot(PAST_1, 139, 145),      # final forecast revised
])
def test_settle_keeps_both_versions_of_a_revised_slot(collector_url, capsys, revised):
    later = SETTLE_NOW + timedelta(days=1)
    first, _ = fake_api(ok(SETTLED))
    second, _ = fake_api(ok({"data": [slot(PAST_0, 150, 148), revised]}))

    assert settle.settle(collector_url, now=SETTLE_NOW, transport=first) == 0
    assert settle.settle(collector_url, now=later, transport=second) == 0

    assert "0 new, 1 revised, 1 unchanged" in capsys.readouterr().out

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


@pytest.mark.parametrize(("before", "after", "change"), [
    (None, None, "unchanged"),      # still no final forecast
    (None, 150, "revised"),         # a final forecast appears
    (150, None, "revised"),         # a final forecast disappears
])
def test_a_missing_final_forecast_is_compared_as_a_value(collector_url, before, after, change):
    first = ForecastResponse.model_validate({"data": [slot(PAST_0, before, 148)]}).data
    second = ForecastResponse.model_validate({"data": [slot(PAST_0, after, 148)]}).data

    with psycopg.connect(collector_url, autocommit=True) as conn:
        settle.store_settled(conn, SETTLE_NOW, first)
        settled = settle.store_settled(conn, SETTLE_NOW + timedelta(days=1), second)

    assert [s.change for s in settled] == [change]
    assert len(settled_rows(collector_url)) == (1 if change == "unchanged" else 2)
