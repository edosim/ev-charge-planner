"""The health check: measure how up to date the stored data is, and fail the run if it falls behind."""

import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

import psycopg
from psycopg.rows import class_row
from pydantic import BaseModel, ConfigDict

from common import db_is_transient, with_retries
from summary import (
    failure_summary,
    fmt_duration,
    fmt_moment,
    group_halfhours,
    ranges_as_markdown,
    retry_note,
    write_summary,
)

MIN_SNAPSHOTS_24H = 44                    # of 48 expected: up to 4 missed runs a day
MAX_GAP = timedelta(minutes=75)           # one missed run gives ~60 min; two in a row ~90
MAX_ACTUAL_AGE = timedelta(hours=30)      # settle runs daily, so the newest actual is < ~25 h old
MIN_LOOKAHEAD = timedelta(hours=42)       # of 48; responses normally reach at least 45 h

HEALTH_QUERY = """
WITH recent AS (
    SELECT fetched_at, slot_count,
           fetched_at - lag(fetched_at) OVER (ORDER BY fetched_at) AS gap
    FROM forecast_snapshot
    WHERE fetched_at >  %(now)s - interval '24 hours'
      AND fetched_at <= %(now)s
),
newest_snapshot AS (
    SELECT snapshot_id, fetched_at
    FROM forecast_snapshot
    WHERE fetched_at <= %(now)s
    ORDER BY fetched_at DESC, snapshot_id DESC
    LIMIT 1
),
settled AS (
    SELECT max(slot_start) AS newest FROM settled_latest
)
SELECT
    count(*)                                        AS snapshots,
    max(gap)                                        AS biggest_gap,
    %(now)s - max(fetched_at)                       AS since_last,
    count(*) FILTER (WHERE slot_count = 0)          AS unusable,
    (SELECT max(v.slot_start) + interval '30 minutes' - max(n.fetched_at)
     FROM newest_snapshot n
     JOIN forecast_value v USING (snapshot_id))     AS lookahead,
    %(now)s - (SELECT newest FROM settled)          AS newest_actual_age,
    ARRAY(
        SELECT g.slot_start
        FROM generate_series(
                 date_bin('30 minutes', %(now)s - interval '7 days', timestamptz '2000-01-01Z'),
                 (SELECT newest FROM settled),
                 interval '30 minutes'
             ) AS g(slot_start)
        LEFT JOIN settled_latest s USING (slot_start)
        WHERE s.slot_start IS NULL
    )                                               AS missing_actuals
FROM recent
"""

class Health(BaseModel):
    """One row of HEALTH_QUERY; field names match the query's column names."""

    model_config = ConfigDict(frozen=True)

    snapshots: int                          # snapshots in the last 24 hours
    biggest_gap: timedelta | None           # longest wait between two of them
    since_last: timedelta | None            # time since the newest snapshot
    unusable: int                           # snapshots stored raw only (slot_count = 0)
    lookahead: timedelta | None             # how far ahead the newest snapshot's forecast reached
    newest_actual_age: timedelta | None     # time since the newest settled half-hour
    missing_actuals: list[datetime]         # half-hours without an actual, last 7 days


class Check(NamedTuple):
    """One rule of the health check, and one row of the summary table."""

    name: str
    value: str
    limit: str
    message: str                 # what's wrong, or "" if nothing is
    warning_only: bool = False   # report it, but don't fail the run

    @property
    def result(self) -> str:
        if not self.message:
            return "✅"
        return "⚠️" if self.warning_only else "❌"


