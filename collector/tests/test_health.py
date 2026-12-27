"""Tests for health.py: the rules (`evaluate`, no database), full checks against a
filled database, written as `collector` and read as `analyst`, and the summary file.


Tests that use `collector_url` and `analyst_url` need the local Postgres (see conftest.py) and are skipped without it.

"""

from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from pydantic import ValidationError

import forecast
import health
import settle
from helpers import HALF_HOUR, SLOT_0, generate_slots, slot
from schemas import ForecastResponse

HEALTH_NOW = datetime(2026, 12, 16, 4, 47, tzinfo=UTC)
GOOD = health.Health(
    snapshots=48,
    biggest_gap=timedelta(minutes=31),
    since_last=timedelta(minutes=10),
    unusable=0,
    lookahead=timedelta(hours=47, minutes=53),
    newest_actual_age=timedelta(hours=2),
    missing_actuals=[],
)
RUN = "Checked HEALTH_NOW."


def test_healthy_metrics_give_no_problems():
    assert [c.result for c in health.evaluate(GOOD)] == ["✅"] * 7


@pytest.mark.parametrize(
    ("change", "words"),
    [
        ({"snapshots": 40}, "Only 40 snapshots"),
        ({"biggest_gap": timedelta(minutes=95)}, "A gap of"),
        ({"biggest_gap": None}, "Fewer than two snapshots in the last 24 hours"),
        ({"since_last": timedelta(hours=2)}, "No snapshot for"),
        ({"since_last": None, "snapshots": 0}, "No snapshot for over 24 hours"),
        ({"unusable": 1}, "had no usable forecast"),
        ({"lookahead": timedelta(hours=37)}, "The newest forecast reached only"),
        ({"lookahead": None}, "The newest snapshot has no forecast"),
        ({"newest_actual_age": timedelta(hours=31)}, "settle may not be running"),
        ({"newest_actual_age": None}, "No actuals are stored"),
    ],
)
def test_each_problem_is_reported(change, words):
    checks = health.evaluate(GOOD.model_copy(update=change))
    assert any(words in c.message for c in checks if c.result == "❌")


def test_missing_actuals_are_only_a_warning():
    missing_actuals = [datetime(2026, 12, 20, 18, 0, tzinfo=UTC) + HALF_HOUR * i for i in range(3)]
    checks = health.evaluate(GOOD.model_copy(update={"missing_actuals": missing_actuals}))

    assert [c.result for c in checks] == ["✅"] * 6 + ["⚠️"]
    assert checks[-1].message == "3 half-hour(s) in the last 7 days have no actual value."


def test_health_rejects_impossible_values():
    with pytest.raises(ValidationError):
        health.Health(**{**GOOD.model_dump(), "snapshots": "lots"})


def fill(collector_url, run_times, settled_until, slot_count=96, missing_actual=None):
    """Store one snapshot per run time with `slot_count` slots,
    and actuals for the 7 days up to `settled_until`.

    `missing_actual`: a half-hour to leave out of the actuals.
    """
    with psycopg.connect(collector_url, autocommit=True) as conn:
        for t in run_times:
            start = t.replace(minute=0 if t.minute < 30 else 30, second=0, microsecond=0)
            body = {"data": generate_slots(start, slot_count)}
            slots = ForecastResponse.model_validate(body).data
            forecast.store_snapshot(conn, t, body, slots, runner="test", triggered_by="manual")
        half_hours = sorted(settled_until - timedelta(minutes=30 * i) for i in range(7 * 48))
        settled = [
            ForecastResponse.model_validate({"data": [slot(t, 100, 90)]}).data[0]
            for t in half_hours
            if t != missing_actual
        ]
        settle.store_settled(conn, settled_until, settled)


def every_half_hour(until, hours=24):
    """Run times at :07 and :37 for the `hours` before `until`."""
    last = until.replace(minute=37 if until.minute >= 37 else 7, second=0, microsecond=0)
    return [last - timedelta(minutes=30 * i) for i in range(hours * 2)]


def test_health_passes_on_a_normal_day(collector_url, analyst_url, capsys):
    fill(collector_url, every_half_hour(HEALTH_NOW), settled_until=datetime(2026, 12, 16, 3, 0, tzinfo=UTC))
    assert health.health(analyst_url, now=HEALTH_NOW) == 0
    out = capsys.readouterr()
    assert "48 snapshots" in out.out
    assert out.err == ""


def test_health_fails_when_runs_are_missing(collector_url, analyst_url, capsys):
    runs = [t for t in every_half_hour(HEALTH_NOW) if not (12 <= t.hour < 14)]  # 4 runs missing
    fill(collector_url, runs, settled_until=datetime(2026, 12, 16, 3, 0, tzinfo=UTC))
    assert health.health(analyst_url, now=HEALTH_NOW) == 1
    err = capsys.readouterr().err
    assert "A gap of" in err


def test_health_fails_when_settle_has_stopped(collector_url, analyst_url, capsys):
    fill(collector_url, every_half_hour(HEALTH_NOW), settled_until=datetime(2026, 12, 14, 3, 0, tzinfo=UTC))
    assert health.health(analyst_url, now=HEALTH_NOW) == 1
    assert "settle may not be running" in capsys.readouterr().err


