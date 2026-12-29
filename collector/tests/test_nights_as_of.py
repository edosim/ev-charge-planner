"""Test for the analysis/sql/nights_as_of.sql query. They temporarily live here because the database is already set up

Tests use `collector_url` and `analyst_url` and need the local Postgres (see conftest.py) and are skipped without it.
"""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import LiteralString, cast

import psycopg
import pytest
from psycopg.rows import dict_row

import forecast
import settle
from constants import UK
from helpers import generate_slots, slot
from schemas import ForecastResponse

SQL_PATH = Path(__file__).resolve().parents[2] / "analysis" / "sql" / "nights_as_of.sql"
NIGHTS_AS_OF = cast(LiteralString, SQL_PATH.read_text(encoding="utf-8"))


def nights_as_of(url, start, end):
    """Run the query for the nights from `start` to `end`. One dictionary per row."""
    with psycopg.connect(url) as conn, conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(NIGHTS_AS_OF, {"start": start, "end": end}).fetchall()


def fill(collector_url, fetched_at, settled_until, slot_count=96, forecast_value=150, actual_value=130):
    """Store one snapshot at `fetched_at` with `slot_count` slots,
    and actuals for the 7 days up to `settled_until`.
    """
    with psycopg.connect(collector_url, autocommit=True) as conn:
        start = fetched_at.replace(minute=0 if fetched_at.minute < 30 else 30, second=0, microsecond=0)
        body = {"data": generate_slots(start, [forecast_value] * slot_count)}
        slots = ForecastResponse.model_validate(body).data
        forecast.store_snapshot(conn, fetched_at, body, slots, runner="test", triggered_by="manual")
        half_hours = sorted(settled_until - timedelta(minutes=30 * i) for i in range(7 * 48))
        settled = [ForecastResponse.model_validate({"data": [slot(t, 100, actual_value)]}).data[0] for t in half_hours]
        settle.store_settled(conn, settled_until, settled)


def test_one_normal_night_and_one_with_missing_actuals(collector_url, analyst_url):
    start = datetime(2026, 12, 16, 19, 0, tzinfo=UTC)
    for day in (16, 17):
        # most recent snapshot
        fill(
            collector_url,
            datetime(2026, 12, day, 18, 37, tzinfo=UTC),
            forecast_value=150,
            settled_until=datetime(2026, 12, day + 1, 3, 0, tzinfo=UTC),
        )
        # older snapshot: must not be used
        fill(
            collector_url,
            datetime(2026, 12, day, 18, 7, tzinfo=UTC),
            forecast_value=50,
            settled_until=datetime(2026, 12, day + 1, 3, 0, tzinfo=UTC),
        )
        # after plug-in: must not be used
        fill(
            collector_url,
            datetime(2026, 12, day, 19, 7, tzinfo=UTC),
            forecast_value=60,
            settled_until=datetime(2026, 12, day + 1, 3, 0, tzinfo=UTC),
        )
    rows = nights_as_of(analyst_url, date(2026, 12, 16), date(2026, 12, 17))

    assert len(rows) == 48
    # 16 dec
    assert rows[0]["fetched_at"] == datetime(2026, 12, 16, 18, 37, tzinfo=UTC)
    assert rows[0]["slot_start"] == start
    assert rows[0]["forecast"] == 150
    assert rows[0]["final_forecast"] == 100
    assert rows[0]["actual"] == 130
    assert rows[0]["age"] == timedelta(minutes=23)
    assert rows[23]["slot_start"] == start + timedelta(hours=11, minutes=30)
    assert rows[23]["final_forecast"] == 100  # settled by tomorrow
    assert rows[23]["actual"] == 130
    # 17 dec
    assert rows[24]["fetched_at"] == datetime(2026, 12, 17, 18, 37, tzinfo=UTC)
    assert rows[24]["slot_start"] == start + timedelta(days=1)
    assert rows[24]["forecast"] == 150
    assert rows[24]["final_forecast"] == 100
    assert rows[24]["actual"] == 130
    assert rows[24]["age"] == timedelta(minutes=23)
    assert rows[47]["slot_start"] == start + timedelta(days=1, hours=11, minutes=30)
    assert rows[47]["final_forecast"] is None  # not yet settled
    assert rows[47]["actual"] is None


def test_spring_clock_change_gives_22_slots(collector_url, analyst_url):
    fill(
        collector_url,
        datetime(2027, 3, 27, 18, 37, tzinfo=UK).astimezone(UTC),
        settled_until=datetime(2027, 3, 27, 12, 0, tzinfo=UK).astimezone(UTC),
    )
    rows = nights_as_of(analyst_url, date(2027, 3, 27), date(2027, 3, 27))
    assert len(rows) == 22


def test_autumn_clock_change_gives_26_slots(collector_url, analyst_url):
    fill(
        collector_url,
        datetime(2026, 10, 24, 18, 37, tzinfo=UK).astimezone(UTC),
        settled_until=datetime(2026, 10, 24, 3, 0, tzinfo=UK).astimezone(UTC),
    )
    rows = nights_as_of(analyst_url, date(2026, 10, 24), date(2026, 10, 24))
    assert len(rows) == 26


@pytest.mark.parametrize(
    "minute, n_rows",
    [
        (0, 1),  # 18:00 exactly one hour
        (1, 24),  # 18:01 less than one hour
    ],
)
def test_snapshot_over_an_hour_old_is_not_used(collector_url, analyst_url, minute, n_rows):
    fill(
        collector_url,
        datetime(2026, 12, 16, 18, minute, tzinfo=UK).astimezone(UTC),
        settled_until=datetime(2026, 12, 16, 3, 0, tzinfo=UK).astimezone(UTC),
    )
    rows = nights_as_of(analyst_url, date(2026, 12, 16), date(2026, 12, 16))

    assert len(rows) == n_rows
    assert rows[0]["age"] == timedelta(minutes=60 - minute)
    if n_rows == 1:
        assert rows[0]["forecast"] is None
    else:
        assert rows[0]["forecast"] == 150


def test_empty_snapshot_gives_one_row(collector_url, analyst_url):
    fill(
        collector_url,
        datetime(2026, 12, 16, 18, 37, tzinfo=UK).astimezone(UTC),
        slot_count=0,
        settled_until=datetime(2026, 12, 16, 3, 0, tzinfo=UK).astimezone(UTC),
    )

    rows = nights_as_of(analyst_url, date(2026, 12, 16), date(2026, 12, 16))

    assert len(rows) == 1
    assert rows[0]["night_start"] == datetime(2026, 12, 16, 19, 0, tzinfo=UK).astimezone(UTC)
    assert rows[0]["deadline"] == datetime(2026, 12, 17, 7, 0, tzinfo=UK).astimezone(UTC)
    assert rows[0]["fetched_at"] == datetime(2026, 12, 16, 18, 37, tzinfo=UK).astimezone(UTC)
    assert rows[0]["age"] == timedelta(minutes=23)
    for col in ("slot_start", "forecast", "actual", "final_forecast"):
        assert rows[0][col] is None


def test_no_snapshot_gives_one_row(collector_url, analyst_url):

    rows = nights_as_of(analyst_url, date(2026, 12, 16), date(2026, 12, 16))

    assert len(rows) == 1
    assert rows[0]["night_start"] == datetime(2026, 12, 16, 19, 0, tzinfo=UK).astimezone(UTC)
    assert rows[0]["deadline"] == datetime(2026, 12, 17, 7, 0, tzinfo=UK).astimezone(UTC)
    for col in ("fetched_at", "age", "slot_start", "forecast", "actual", "final_forecast"):
        assert rows[0][col] is None
