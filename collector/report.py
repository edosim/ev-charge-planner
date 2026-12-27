"""The weekly report: a Markdown summary of how forecast collection went, in three sections.

- Forecast collection: the snapshots of the last full week.
- Actuals and final forecasts: the week before that, which settle has finished with by then.
- Storage: the size of the database, and how much the last full week added.

Weeks run from Monday to Sunday, in UTC. The report only informs: it doesn't fail when data is
missing, because the health check does the alerting.
"""


import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Literal, LiteralString, TypeVar

import psycopg
from psycopg.rows import class_row
from pydantic import BaseModel, ConfigDict

from common import db_is_transient, with_retries
from summary import (
    HALF_HOUR,
    failure_summary,
    fmt_duration,
    fmt_moment,
    group_halfhours,
    ranges_as_markdown,
    retry_note,
    write_summary,
)

# --- Forecast collection report ---

COLLECT_REPORT_QUERY = """
WITH run_times AS (
  SELECT generate_series(
    %(start)s::timestamptz,
    %(end)s::timestamptz - INTERVAL '30 minutes',
    INTERVAL '30 minutes'
  ) AS fetch_bin
),
gaps AS (
  -- every snapshot, not just the week's: lag() needs the one before the week starts
  SELECT snapshot_id, fetched_at, triggered_by, slot_count,
         fetched_at - lag(fetched_at) OVER (ORDER BY fetched_at) AS gap
  FROM forecast_snapshot
),
half_hours AS (
    SELECT r.fetch_bin, g.fetched_at, g.triggered_by, g.slot_count, g.gap,
            -- The 96th slot starts 47 h 30 m after the half-hour in progress
            r.fetch_bin + INTERVAL '47 hours 30 minutes' - (
              SELECT max(v.slot_start) FROM forecast_value v WHERE v.snapshot_id = g.snapshot_id
            ) AS ended_early_by
    FROM run_times r
    LEFT JOIN gaps g ON r.fetch_bin = date_bin('30 minutes', g.fetched_at, TIMESTAMPTZ '2000-01-01 00:00:00+00')
)

SELECT
  (fetch_bin AT TIME ZONE 'UTC')::date AS day,
  COUNT(fetched_at) AS snapshots,
  -- gap
  MAX(gap) AS biggest_gap,
  -- half-hours w/out snapshots
  COUNT(*) - COUNT(fetched_at) AS count_missing_half_hours,
  COALESCE(ARRAY_AGG(fetch_bin ORDER BY fetch_bin) FILTER (WHERE fetched_at IS NULL), '{}') AS missing_half_hours,

  -- trigger
  COUNT(*) FILTER (WHERE triggered_by = 'manual') AS manual,
  COUNT(*) FILTER (WHERE triggered_by = 'schedule') AS schedule,
  COUNT(*) FILTER (WHERE triggered_by = 'cron-job.org') AS cron_job,
  -- completeness
  COUNT(*) FILTER (WHERE slot_count >= 96) AS complete,
  COUNT(*) FILTER (WHERE slot_count BETWEEN 84 AND 95) AS ended_early,
  COUNT(*) FILTER (WHERE slot_count BETWEEN 1 AND 83) AS ended_too_early,
  COUNT(*) FILTER (WHERE slot_count = 0) AS with_no_slots,
  -- max early ending
  MAX(ended_early_by) AS longest_early_ending
FROM half_hours
GROUP BY day
ORDER BY day;
"""

WEEKDAYS_SHORT = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

COLLECT_LABELS = {
    "snapshots": None,
    "count_missing_half_hours": "Half-hours without a snapshot",
    "biggest_gap": None,
    "manual": "Started by hand",
    "schedule": "Started by GitHub's schedule",
    "cron_job": "Started by cron-job.org",
    "complete": "Complete (96+ forecasts)",
    "ended_early": "Ended early (84–95)",
    "ended_too_early": "Ended too early (1–83)",
    "with_no_slots": "Empty",
    "longest_early_ending": None,
}


