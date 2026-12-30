"""Tests for analysis/sql/planner.sql

Tests use `collector_url` and `analyst_url` and need the local Postgres (see db/tests/db_fixtures.py) and are skipped without it.
"""

import itertools
import random
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import LiteralString, cast

import psycopg
import pytest
from psycopg.rows import dict_row

import forecast
import settle
from constants import UK
from helpers import HALF_HOUR, generate_slots, slot
from planner import plan_charge
from schemas import ChargeRequest, ForecastResponse

SQL_DIR = Path(__file__).resolve().parents[1] / "sql"
PLANNER = cast(LiteralString, (SQL_DIR / "planner.sql").read_text(encoding="utf-8"))


def normalised(filename):
    """The query without comments, and with every run of spaces and line breaks as one space."""
    query = (SQL_DIR / filename).read_text(encoding="utf-8")
    return " ".join(re.sub(r"--.*", "", query).split())


def test_planner_contains_the_current_nights_as_of():
    """planner.sql has its own copy of nights_as_of.sql, with its last SELECT as a CTE."""
    nights_as_of = normalised("nights_as_of.sql").removesuffix(" ORDER BY night_start, slot_start;")
    first_ctes, last_select = nights_as_of.rsplit(") SELECT ", maxsplit=1)

    expected = f"{first_ctes}), nights_as_of AS ( SELECT {last_select} ), counted_nights AS ("
    assert expected in normalised("planner.sql")


def planner(url, start, end):
    """Run the query for the nights from `start` to `end`. One dictionary per row."""
    with psycopg.connect(url) as conn, conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(PLANNER, {"start": start, "end": end}).fetchall()


def fill_snapshot(collector_url: str, fetched_at: datetime, forecasts: Sequence[int | None]) -> None:
    """Store one snapshot at fetched_at, starting with the half-hour in progress."""
    with psycopg.connect(collector_url, autocommit=True) as conn:
        start = fetched_at.replace(minute=0 if fetched_at.minute < 30 else 30, second=0, microsecond=0)
        body = {"data": generate_slots(start, forecasts)}
        slots = ForecastResponse.model_validate(body).data
        forecast.store_snapshot(conn, fetched_at, body, slots, runner="test", triggered_by="manual")


def fill_actuals(collector_url: str, settled_until: datetime) -> None:
    """Store actuals for the 7 days up to settled_until"""
    with psycopg.connect(collector_url, autocommit=True) as conn:
        half_hours = sorted(settled_until - timedelta(minutes=30 * i) for i in range(7 * 48))
        settled = [ForecastResponse.model_validate({"data": [slot(t, 100, 90)]}).data[0] for t in half_hours]
        settle.store_settled(conn, settled_until, settled)


def test_planner_all_columns_are_present(collector_url, analyst_url):
    fill_snapshot(collector_url, datetime(2026, 12, 16, 18, 37, tzinfo=UTC), [150] * 96)
    fill_actuals(collector_url, datetime(2026, 12, 17, 3, 0, tzinfo=UTC))
    rows = planner(analyst_url, date(2026, 12, 16), date(2026, 12, 16))

    assert len(rows) == 16
    assert set([row["night_start"] for row in rows]) == {datetime(2026, 12, 16, 19, 0, tzinfo=UTC)}
    assert set([row["deadline"] for row in rows]) == {datetime(2026, 12, 17, 7, 0, tzinfo=UTC)}
    assert set([row["fetched_at"] for row in rows]) == {datetime(2026, 12, 16, 18, 37, tzinfo=UTC)}
    assert set([row["age"] for row in rows]) == {timedelta(minutes=23)}
    assert rows[0]["slot_start"] == datetime(2026, 12, 16, 19, 0, tzinfo=UTC)
    assert set([row["forecast"] for row in rows]) == {150}
    assert set([row["actual"] for row in rows]) == {90}
    assert set([row["final_forecast"] for row in rows]) == {100}
    assert set([row["mode"] for row in rows]) == {"continuous", "discrete"}


def test_planner_orders_slots_correctly(collector_url, analyst_url):
    for day in (16, 17):
        fill_snapshot(collector_url, datetime(2026, 12, day, 18, 37, tzinfo=UTC), [150] * 96)
    fill_actuals(collector_url, datetime(2026, 12, 16, 3, 0, tzinfo=UTC))
    rows = planner(analyst_url, date(2026, 12, 16), date(2026, 12, 17))

    assert len(rows) == 32
    assert all([n0 <= n1 for n0, n1 in itertools.pairwise([row["night_start"] for row in rows])])
    assert rows[0]["mode"] == "continuous"
    assert rows[8]["mode"] == "discrete"
    assert all(
        [s0 < s1 for s0, s1 in itertools.pairwise([row["slot_start"] for row in rows if row["mode"] == "continuous"])]
    )
    assert all(
        [s0 < s1 for s0, s1 in itertools.pairwise([row["slot_start"] for row in rows if row["mode"] == "discrete"])]
    )


