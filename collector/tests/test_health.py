"""Tests for health.py: the rules (`evaluate`, no database), and full checks against a
filled database, written as `collector` and read as `analyst` (local Postgres needed,
see conftest.py).
"""

from datetime import datetime, timedelta, timezone

import psycopg
from pydantic import ValidationError
import pytest

import forecast
import health
import settle
from schemas import ForecastResponse
from helpers import slot


HEALTH_NOW = datetime(2026, 12, 16, 4, 47, tzinfo=timezone.utc)
GOOD = health.Health(
    snapshots=48,
    biggest_gap=timedelta(minutes=31),
    since_last=timedelta(minutes=10),
    unusable=0,
    newest_actual_age=timedelta(hours=2),
    missing_actuals=0,
)


def test_healthy_metrics_give_no_problems():
    assert health.evaluate(GOOD) == ([], [])


@pytest.mark.parametrize(("duration", "text"), [
    (timedelta(minutes=31), "31 min"),
    (timedelta(hours=2, minutes=57, seconds=31.37), "2 h 58 min"),
    (timedelta(hours=30), "30 h 00 min"),
    (None, "none"),
])
def test_durations_are_printed_nicely(duration, text):
    assert health.fmt(duration) == text


@pytest.mark.parametrize(("change", "words"), [
    ({"snapshots": 40}, "Only 40 snapshots"),
    ({"biggest_gap": timedelta(minutes=95)}, "A gap of"),
    ({"since_last": timedelta(hours=2)}, "No snapshot for"),
    ({"since_last": None, "snapshots": 0}, "No snapshot for over 24 hours"),
    ({"unusable": 1}, "failed validation"),
    ({"newest_actual_age": timedelta(hours=31)}, "settle may not be running"),
    ({"newest_actual_age": None}, "No actuals are stored"),
])
def test_each_problem_is_reported(change, words):
    problems, _ = health.evaluate(GOOD.model_copy(update=change))
    assert any(words in p for p in problems)


def test_missing_actuals_are_only_a_warning():
    problems, warnings = health.evaluate(GOOD.model_copy(update={"missing_actuals": 3}))
    assert problems == []
    assert warnings == ["3 half-hour(s) in the last 7 days have no actual value."]


def test_health_rejects_impossible_values():
    with pytest.raises(ValidationError):
        health.Health(**{**GOOD.model_dump(), "snapshots": "lots"})


def fill(collector_url, run_times, settled_until, missing_actual=None):
    """Store one snapshot per run time, and actuals for the 7 days up to `settled_until`.

    `missing_actual`: a half-hour to leave out of the actuals.
    """
    with psycopg.connect(collector_url, autocommit=True) as conn:
        for t in run_times:
            start = t.replace(minute=0 if t.minute < 30 else 30, second=0, microsecond=0)
            body = {"data": [slot(start, 100)]}
            slots = ForecastResponse.model_validate(body).data
            forecast.store_snapshot(conn, t, body, slots, runner="test", triggered_by="manual")
        half_hours = sorted(settled_until - timedelta(minutes=30 * i) for i in range(7 * 48))
        settled = [ForecastResponse.model_validate({"data": [slot(t, 100, 90)]}).data[0]
                   for t in half_hours if t != missing_actual]
        settle.store_settled(conn, settled_until, settled)


def every_half_hour(until, hours=24):
    """Run times at :07 and :37 for the `hours` before `until`."""
    last = until.replace(minute=37 if until.minute >= 37 else 7, second=0, microsecond=0)
    return [last - timedelta(minutes=30 * i) for i in range(hours * 2)]


def test_health_passes_on_a_normal_day(collector_url, analyst_url, capsys):
    fill(collector_url, every_half_hour(HEALTH_NOW), settled_until=datetime(2026, 12, 16, 3, 0, tzinfo=timezone.utc))
    assert health.health(analyst_url, now=HEALTH_NOW) == 0
    out = capsys.readouterr()
    assert "48 snapshots" in out.out
    assert out.err == ""


def test_health_fails_when_runs_are_missing(collector_url, analyst_url, capsys):
    runs = [t for t in every_half_hour(HEALTH_NOW) if not (12 <= t.hour < 14)]   # 4 runs missing
    fill(collector_url, runs, settled_until=datetime(2026, 12, 16, 3, 0, tzinfo=timezone.utc))
    assert health.health(analyst_url, now=HEALTH_NOW) == 1
    err = capsys.readouterr().err
    assert "A gap of" in err


def test_health_fails_when_settle_has_stopped(collector_url, analyst_url, capsys):
    fill(collector_url, every_half_hour(HEALTH_NOW), settled_until=datetime(2026, 12, 14, 3, 0, tzinfo=timezone.utc))
    assert health.health(analyst_url, now=HEALTH_NOW) == 1
    assert "settle may not be running" in capsys.readouterr().err


def test_health_warns_about_missing_actuals_without_failing(collector_url, analyst_url, capsys):
    hole = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    fill(collector_url, every_half_hour(HEALTH_NOW),
         settled_until=datetime(2026, 12, 16, 3, 0, tzinfo=timezone.utc), missing_actual=hole)
    assert health.health(analyst_url, now=HEALTH_NOW) == 0
    assert "Warning: 1 half-hour(s) in the last 7 days have no actual value." in capsys.readouterr().err
