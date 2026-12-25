from datetime import date, datetime, timedelta, timezone

import psycopg
from psycopg.rows import class_row

import report
from helpers import HALF_HOUR

# -- forecast collection ---

def collect_day(
    day, *, missing=(), manual=0, schedule=0, ended_early=0, ended_too_early=0, with_no_slots=0,
    biggest_gap: timedelta | None = HALF_HOUR, longest_early_ending: timedelta | None = timedelta(0),
):
    """One day of the forecast report. Without changes: 48 complete snapshots, all from cron-job.org.

    The other counts are worked out from the arguments, so they always add up."""
    cron_job = 48 - len(missing)
    snapshots = manual + schedule + cron_job
    return report.CollectReport(
        day=day,
        snapshots=snapshots,
        biggest_gap=biggest_gap,
        count_missing_half_hours=len(missing),
        missing_half_hours=list(missing),
        manual=manual,
        schedule=schedule,
        cron_job=cron_job,
        complete=snapshots - ended_early - ended_too_early - with_no_slots,
        ended_early=ended_early,
        ended_too_early=ended_too_early,
        with_no_slots=with_no_slots,
        longest_early_ending=longest_early_ending,
    )


def half_hours(day, *numbers):
    """Start times of a December day's half-hours, by number: 0 is 00:00, 47 is 23:30."""
    return [datetime(2026, 12, day, tzinfo=timezone.utc) + HALF_HOUR * n for n in numbers]


GOOD_WEEK = [collect_day(date(2026, 12, d)) for d in range(14, 21)]

# Every day is different, so a mix-up between days shows
BAD_WEEK = [
    # the last snapshot before this week was at 22:07 on Sunday
    collect_day(date(2026, 12, 14), biggest_gap=timedelta(hours=2)),
    collect_day(date(2026, 12, 15), missing=half_hours(15, 36, 47), schedule=1, ended_early=5,
                biggest_gap=timedelta(hours=1), longest_early_ending=timedelta(hours=6)),
    collect_day(date(2026, 12, 16), missing=half_hours(16, 0), manual=2, ended_early=3,
                biggest_gap=timedelta(minutes=90), longest_early_ending=timedelta(hours=1)),
    # no snapshots at all
    collect_day(date(2026, 12, 17), missing=half_hours(17, *range(48)),
                biggest_gap=None, longest_early_ending=None),
    collect_day(date(2026, 12, 18), schedule=3, ended_early=1,
                biggest_gap=timedelta(hours=24, minutes=30), longest_early_ending=HALF_HOUR),
    collect_day(date(2026, 12, 19), ended_too_early=12, with_no_slots=11,
                longest_early_ending=timedelta(hours=6, minutes=30)),
    # every response was empty
    collect_day(date(2026, 12, 20), with_no_slots=48, longest_early_ending=None),
]


def test_collect_table_shows_every_row():
    lines = report.collect_report_summary(BAD_WEEK).splitlines()

    assert lines[0] == "## Forecast collection"
    assert lines[2] == "| Item | Total/Max | Mon | Tue | Wed | Thu | Fri | Sat | Sun |"
    assert lines[4:15] == [
        "| Snapshots | 291 | 48 | 47 | 49 | 0 | 51 | 48 | 48 |",
        "| Half-hours without a snapshot | 51 | 0 | 2 | 1 | 48 | 0 | 0 | 0 |",
        "| Biggest gap | 24 h 30 min | 2 h 00 min | 1 h 00 min | 1 h 30 min | N/A | 24 h 30 min | 30 min | 30 min |",
        "| Manual | 2 | 0 | 0 | 2 | 0 | 0 | 0 | 0 |",
        "| Schedule | 4 | 0 | 1 | 0 | 0 | 3 | 0 | 0 |",
        "| cron-job.org | 285 | 48 | 46 | 47 | 0 | 48 | 48 | 48 |",
        "| Snapshots with 96+ forecasts | 211 | 48 | 42 | 46 | 0 | 50 | 25 | 0 |",
        "| Snapshots with 84-95 forecasts | 9 | 0 | 5 | 3 | 0 | 1 | 0 | 0 |",
        "| Snapshots with 1-83 forecasts | 12 | 0 | 0 | 0 | 0 | 0 | 12 | 0 |",
        "| Snapshots with no forecasts | 59 | 0 | 0 | 0 | 0 | 0 | 11 | 48 |",
        "| Longest early ending | 6 h 30 min | 0 min | 6 h 00 min | 1 h 00 min | N/A | 30 min | 6 h 30 min | N/A |",
    ]