def test_planner_returns_independent_plans_for_different_nights(collector_url, analyst_url):
    for day, forecast_value in zip((16, 17), (150, 50), strict=True):
        fill_snapshot(collector_url, datetime(2026, 12, day, 18, 37, tzinfo=UTC), [forecast_value] * 96)
    fill_actuals(collector_url, datetime(2026, 12, 16, 3, 0, tzinfo=UTC))
    rows = planner(analyst_url, date(2026, 12, 16), date(2026, 12, 17))

    first = [row["forecast"] for row in rows if row["night_start"] == datetime(2026, 12, 16, 19, 00, tzinfo=UTC)]
    second = [row["forecast"] for row in rows if row["night_start"] == datetime(2026, 12, 17, 19, 00, tzinfo=UTC)]

    assert first == [150] * 16
    assert second == [50] * 16


@pytest.mark.parametrize("seed", range(50))
@pytest.mark.parametrize(
    "night",
    [
        date(2026, 12, 16),  # normal night: 24 half-hours
        date(2027, 3, 27),  # clocks go forward: 22 half-hours
        date(2026, 10, 24),  # clocks go back: 26 half-hours
    ],
)
def test_planner_and_python_backend_plans_match(collector_url, analyst_url, night, seed):
    rng = random.Random(seed)
    forecasts = [rng.randint(20, 40) for _ in range(96)]

    # UK times, converted to UTC
    fetched_at = datetime.combine(night, time(18, 37), tzinfo=UK).astimezone(UTC)
    plug_in = datetime.combine(night, time(19, 0), tzinfo=UK).astimezone(UTC)
    deadline = datetime.combine(night + timedelta(days=1), time(7, 0), tzinfo=UK).astimezone(UTC)

    # planner.sql
    fill_snapshot(collector_url, fetched_at, forecasts)
    rows = planner(analyst_url, night, night)

    continuous_planner = [row["slot_start"] for row in rows if row["mode"] == "continuous"]
    discrete_planner = [row["slot_start"] for row in rows if row["mode"] == "discrete"]

    # backend
    request_continuous = ChargeRequest(charge_needed_kwh=28, charge_rate_kw=7, deadline=deadline, mode="continuous")
    request_discrete = ChargeRequest(charge_needed_kwh=28, charge_rate_kw=7, deadline=deadline, mode="discrete")

    body = {"data": generate_slots(plug_in - HALF_HOUR, forecasts)}
    slots = ForecastResponse.model_validate(body).data
    # remove 18:30 slot
    slots = [s for s in slots if s.start >= plug_in]

    continuous, *_ = plan_charge(slots, request_continuous)
    discrete, *_ = plan_charge(slots, request_discrete)

    continuous_backend = [s.start for s in continuous]
    discrete_backend = [s.start for s in discrete]

    assert continuous_backend == continuous_planner
    assert discrete_backend == discrete_planner


def test_planner_on_tie_both_modes_choose_earlier_slots(collector_url, analyst_url):
    fill_snapshot(collector_url, datetime(2026, 12, 16, 18, 37, tzinfo=UTC), [150] * 96)
    rows = planner(analyst_url, date(2026, 12, 16), date(2026, 12, 16))

    slot_starts = [datetime(2026, 12, 16, 19, 0, tzinfo=UTC) + HALF_HOUR * n for n in range(8)]

    assert [row["slot_start"] for row in rows if row["mode"] == "continuous"] == slot_starts
    assert [row["slot_start"] for row in rows if row["mode"] == "discrete"] == slot_starts


def test_planner_modes_differ(collector_url, analyst_url):
    # best slots are not consecutive
    forecasts = [50, 150] * 48
    fill_snapshot(collector_url, datetime(2026, 12, 16, 18, 37, tzinfo=UTC), forecasts)

    rows = planner(analyst_url, date(2026, 12, 16), date(2026, 12, 16))

    continuous = [row["slot_start"] for row in rows if row["mode"] == "continuous"]
    discrete = [row["slot_start"] for row in rows if row["mode"] == "discrete"]
    assert continuous != discrete
    assert [row["forecast"] for row in rows if row["mode"] == "discrete"] == [50] * 8