def test_health_warns_about_missing_actuals_without_failing(collector_url, analyst_url, capsys):
    hole = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    fill(
        collector_url,
        every_half_hour(HEALTH_NOW),
        settled_until=datetime(2026, 12, 16, 3, 0, tzinfo=UTC),
        missing_actual=hole,
    )
    assert health.health(analyst_url, now=HEALTH_NOW) == 0
    assert "Warning: 1 half-hour(s) in the last 7 days have no actual value." in capsys.readouterr().err


@pytest.mark.parametrize(
    ("slot_count", "message"),
    [(0, "The newest snapshot has no forecast."), (75, "reached only 37 h 23 min ahead (limit 42 h 00 min)")],
)
def test_only_newest_snapshot_is_not_complete(collector_url, analyst_url, capsys, slot_count, message):
    newest, *earlier = every_half_hour(HEALTH_NOW)
    settled_until = datetime(2026, 12, 16, 3, 0, tzinfo=UTC)
    fill(collector_url, earlier, settled_until)
    fill(collector_url, [newest], settled_until, slot_count=slot_count)

    assert health.health(analyst_url, now=HEALTH_NOW) == 1
    assert message in capsys.readouterr().err


def test_healthy_day_summary():
    lines = health.health_summary(RUN, health.evaluate(GOOD), []).splitlines()

    assert lines[0] == "## ✅ Collection is on track"
    assert "| Check | Value | Limit | Result |" in lines
    assert "| Snapshots, last 24 h | 48 | at least 44 | ✅ |" in lines
    assert "| How far ahead the newest forecast reached | 47 h 53 min | at least 42 h 00 min | ✅ |" in lines
    # no bullet points (failure description)
    assert all("- " not in line for line in lines)


def test_unhealthy_day_shows_problem_first():
    checks = health.evaluate(GOOD.model_copy(update={"snapshots": 40, "missing_actuals": [SLOT_0]}))
    lines = health.health_summary(RUN, checks, [SLOT_0]).splitlines()

    assert lines[4].startswith("- Only 40 snapshots")
    assert lines[5].startswith("- 1 half-hour(s)")


def test_summary_shows_range_of_missing_actuals():
    missing_actuals = [datetime(2026, 12, 20, 23, 0, tzinfo=UTC) + HALF_HOUR * i for i in range(3)]
    checks = health.evaluate(GOOD.model_copy(update={"missing_actuals": missing_actuals}))

    lines = health.health_summary(RUN, checks, missing_actuals).splitlines()

    assert lines[0] == "## ⚠️ Collection is on track, with warnings"
    assert "- 3 half-hour(s) in the last 7 days have no actual value." in lines
    assert "Half-hours without an actual:" in lines
    assert "- 20 Dec 23:00 to 21 Dec 00:30 (3 half-hours)" in lines


@pytest.mark.parametrize(
    ("change", "row"),
    [
        ({"biggest_gap": None}, "| Biggest gap between snapshots | none | at most 1 h 15 min | ❌ |"),
        ({"since_last": None}, "| Time since the last snapshot | none | at most 1 h 15 min | ❌ |"),
        ({"lookahead": None}, "| How far ahead the newest forecast reached | none | at least 42 h 00 min | ❌ |"),
        ({"newest_actual_age": None}, "| Age of the newest actual | none | at most 30 h 00 min | ❌ |"),
    ],
)
def test_unmeasured_value_is_shown_as_none_and_fails(change, row):
    checks = health.evaluate(GOOD.model_copy(update=change))
    lines = health.health_summary(RUN, checks, []).splitlines()

    assert row in lines


def test_health_writes_summary_to_file(collector_url, analyst_url, tmp_path, monkeypatch):
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))

    fill(
        collector_url,
        every_half_hour(HEALTH_NOW),
        settled_until=datetime(2026, 12, 16, 3, 0, tzinfo=UTC),
        missing_actual=datetime(2026, 12, 15, 23, 30, tzinfo=UTC),
    )

    assert health.health(analyst_url, now=HEALTH_NOW, sleep=lambda s: None) == 0

    messages = [
        "## ⚠️ Collection is on track, with warnings",
        "Checked Wed 16 Dec 2026, 04:47 UTC.",
        "- 1 half-hour(s) in the last 7 days have no actual value.",
        "- 15 Dec 23:30 to 16 Dec 00:00 (1 half-hour)",
    ]

    for message in messages:
        assert message in path.read_text(encoding="utf-8")


def test_unreachable_database_summary(tmp_path, monkeypatch):
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))

    with pytest.raises(psycopg.OperationalError, match="invalid.invalid"):
        health.health("host=invalid.invalid", now=HEALTH_NOW, sleep=lambda s: None)

    text = path.read_text(encoding="utf-8")
    assert "❌ Health check not completed" in text
    assert "invalid.invalid" not in text


def test_summary_mentions_a_retry(collector_url, analyst_url, tmp_path, monkeypatch):
    fill(collector_url, every_half_hour(HEALTH_NOW), settled_until=datetime(2026, 12, 16, 3, 0, tzinfo=UTC))
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))

    real_connect = psycopg.connect
    calls = []

    def connect_on_second_try(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise psycopg.OperationalError("failed to resolve host 'db-host.invalid'")
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(psycopg, "connect", connect_on_second_try)

    assert health.health(analyst_url, now=HEALTH_NOW, sleep=lambda s: None) == 0
    text = path.read_text(encoding="utf-8")
    assert text.startswith("## ✅ Collection is on track")
    assert text.endswith("Retried once: Database read failed (OperationalError).\n")