def evaluate(h: Health) -> list[Check]:
    """Compare each measurement with its constraint."""
    count = ""
    if h.snapshots < MIN_SNAPSHOTS_24H:
        count = f"Only {h.snapshots} snapshots in the last 24 hours (expected at least {MIN_SNAPSHOTS_24H})."

    gap = ""
    if h.biggest_gap is None:
        gap = "Fewer than two snapshots in the last 24 hours, so there is no gap to measure."
    elif h.biggest_gap > MAX_GAP:
        gap = f"A gap of {fmt_duration(h.biggest_gap)} between snapshots (limit {fmt_duration(MAX_GAP)})."

    waited = ""
    if h.since_last is None:
        waited = f"No snapshot for over 24 hours (limit {fmt_duration(MAX_GAP)})."
    elif h.since_last > MAX_GAP:
        waited = f"No snapshot for {fmt_duration(h.since_last)} (limit {fmt_duration(MAX_GAP)})."

    unusable = ""
    if h.unusable:
        unusable = f"{h.unusable} snapshot(s) in the last 24 hours had no usable forecast (raw body only)."

    lookahead = ""
    if h.lookahead is None:
        lookahead = "The newest snapshot has no forecast."
    elif h.lookahead < MIN_LOOKAHEAD:
        lookahead = (
            f"The newest forecast reached only {fmt_duration(h.lookahead)} ahead "
            f"(limit {fmt_duration(MIN_LOOKAHEAD)}): NESO may have stopped updating it."
        )

    actual = ""
    if h.newest_actual_age is None:
        actual = "No actuals are stored: settle may not be running."
    elif h.newest_actual_age > MAX_ACTUAL_AGE:
        actual = (
            f"Newest actual is {fmt_duration(h.newest_actual_age)} old (limit {fmt_duration(MAX_ACTUAL_AGE)}): "
            "settle may not be running."
        )

    missing = ""
    if h.missing_actuals:
        missing = f"{len(h.missing_actuals)} half-hour(s) in the last 7 days have no actual value."

    return [
        Check("Snapshots, last 24 h", str(h.snapshots), f"at least {MIN_SNAPSHOTS_24H}", count),
        Check("Biggest gap between snapshots", fmt_duration(h.biggest_gap), f"at most {fmt_duration(MAX_GAP)}", gap),
        Check("Time since the last snapshot", fmt_duration(h.since_last), f"at most {fmt_duration(MAX_GAP)}", waited),
        Check("Unusable snapshots, last 24 h", str(h.unusable), "0", unusable),
        Check("How far ahead the newest forecast reached", fmt_duration(h.lookahead),
              f"at least {fmt_duration(MIN_LOOKAHEAD)}", lookahead),
        Check("Age of the newest actual", fmt_duration(h.newest_actual_age),
              f"at most {fmt_duration(MAX_ACTUAL_AGE)}", actual),
        Check("Half-hours without an actual, last 7 days", str(len(h.missing_actuals)), "0", missing,
              warning_only=True),
    ]


def health_summary(run: str, checks: list[Check], missing_actuals: list[datetime]) -> str:
    """The run page for a health check: what's wrong, then every check in a table."""
    problems = [c.message for c in checks if c.result == "❌"]
    warnings = [c.message for c in checks if c.result == "⚠️"]
    if problems:
        heading = "## ❌ Collection needs attention"
    elif warnings:
        heading = "## ⚠️ Collection is on track, with warnings"
    else:
        heading = "## ✅ Collection is on track"

    lines = [heading, "", run, ""]
    if problems or warnings:
        lines += [f"- {message}" for message in problems + warnings] + [""]
    lines += ["| Check | Value | Limit | Result |", "|---|---|---|---|"]
    lines += [f"| {c.name} | {c.value} | {c.limit} | {c.result} |" for c in checks]
    if missing_actuals:
        lines += ["", "Half-hours without an actual:", "", ranges_as_markdown(group_halfhours(missing_actuals))]
    return "\n".join(lines)


def health(
    database_url: str,
    *,
    now: datetime | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Check that collection is on track. Returns the exit code."""
    checked_at = now or datetime.now(UTC)

    def read() -> Health:
        with psycopg.connect(database_url, autocommit=True, connect_timeout=15) as conn:
            # class_row builds a Health from each row, passing the columns by name.
            with conn.cursor(row_factory=class_row(Health)) as cur:
                h = cur.execute(HEALTH_QUERY, {"now": checked_at}).fetchone()
        assert h is not None  # an aggregate query always returns one row
        return h

    run = f"Checked {fmt_moment(checked_at)}."
    retried: list[str] = []

    with failure_summary("Health check not completed", run, "The database read"):
        h = with_retries(read, db_is_transient, "Database read", sleep, retried)

    print(
        f"Last 24 h: {h.snapshots} snapshots, biggest gap {fmt_duration(h.biggest_gap)}, "
        f"last one {fmt_duration(h.since_last)} ago, {h.unusable} unusable. "
        f"Newest forecast reached {fmt_duration(h.lookahead)} ahead. "
        f"Newest actual {fmt_duration(h.newest_actual_age)} old; "
        f"{len(h.missing_actuals)} half-hour(s) without an actual in 7 days."
    )
    checks = evaluate(h)
    for c in checks:
        if c.result == "⚠️":
            print(f"Warning: {c.message}", file=sys.stderr)
        elif c.result == "❌":
            print(f"Problem: {c.message}", file=sys.stderr)

    write_summary(health_summary(run, checks, h.missing_actuals) + retry_note(retried))
    return 1 if any(c.result == "❌" for c in checks) else 0