class CollectReport(BaseModel):
    """One row of COLLECT_REPORT_QUERY"""

    model_config = ConfigDict(frozen=True)

    day: date
    snapshots: int                          # number of recorded snapshots
    biggest_gap: timedelta | None           # largest gap between two snapshots
    count_missing_half_hours: int           # number of half-hours without a snapshot
    missing_half_hours: list[datetime]      # half-hours without snapshot
    manual: int                             # number of triggered_by manual
    schedule: int                           # number of triggered_by gh schedule
    cron_job: int                           # number of triggered_by cron-job.org

    complete: int                           # number of snapshots with 96+ slots
    ended_early: int                        # number of snapshots with 84-95 slots
    ended_too_early: int                    # number of snapshots with 1-83 slots
    with_no_slots: int                      # number of snapshots with 0 slots
    longest_early_ending: timedelta | None  # largest difference between expected and actual ending time


# --- Settling actuals (the week before last, so all of it is settled)
SETTLE_REPORT_QUERY = """
WITH slot_times AS (
  SELECT generate_series(
    %(start)s::timestamptz,
    %(end)s::timestamptz - INTERVAL '30 minutes',
    INTERVAL '30 minutes'
  ) AS slot_start
),
revisions AS (
  SELECT slot_start,
         COUNT(*) - 1 AS revision_count,
         MAX(fetched_at) - slot_start AS time_to_last_revision,
         MAX(actual) - MIN(actual) AS change
  FROM settled_slot
  GROUP BY slot_start
  HAVING COUNT(*) > 1 -- more than one version
)
SELECT
  (t.slot_start AT TIME ZONE 'UTC')::date AS day,
  COUNT(s.actual) AS actuals,
  COUNT(s.final_forecast) AS forecasts,
  COALESCE(ARRAY_AGG(t.slot_start ORDER BY t.slot_start) FILTER
    (WHERE s.slot_start IS NULL), '{}') AS missing_actuals,
  COALESCE(ARRAY_AGG(t.slot_start ORDER BY t.slot_start) FILTER
    (WHERE s.slot_start IS NOT NULL AND s.final_forecast IS NULL), '{}') AS missing_forecasts,
  COUNT(r.slot_start) AS revised_slots,
  COALESCE(SUM(r.revision_count), 0) AS revisions,
  MAX(r.time_to_last_revision) AS longest_to_last_revision,
  COALESCE(MAX(r.change), 0) AS biggest_change
FROM slot_times t
LEFT JOIN settled_latest s ON t.slot_start = s.slot_start
LEFT JOIN revisions r ON t.slot_start = r.slot_start
GROUP BY day
ORDER BY day;
"""


class SettleReport(BaseModel):
    """One row of SETTLE_REPORT_QUERY"""

    model_config = ConfigDict(frozen=True)

    day: date
    actuals: int                          # number of slots with an actual value (max 48)
    forecasts: int                        # number of slots with a forecast value (max 48)
    missing_actuals: list[datetime]       # slot times without an actual
    missing_forecasts: list[datetime]     # slot times with an actual but no forecast

    revised_slots: int                    # number of slots that were revised at least once
    revisions: int                        # number of times a slot was revised

    longest_to_last_revision: timedelta | None  # longest time from a slot's start to settle finding its last revision
    biggest_change: int                         # largest difference between a slot's highest and lowest actual


SETTLE_LABELS = {
    "actuals": "Half-hours with an actual",
    "forecasts": "Half-hours with a final forecast",
    "revised_slots": "Half-hours revised",
    "revisions": None,
    "longest_to_last_revision": "Longest time to last revision",
    "biggest_change": "Biggest change in an actual (gCO₂/kWh)",
}


# --- Storage estimate ---
STORAGE_REPORT_QUERY = """
WITH added AS (
  SELECT 'forecast_snapshot' AS table_name,
         COUNT(*) AS total_rows,
         COUNT(*) FILTER (WHERE fetched_at >= %(start)s::timestamptz
                            AND fetched_at < %(end)s::timestamptz) AS week_rows
  FROM forecast_snapshot
  UNION ALL
  SELECT 'forecast_raw',    -- one row per snapshot
         COUNT(*),
         COUNT(*) FILTER (WHERE fetched_at >= %(start)s::timestamptz
                            AND fetched_at < %(end)s::timestamptz)
  FROM forecast_snapshot
  UNION ALL
  SELECT 'forecast_value',  -- slot_count rows per snapshot
         COALESCE(SUM(slot_count), 0),
         COALESCE(SUM(slot_count) FILTER (WHERE fetched_at >= %(start)s::timestamptz
                                            AND fetched_at < %(end)s::timestamptz), 0)
  FROM forecast_snapshot
  UNION ALL
  SELECT 'settled_slot',
         COUNT(*),
         COUNT(*) FILTER (WHERE fetched_at >= %(start)s::timestamptz
                            AND fetched_at < %(end)s::timestamptz)
  FROM settled_slot
)
SELECT
  c.relname AS table_name,
  a.total_rows,
  a.week_rows,
  pg_total_relation_size(c.oid) AS total_bytes,
  -- the week's share of the table's size
  pg_total_relation_size(c.oid) * a.week_rows / NULLIF(a.total_rows, 0) AS week_bytes
FROM pg_class c
LEFT JOIN added a ON a.table_name = c.relname
WHERE c.relkind = 'r'
  AND c.relnamespace = 'public'::regnamespace
  AND c.relname <> 'schema_migrations'  -- small and only grows with a migration
ORDER BY total_bytes DESC;
"""