def test_planner_picks_continuous_block_at_end_of_night(collector_url, analyst_url):
    # best slot at 6.30, best block starts at 3.00 and ends at 7.00
    forecasts = [150] * 24 + [50]
    fill_snapshot(collector_url, datetime(2026, 12, 16, 18, 37, tzinfo=UTC), forecasts)

    rows = planner(analyst_url, date(2026, 12, 16), date(2026, 12, 16))

    slot_starts = [datetime(2026, 12, 17, 3, 0, tzinfo=UTC) + HALF_HOUR * n for n in range(8)]
    assert [row["slot_start"] for row in rows if row["mode"] == "continuous"] == slot_starts


@pytest.mark.parametrize(
    "night, forecast_slots, plan_slots",
    [
        (date(2027, 3, 27), 23, 16),  # 22 slots + slot at 18:30. Two plans of 8 slots
        (date(2027, 3, 27), 22, 0),  # 21 slots + slot at 18:30. No plans
        (date(2026, 10, 24), 27, 16),  # 26 slots + slot at 18:30. Two plans of 8 slots
        (date(2026, 10, 24), 26, 0),  # 25 slots + slot at 18:30. No plans
    ],
)
def test_planner_picks_from_correct_number_of_slots_during_clock_changes(
    collector_url, analyst_url, night, forecast_slots, plan_slots
):
    forecasts = [150] * forecast_slots
    fetched_at = datetime.combine(night, time(18, 37), tzinfo=UK).astimezone(UTC)
    fill_snapshot(collector_url, fetched_at, forecasts)

    rows = planner(analyst_url, night, night)

    assert len(rows) == plan_slots


@pytest.mark.parametrize(
    "night, n",  # n is number of valid slots
    [
        (date(2027, 3, 27), 22),
        (date(2026, 10, 24), 26),
    ],
)
def test_planner_picks_slots_before_deadline_during_clock_changes(collector_url, analyst_url, night, n):
    # Best slots before start and after deadline
    # Good slots at end of night (clock changes move deadline)
    forecasts = [10] + [150] * (n - 8) + [50] * 8 + [10] * 10
    fetched_at = datetime.combine(night, time(18, 37), tzinfo=UK).astimezone(UTC)
    fill_snapshot(collector_url, fetched_at, forecasts)

    rows = planner(analyst_url, night, night)
    assert set([row["forecast"] for row in rows]) == {50}


def test_planner_returns_no_rows_when_not_enough_slots_in_night(collector_url, analyst_url):
    # More than 8 slots less than 24
    fill_snapshot(collector_url, datetime(2026, 12, 16, 18, 37, tzinfo=UTC), [150] * 23)
    rows = planner(analyst_url, date(2026, 12, 16), date(2026, 12, 16))

    assert len(rows) == 0


def test_planner_returns_no_rows_when_snapshot_is_empty(collector_url, analyst_url):
    fill_snapshot(collector_url, datetime(2026, 12, 16, 18, 37, tzinfo=UTC), [])
    # Check that snapshot exists
    with psycopg.connect(analyst_url) as conn:
        check = conn.execute("SELECT snapshot_id FROM forecast_snapshot").fetchone()
    assert check is not None

    rows = planner(analyst_url, date(2026, 12, 16), date(2026, 12, 16))
    assert len(rows) == 0


def test_planner_returns_no_rows_when_no_snapshot_exists(analyst_url):
    rows = planner(analyst_url, date(2026, 12, 16), date(2026, 12, 16))
    assert len(rows) == 0


def test_planner_actuals_belong_to_the_right_rows(collector_url, analyst_url):
    forecasts = [n for n in range(96)]
    fill_snapshot(collector_url, datetime(2026, 12, 16, 18, 37, tzinfo=UTC), forecasts)

    actuals = [n + 100 for n in range(96)]
    half_hours = [datetime(2026, 12, 16, 18, 30, tzinfo=UTC) + HALF_HOUR * n for n in range(96)]
    settled = [
        ForecastResponse.model_validate({"data": [slot(t, 100, a)]}).data[0]
        for t, a in zip(half_hours, actuals, strict=True)
    ]

    with psycopg.connect(collector_url, autocommit=True) as conn:
        settle.store_settled(conn, datetime(2026, 12, 30, 18, 37, tzinfo=UTC), settled)

    rows = planner(analyst_url, date(2026, 12, 16), date(2026, 12, 16))

    assert len(rows) == 16
    assert [row["forecast"] for row in rows] == forecasts[1:9] + forecasts[1:9]
    assert [row["actual"] for row in rows] == actuals[1:9] + actuals[1:9]
