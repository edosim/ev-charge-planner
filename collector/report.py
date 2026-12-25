"""The weekly report: a Markdown summary of the last week's forecast collection, and of the
actuals and final forecasts of the week before last, which settle has finished with by then.
"""

from datetime import date, datetime, timedelta

from pydantic import BaseModel, ConfigDict

from summary import fmt_duration, group_halfhours, ranges_as_markdown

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
    "manual": None,
    "schedule": None,
    "cron_job": "cron-job.org",
    "complete": "Snapshots with 96+ forecasts",
    "ended_early": "Snapshots with 84-95 forecasts",
    "ended_too_early": "Snapshots with 1-83 forecasts",
    "with_no_slots": "Snapshots with no forecasts",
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
    "actuals": None,
    "forecasts": None,
    "revised_slots": None,
    "revisions": None,
    "longest_to_last_revision": "Longest time to last revision",
    "biggest_change": "Biggest change in an actual (gCO₂/kWh)"
}


# --- Report ---
# Rows whose first column is the week's maximum; every other row is added up.
MAX_FIELDS = {"biggest_gap", "longest_early_ending", "longest_to_last_revision", "biggest_change"}


def table_head(dates: list[date], item: str = 'Item', total: str = 'Total') -> str:
    """Creates the table header in markdown. `item` and `total` are the labels
    of the first two columns. The rest are weekdays, e.g., 'Mon'."""
    return (f"| {' | '.join([item, total, *[WEEKDAYS_SHORT[d.weekday()] for d in dates]])} |\n"
            f"|{' -- |' * (len(dates) + 2)}")


def fmt_value(value: int | timedelta | None) -> str:
    """One cell of the table."""
    if value is None:
        return "N/A"
    if isinstance(value, timedelta):
        return fmt_duration(value)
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
    lines = ["## Forecast collection", "",
             f"{rows[0].day:%d %b} to {rows[-1].day:%d %b}", ""]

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
    lines = ["## Actuals and final forecasts", "",
             f"{rows[0].day:%d %b} to {rows[-1].day:%d %b}", ""]

    lines += [table_head([r.day for r in rows], total="Total/Max")]

    for k, v in SETTLE_LABELS.items():
        lines += [report_to_line(rows, k, v)]

    missing_actuals = []
    for row in rows:
        missing_actuals += row.missing_actuals
    if missing_actuals:
        lines += ["", "Slots without an actual value:", "",
            ranges_as_markdown(group_halfhours(missing_actuals))]

    missing_forecasts = []
    for row in rows:
        missing_forecasts += row.missing_forecasts
    if missing_forecasts:
        lines += ["", "Slots with an actual value but no forecast value:", "",
            ranges_as_markdown(group_halfhours(missing_forecasts)),]

    return "\n".join(lines)