def test_collect_summary_lists_missing_half_hours_as_ranges():
    lines = report.collect_report_summary(BAD_WEEK).splitlines()

    assert lines[15:] == [
        "",
        "Half-hours without a snapshot:",
        "",
        "- 15 Dec 18:00 to 15 Dec 18:30 (1 half-hour)",
        "- 15 Dec 23:30 to 16 Dec 00:30 (2 half-hours)",      # across midnight
        "- 17 Dec 00:00 to 18 Dec 00:00 (48 half-hours)",
    ]


def test_collect_summary_of_a_good_week_ends_with_the_table():
    lines = report.collect_report_summary(GOOD_WEEK).splitlines()

    assert len(lines) == 15
    assert lines[-1].startswith("| Longest early ending | 0 min |")


def test_a_duration_missing_all_week_is_not_available():
    no_forecasts = [day.model_copy(update={"longest_early_ending": None}) for day in GOOD_WEEK]

    line = report.report_to_line(no_forecasts, "longest_early_ending")
    assert line == "| Longest early ending | N/A | N/A | N/A | N/A | N/A | N/A | N/A | N/A |"

def test_collect_summary_picks_correct_weekday():
    week = [collect_day(date(2026, 12, d)) for d in range(13, 20)]
    lines = report.collect_report_summary(week).splitlines()

    assert lines[2] == "| Item | Total/Max | Sun | Mon | Tue | Wed | Thu | Fri | Sat |"

# --- Forecast collection, from the database ---

WEEK_START = datetime(2026, 12, 14, tzinfo=timezone.utc)
WEEK_END = WEEK_START + timedelta(days=7)


def fill_snapshots(collector_url, week):
    """Store the snapshots that `week` (a list of CollectReports) describes, and one on each side of it.

    cron-job.org runs at 7 minutes past each half-hour that isn't missing. Manual and scheduled
    runs come on top, at 20 minutes past.
    """
    runs = [
        (WEEK_START - timedelta(hours=1, minutes=53), "cron-job.org", 96),    # Sunday 22:07
        (WEEK_END + timedelta(minutes=7), "cron-job.org", 96),                # next Monday 00:07
    ]
    for day in week:
        midnight = datetime(day.day.year, day.day.month, day.day.day, tzinfo=timezone.utc)
        ran = [t for t in (midnight + HALF_HOUR * n for n in range(48)) if t not in day.missing_half_hours]
        times = [(t + timedelta(minutes=7), "cron-job.org") for t in ran]
        times += [(t + timedelta(minutes=20), "manual") for t in ran[:day.manual]]
        times += [(t + timedelta(minutes=20), "schedule") for t in ran[:day.schedule]]

        shortest = 96 - (day.longest_early_ending or timedelta(0)) // HALF_HOUR
        slot_counts = (
            [shortest] * (day.ended_early + day.ended_too_early) + [0] * day.with_no_slots + [96] * day.complete
        )
        runs += [(t, trigger, count) for (t, trigger), count in zip(times, slot_counts, strict=True)]

    with psycopg.connect(collector_url) as conn:
        conn.execute(
            """
            INSERT INTO forecast_snapshot (fetched_at, runner, triggered_by, slot_count, first_slot)
            SELECT fetched_at, 'test', triggered_by, slot_count,
                   CASE WHEN slot_count > 0
                        THEN date_bin('30 minutes', fetched_at, timestamptz '2000-01-01Z') END
            FROM unnest(%s::timestamptz[], %s::text[], %s::smallint[]) AS r(fetched_at, triggered_by, slot_count)
            """,
            [list(column) for column in zip(*runs)],
        )
        conn.execute(
            """
            INSERT INTO forecast_value (snapshot_id, slot_start, forecast)
            SELECT snapshot_id, first_slot + n * interval '30 minutes', 150
            FROM forecast_snapshot
            CROSS JOIN LATERAL generate_series(0, slot_count - 1) AS n
            """
        )


def test_collect_query_reads_the_week_from_the_database(collector_url, analyst_url):
    fill_snapshots(collector_url, BAD_WEEK)

    with psycopg.connect(analyst_url) as conn, conn.cursor(row_factory=class_row(report.CollectReport)) as cur:
        rows = cur.execute(report.COLLECT_REPORT_QUERY, {"start": WEEK_START, "end": WEEK_END}).fetchall()

    assert rows == BAD_WEEK