STORAGE_TOTAL_QUERY = """
SELECT pg_database_size(current_database()) AS database_bytes;
"""

class StorageReport(BaseModel):
    """One row of STORAGE_REPORT_QUERY"""

    model_config = ConfigDict(frozen=True)

    table_name: str                 # name of table
    total_rows: int | None          # total number of rows
    week_rows: int | None           # number of rows in time period
    total_bytes: int                # bytes of whole table
    week_bytes: int | None          # estimated size gain of table


# --- Report ---
# Rows whose first column is the week's maximum; every other row is added up.
MAX_FIELDS = {"biggest_gap", "longest_early_ending", "longest_to_last_revision", "biggest_change"}


def table_head(dates: list[date], item: str = 'Item', total: str = 'Total') -> str:
    """Creates the table header in markdown. `item` and `total` are the labels
    of the first two columns. The rest are weekdays, e.g., 'Mon'."""
    return (f"| {' | '.join([item, total, *[WEEKDAYS_SHORT[d.weekday()] for d in dates]])} |\n"
            f"| -- |{' --: |' * (len(dates) + 1)}")


def fmt_value(value: str | int | timedelta | None) -> str:
    """One cell of the table."""
    if value is None:
        return "N/A"
    if isinstance(value, timedelta):
        return fmt_duration(value)
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


def report_to_line(rows: list[CollectReport] | list[SettleReport], field: str, label: str | None = None) -> str:
    """One row of the table: the label, the week's total (or maximum, for MAX_FIELDS), and each day's value.

    Assumes rows are in chronological order."""
    if label is None:
        label = field.replace("_", " ").capitalize()
    values = [getattr(row, field) for row in rows]
    known = [v for v in values if v is not None]
    if not known:
        total = None
    elif field in MAX_FIELDS:
        total = max(known)
    else:
        total = sum(known)
    return f"| {' | '.join([label, *[fmt_value(v) for v in [total, *values]]])} |"


def collect_report_summary(rows: list[CollectReport]) -> str:
    """The snapshot collection section of the report.
    """
    missing = sum(r.count_missing_half_hours for r in rows)
    lines = [f"## Forecast collection, {rows[0].day:%d %b} to {rows[-1].day:%d %b}", "",
             f"**{missing} of {48 * len(rows)} half-hours without a snapshot.**", ""]

    lines += [table_head([r.day for r in rows], total="Total/Max")]

    for k, v in COLLECT_LABELS.items():
        lines += [report_to_line(rows, k, v)]

    missing_half_hours = []
    for row in rows:
        missing_half_hours += row.missing_half_hours
    if missing_half_hours:
        lines += ["", "Half-hours without a snapshot:", "",
                  ranges_as_markdown(group_halfhours(missing_half_hours))]
    return "\n".join(lines)


def settle_report_summary(rows: list[SettleReport]) -> str:
    """The actuals and final forecasts section of the report."""
    actuals = sum(r.actuals for r in rows)
    revised = sum(r.revised_slots for r in rows)
    biggest_change = max(r.biggest_change for r in rows)
    revised_text = f"{revised} were revised by at most {biggest_change} gCO₂/kWh" if revised else "none were revised"
    lines = [f"## Actuals and final forecasts, {rows[0].day:%d %b} to {rows[-1].day:%d %b}", "",
             f"**{actuals} of {48 * len(rows)} half-hours have an actual; {revised_text}.**", ""]

    lines += [table_head([r.day for r in rows], total="Total/Max")]

    for k, v in SETTLE_LABELS.items():
        lines += [report_to_line(rows, k, v)]

    missing_actuals = []
    for row in rows:
        missing_actuals += row.missing_actuals
    if missing_actuals:
        lines += ["", "Half-hours without an actual value:", "",
            ranges_as_markdown(group_halfhours(missing_actuals))]

    missing_forecasts = []
    for row in rows:
        missing_forecasts += row.missing_forecasts
    if missing_forecasts:
        lines += ["", "Half-hours with an actual value but no forecast value:", "",
            ranges_as_markdown(group_halfhours(missing_forecasts)),]

    return "\n".join(lines)


