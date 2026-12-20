"""The health check: measure how up to date the stored data is, and fail the run if it falls behind."""

import sys
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import psycopg
from psycopg.rows import class_row
from pydantic import BaseModel, ConfigDict

from common import db_is_transient, with_retries
from summary import fmt_duration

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
    (SELECT count(*)
     FROM generate_series(
              date_bin('30 minutes', %(now)s - interval '7 days', timestamptz '2000-01-01Z'),
              (SELECT newest FROM settled),
              interval '30 minutes'
          ) AS g(slot_start)
     LEFT JOIN settled_latest s USING (slot_start)
     WHERE s.slot_start IS NULL)                    AS missing_actuals
FROM recent
"""

class Health(BaseModel):
    """One row of HEALTH_QUERY; field names match the query's column names."""

    model_config = ConfigDict(frozen=True)

    snapshots: int                          # snapshots in the last 24 hours
    biggest_gap: timedelta | None           # longest wait between two of them
    since_last: timedelta | None            # time since the newest snapshot
    unusable: int                           # snapshots stored raw only (slot_count = 0)
    lookahead: timedelta | None             # how far ahead the newest snapshot's forecast reaches
    newest_actual_age: timedelta | None     # time since the newest settled half-hour
    missing_actuals: int                    # half-hours without an actual, last 7 days


def evaluate(h: Health) -> tuple[list[str], list[str]]:
    """Split the findings into problems (the run fails) and warnings (reported only)."""
    problems: list[str] = []
    warnings: list[str] = []
    if h.snapshots < MIN_SNAPSHOTS_24H:
        problems.append(f"Only {h.snapshots} snapshots in the last 24 hours (expected at least {MIN_SNAPSHOTS_24H}).")
    if h.biggest_gap is not None and h.biggest_gap > MAX_GAP:
        problems.append(f"A gap of {fmt_duration(h.biggest_gap)} between snapshots (limit {fmt_duration(MAX_GAP)}).")
    if h.since_last is None or h.since_last > MAX_GAP:
        waited = fmt_duration(h.since_last) if h.since_last is not None else "over 24 hours"
        problems.append(f"No snapshot for {waited} (limit {fmt_duration(MAX_GAP)}).")
    if h.unusable:
        problems.append(f"{h.unusable} snapshot(s) in the last 24 hours had no usable forecast (raw body only).")
    if h.lookahead is None:
        problems.append("The newest snapshot has no forecast.")
    elif h.lookahead < MIN_LOOKAHEAD:
        problems.append(
            f"The newest forecast reached only {fmt_duration(h.lookahead)} ahead "
            f"(limit {fmt_duration(MIN_LOOKAHEAD)}): NESO may have stopped updating it."
        )
    if h.newest_actual_age is None:
        problems.append("No actuals are stored: settle may not be running.")
    elif h.newest_actual_age > MAX_ACTUAL_AGE:
        problems.append(
            f"Newest actual is {fmt_duration(h.newest_actual_age)} old (limit {fmt_duration(MAX_ACTUAL_AGE)}): "
            "settle may not be running."
        )
    if h.missing_actuals:
        warnings.append(f"{h.missing_actuals} half-hour(s) in the last 7 days have no actual value.")
    return problems, warnings


def health(
    database_url: str,
    *,
    now: datetime | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Check that collection is on track. Returns the exit code."""
    checked_at = now or datetime.now(timezone.utc)

    def read() -> Health:
        with psycopg.connect(database_url, autocommit=True, connect_timeout=15) as conn:
            # class_row builds a Health from each row, passing the columns by name.
            with conn.cursor(row_factory=class_row(Health)) as cur:
                h = cur.execute(HEALTH_QUERY, {"now": checked_at}).fetchone()
        assert h is not None  # an aggregate query always returns one row
        return h

    h = with_retries(read, db_is_transient, "Database read", sleep)
    print(
        f"Last 24 h: {h.snapshots} snapshots, biggest gap {fmt_duration(h.biggest_gap)}, "
        f"last one {fmt_duration(h.since_last)} ago, {h.unusable} unusable. "
        f"Newest forecast reached {fmt_duration(h.lookahead)} ahead. "
        f"Newest actual {fmt_duration(h.newest_actual_age)} old; "
        f"{h.missing_actuals} half-hour(s) without an actual in 7 days."
    )
    problems, warnings = evaluate(h)
    for warning in warnings:
        print(f"Warning: {warning}", file=sys.stderr)
    for problem in problems:
        print(f"Problem: {problem}", file=sys.stderr)
    return 1 if problems else 0
