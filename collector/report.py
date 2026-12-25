"""The weekly report: ..."""

from datetime import date, datetime, timedelta

from pydantic import BaseModel, ConfigDict

from forecast import EXPECTED_SLOTS, MAX_SHORTFALL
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


class CollectReport (BaseModel):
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


def report_to_line(rows: list[CollectReport], field: str, label: str | None = None) -> str:
    """ One row of the table: the label, the week's total (or maximum, for a duration), and each weekday.

    Assumes rows are in chronological order."""
    if label is None:
        label = field.replace("_", " ").capitalize()
    values = [getattr(row, field) for row in rows]
    if isinstance(values[0], int):
        days = [str(v) for v in values]
        total = str(sum(values))
    else:
        days = [f"{fmt_duration(v)}" if v is not None else "N/A" for v in values]
        values = [v for v in values if v is not None]
        if values:
            total = fmt_duration(max(values))
        else:
            total = "N/A"
    return f"| {' | '.join([label, total, *days])} |"


def collect_report_summary(rows: list[CollectReport]) -> str:
    """The snapshot collection section of the report.
    """
    lines = ["## Forecast collection", ""]

    table_heading = (f"| {' | '.join(['Item', 'Total/Max', *[WEEKDAYS_SHORT[r.day.weekday()] for r in rows]])} |")
    lines += [table_heading,
              "| -- | -- | -- | -- | -- | -- | -- | -- | -- |"]

    for k, v in COLLECT_LABELS.items():
        lines += [report_to_line(rows, k, v)]

    missing_half_hours = []
    for row in rows:
        missing_half_hours += row.missing_half_hours
    if missing_half_hours:
        lines += ["", "Half-hours without a snapshot:", "",
                  ranges_as_markdown(group_halfhours(missing_half_hours))]
    return "\n".join(lines)