STORAGE_UNIT_FACTORS = {
    "k": 1e-3,
    "M": 1e-6,
    "G": 1e-9,
}


def fmt_storage(size: int | None, unit: Literal["k", "M", "G"], precision: int = 0) -> str:
    """Format bytes into `unit`B."""
    if size is None:
        return "N/A"
    return f"{size * STORAGE_UNIT_FACTORS[unit]:,.{precision}f}"


def storage_report_summary(total_storage: int, rows: list[StorageReport], dates: tuple[datetime, datetime]) -> str:
    """The storage section of the report."""
    table = ["| Table | Total rows | Rows this week | Total size / kB | Size this week / kB |",
             f"| -- |{' --: |' * 4}"]

    totals = [0] * 4
    for row in rows:
        values = [getattr(row, field) for field in StorageReport.model_fields]
        counts = values[:3]
        size = values[3:]
        table += [
            f"| {' | '.join([fmt_value(v) for v in counts] + [fmt_storage(v, 'k') for v in size])} |",
        ]

        totals = [t + v if v is not None else t for t, v in zip(totals, values[1:], strict=True)]

    table += [
        f"| Total | {' | '.join([fmt_value(v) for v in totals[:2]] + [fmt_storage(v, 'k') for v in totals[2:]])} |"
    ]

    weekly_storage = totals[-1]
    in_a_year = total_storage + weekly_storage * 52
    lines = [f"## Storage, {dates[0]:%d %b} to {dates[-1] - HALF_HOUR:%d %b}", "",
             f"**{fmt_storage(total_storage, 'M', 2)} MB of 1 GB used ({total_storage / 1e9:.1%}).** "
             f"At this week's rate, {fmt_storage(in_a_year, 'M', 2)} MB in a year.", ""]
    return "\n".join(lines + table)


Row = TypeVar("Row", bound=BaseModel)


def read_rows(
    conn: psycopg.Connection, query: LiteralString, model: type[Row], start: datetime, end: datetime
) -> list[Row]:
    """Run one of the report's queries for `start` up to, but not including, `end`."""
    with conn.cursor(row_factory=class_row(model)) as cur:
        return cur.execute(query, {"start": start, "end": end}).fetchall()


def report(
    database_url: str,
    *,
    now: datetime | None = None,
    sleep: Callable[[float], None] = time.sleep
) -> int:
    """Write the weekly report for the last full week before `now`. Returns the exit code.

    The actuals section covers the week before that one."""

    checked_at = now or datetime.now(UTC)
    week_end = (checked_at - timedelta(days=checked_at.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = settle_end = week_end - timedelta(days=7)
    settle_start = settle_end - timedelta(days=7)

    def read() -> tuple[list[CollectReport], list[SettleReport], list[StorageReport], int]:
        with psycopg.connect(database_url, autocommit=True, connect_timeout=15) as conn:
            collected = read_rows(conn, COLLECT_REPORT_QUERY, CollectReport, week_start, week_end)
            settled = read_rows(conn, SETTLE_REPORT_QUERY, SettleReport, settle_start, settle_end)
            storage = read_rows(conn, STORAGE_REPORT_QUERY, StorageReport, week_start, week_end)
            total = conn.execute(STORAGE_TOTAL_QUERY).fetchone()
        assert total is not None  # this query always returns one row
        return collected, settled, storage, total[0]

    run = f"Checked {fmt_moment(checked_at)}."
    retried: list[str] = []

    with failure_summary("Weekly report not completed", run, "The database read"):
        collected, settled, storage, total = with_retries(
            read, db_is_transient, "Database read", sleep, retried
        )

    lines = ["# Weekly report", "", run, ""]
    lines += [
        collect_report_summary(collected),
        "\n",
        settle_report_summary(settled),
        "\n",
        storage_report_summary(total, storage, (week_start, week_end))
    ]
    markdown = "\n".join(lines) + retry_note(retried)
    print(markdown)
    write_summary(markdown)
    return 0
