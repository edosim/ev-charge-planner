"""Tests for report.py: each section's summary, the queries behind them, and the whole report.

The `fill_…` functions store the data that a test expects the queries to report. Tests that use
`collector_url` or `analyst_url` need the local Postgres (see conftest.py) and are skipped without it.
"""

from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest
from psycopg.rows import class_row

import report
from helpers import HALF_HOUR

# -- forecast collection ---


def collect_day(
    day,
    *,
    missing=(),
    manual=0,
    schedule=0,
    ended_early=0,
    ended_too_early=0,
    with_no_slots=0,
    biggest_gap: timedelta | None = HALF_HOUR,
    longest_early_ending: timedelta | None = timedelta(0),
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
    return [datetime(2026, 12, day, tzinfo=UTC) + HALF_HOUR * n for n in numbers]


GOOD_COLLECT_WEEK = [collect_day(date(2026, 12, d)) for d in range(14, 21)]

# Every day is different, so a mix-up between days shows
BAD_COLLECT_WEEK = [
    # the last snapshot before this week was at 22:07 on Sunday
    collect_day(date(2026, 12, 14), biggest_gap=timedelta(hours=2)),
    collect_day(
        date(2026, 12, 15),
        missing=half_hours(15, 36, 47),
        schedule=1,
        ended_early=5,
        biggest_gap=timedelta(hours=1),
        longest_early_ending=timedelta(hours=6),
    ),
    collect_day(
        date(2026, 12, 16),
        missing=half_hours(16, 0),
        manual=2,
        ended_early=3,
        biggest_gap=timedelta(minutes=90),
        longest_early_ending=timedelta(hours=1),
    ),
    # no snapshots at all
    collect_day(date(2026, 12, 17), missing=half_hours(17, *range(48)), biggest_gap=None, longest_early_ending=None),
    collect_day(
        date(2026, 12, 18),
        schedule=3,
        ended_early=1,
        biggest_gap=timedelta(hours=24, minutes=30),
        longest_early_ending=HALF_HOUR,
    ),
    collect_day(
        date(2026, 12, 19), ended_too_early=12, with_no_slots=11, longest_early_ending=timedelta(hours=6, minutes=30)
    ),
    # every response was empty
    collect_day(date(2026, 12, 20), with_no_slots=48, longest_early_ending=None),
]


def test_collect_table_shows_every_row():
    lines = report.collect_report_summary(BAD_COLLECT_WEEK).splitlines()

    assert lines[0] == "## Forecast collection, 14 Dec to 20 Dec"
    assert lines[2] == "**51 of 336 half-hours without a snapshot.**"
    assert lines[4] == "| Item | Total/Max | Mon | Tue | Wed | Thu | Fri | Sat | Sun |"
    assert lines[6:17] == [
        "| Snapshots | 291 | 48 | 47 | 49 | 0 | 51 | 48 | 48 |",
        "| Half-hours without a snapshot | 51 | 0 | 2 | 1 | 48 | 0 | 0 | 0 |",
        "| Biggest gap | 24 h 30 min | 2 h 00 min | 1 h 00 min | 1 h 30 min | N/A | 24 h 30 min | 30 min | 30 min |",
        "| Started by hand | 2 | 0 | 0 | 2 | 0 | 0 | 0 | 0 |",
        "| Started by GitHub's schedule | 4 | 0 | 1 | 0 | 0 | 3 | 0 | 0 |",
        "| Started by cron-job.org | 285 | 48 | 46 | 47 | 0 | 48 | 48 | 48 |",
        "| Complete (96+ forecasts) | 211 | 48 | 42 | 46 | 0 | 50 | 25 | 0 |",
        "| Ended early (84–95) | 9 | 0 | 5 | 3 | 0 | 1 | 0 | 0 |",
        "| Ended too early (1–83) | 12 | 0 | 0 | 0 | 0 | 0 | 12 | 0 |",
        "| Empty | 59 | 0 | 0 | 0 | 0 | 0 | 11 | 48 |",
        "| Longest early ending | 6 h 30 min | 0 min | 6 h 00 min | 1 h 00 min | N/A | 30 min | 6 h 30 min | N/A |",
    ]


def test_collect_summary_lists_missing_half_hours_as_ranges():
    lines = report.collect_report_summary(BAD_COLLECT_WEEK).splitlines()

    assert lines[17:] == [
        "",
        "Half-hours without a snapshot:",
        "",
        "- 15 Dec 18:00 to 15 Dec 18:30 (1 half-hour)",
        "- 15 Dec 23:30 to 16 Dec 00:30 (2 half-hours)",  # across midnight
        "- 17 Dec 00:00 to 18 Dec 00:00 (48 half-hours)",
    ]


def test_collect_summary_of_a_good_week_ends_with_the_table():
    lines = report.collect_report_summary(GOOD_COLLECT_WEEK).splitlines()

    assert len(lines) == 17
    assert lines[-1].startswith("| Longest early ending | 0 min |")


def test_a_duration_missing_all_week_is_not_available():
    no_forecasts = [day.model_copy(update={"longest_early_ending": None}) for day in GOOD_COLLECT_WEEK]

    line = report.report_to_line(no_forecasts, "longest_early_ending")
    assert line == "| Longest early ending | N/A | N/A | N/A | N/A | N/A | N/A | N/A | N/A |"


def test_collect_summary_picks_correct_weekday_and_number_of_days():
    week = [collect_day(date(2026, 12, d)) for d in range(13, 19)]
    lines = report.collect_report_summary(week).splitlines()

    assert lines[4] == "| Item | Total/Max | Sun | Mon | Tue | Wed | Thu | Fri |"
    assert lines[5] == "| -- | --: | --: | --: | --: | --: | --: | --: |"


# --- Forecast collection, from the database ---

WEEK_START = datetime(2026, 12, 14, tzinfo=UTC)
WEEK_END = WEEK_START + timedelta(days=7)


def fill_snapshots(collector_url, week):
    """Store the snapshots that `week` (a list of CollectReports) describes, and one on each side of it.

    cron-job.org runs at 7 minutes past each half-hour that isn't missing. Manual and scheduled
    runs come on top, at 20 minutes past.
    """
    runs = [
        (WEEK_START - timedelta(hours=1, minutes=53), "cron-job.org", 96),  # Sunday 22:07
        (WEEK_END + timedelta(minutes=7), "cron-job.org", 96),  # next Monday 00:07
    ]
    for day in week:
        midnight = datetime(day.day.year, day.day.month, day.day.day, tzinfo=UTC)
        ran = [t for t in (midnight + HALF_HOUR * n for n in range(48)) if t not in day.missing_half_hours]
        times = [(t + timedelta(minutes=7), "cron-job.org") for t in ran]
        times += [(t + timedelta(minutes=20), "manual") for t in ran[: day.manual]]
        times += [(t + timedelta(minutes=20), "schedule") for t in ran[: day.schedule]]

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
            [list(column) for column in zip(*runs, strict=True)],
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
    fill_snapshots(collector_url, BAD_COLLECT_WEEK)

    with psycopg.connect(analyst_url) as conn, conn.cursor(row_factory=class_row(report.CollectReport)) as cur:
        rows = cur.execute(report.COLLECT_REPORT_QUERY, {"start": WEEK_START, "end": WEEK_END}).fetchall()

    assert rows == BAD_COLLECT_WEEK


# -- Settle ---


def settle_day(
    day,
    *,
    missing_actuals=(),
    missing_forecasts=(),
    revised_slots=0,
    revisions=0,
    longest_to_last_revision=None,
    biggest_change=0,
):
    """One day of the settle report. Without changes: 48 slots with actual and forecast, and no revisions."""
    actuals = 48 - len(missing_actuals)
    forecasts = actuals - len(missing_forecasts)
    return report.SettleReport(
        day=day,
        actuals=actuals,
        forecasts=forecasts,
        missing_actuals=missing_actuals,
        missing_forecasts=missing_forecasts,
        revised_slots=revised_slots,
        revisions=revisions,
        longest_to_last_revision=longest_to_last_revision,
        biggest_change=biggest_change,
    )


GOOD_SETTLE_WEEK = [settle_day(date(2026, 12, d)) for d in range(7, 14)]

# Every day different
BAD_SETTLE_WEEK = [
    # 1 revision per slot
    settle_day(
        date(2026, 12, 7),
        revised_slots=29,
        revisions=29,
        longest_to_last_revision=timedelta(hours=18, minutes=12),
        biggest_change=7,
    ),
    # more than 1 revision per slot
    settle_day(
        date(2026, 12, 8),
        revised_slots=29,
        revisions=35,
        longest_to_last_revision=timedelta(hours=6, minutes=10),
        biggest_change=9,
    ),
    # missing actuals
    settle_day(date(2026, 12, 9), missing_actuals=half_hours(9, *range(36, 48))),
    # missing actuals whole day
    settle_day(date(2026, 12, 10), missing_actuals=half_hours(10, *range(48))),
    # missing forecasts only
    settle_day(date(2026, 12, 11), missing_forecasts=half_hours(11, 3, 4, 5)),
    # missing actuals and forecast
    settle_day(date(2026, 12, 12), missing_actuals=half_hours(12, 4), missing_forecasts=half_hours(12, 3)),
    settle_day(date(2026, 12, 13)),
]


def test_settle_table_shows_every_row():
    lines = report.settle_report_summary(BAD_SETTLE_WEEK).splitlines()

    assert lines[0] == "## Actuals and final forecasts, 07 Dec to 13 Dec"
    assert lines[2] == "**275 of 336 half-hours have an actual; 58 were revised by at most 9 gCO₂/kWh.**"
    assert lines[4] == "| Item | Total/Max | Mon | Tue | Wed | Thu | Fri | Sat | Sun |"
    assert lines[6:12] == [
        "| Half-hours with an actual | 275 | 48 | 48 | 36 | 0 | 48 | 47 | 48 |",
        "| Half-hours with a final forecast | 271 | 48 | 48 | 36 | 0 | 45 | 46 | 48 |",
        "| Half-hours revised | 58 | 29 | 29 | 0 | 0 | 0 | 0 | 0 |",
        "| Revisions | 64 | 29 | 35 | 0 | 0 | 0 | 0 | 0 |",
        "| Longest time to last revision | 18 h 12 min | 18 h 12 min | 6 h 10 min | N/A | N/A | N/A | N/A | N/A |",
        "| Biggest change in an actual (gCO₂/kWh) | 9 | 7 | 9 | 0 | 0 | 0 | 0 | 0 |",
    ]


def test_settle_summary_shows_missing_slots_as_ranges():
    lines = report.settle_report_summary(BAD_SETTLE_WEEK).splitlines()

    assert lines[12:] == [
        "",
        "Half-hours without an actual value:",
        "",
        "- 09 Dec 18:00 to 11 Dec 00:00 (60 half-hours)",
        "- 12 Dec 02:00 to 12 Dec 02:30 (1 half-hour)",
        "",
        "Half-hours with an actual value but no forecast value:",
        "",
        "- 11 Dec 01:30 to 11 Dec 03:00 (3 half-hours)",
        "- 12 Dec 01:30 to 12 Dec 02:00 (1 half-hour)",
    ]


def test_settle_summary_of_a_good_week_ends_with_the_table():
    lines = report.settle_report_summary(GOOD_SETTLE_WEEK).splitlines()

    assert len(lines) == 12
    assert lines[2] == "**336 of 336 half-hours have an actual; none were revised.**"
    assert lines[-1].startswith("| Biggest change in an actual (gCO₂/kWh) | 0 |")


def test_settle_summary_picks_correct_weekday_and_number_of_days():
    week = [settle_day(date(2026, 12, d)) for d in range(13, 19)]
    lines = report.settle_report_summary(week).splitlines()

    assert lines[4] == "| Item | Total/Max | Sun | Mon | Tue | Wed | Thu | Fri |"
    assert lines[5] == "| -- | --: | --: | --: | --: | --: | --: | --: |"


# --- Settle, from the database ---

SETTLE_START = datetime(2026, 12, 7, tzinfo=UTC)
SETTLE_END = SETTLE_START + timedelta(days=7)


def fill_settled(collector_url: str, week: list[report.SettleReport]) -> None:
    """Store the half-hours that `week` (a list of SettleReports) describes, and a revised half-hour on each side of it.

    A day's first half-hour gets its biggest change and its longest time to the last revision, and each
    later one a little less, so a query that doesn't take the maximum fails.
    An actual that is revised twice goes up and back down, so comparing only its first and last versions fails too.
    A revised half-hour first has no final forecast, so only its latest version matches the report.
    """

    def versions(
        slot_start: datetime, revisions: int, change: int, last_after: timedelta, final_forecast: int | None = 110
    ) -> list[tuple[datetime, datetime, int, int | None]]:
        # versions are an hour apart; `last_after` is the time from the half-hour's start to the last one
        first_fetch = slot_start + last_after - timedelta(hours=revisions)
        return [
            (
                slot_start,
                first_fetch + timedelta(hours=n),
                100 + change * (n % 2),
                final_forecast if n == revisions else None,
            )
            for n in range(revisions + 1)
        ]

    # bigger and later than anything in the week, so they show if the query lets them in
    rows = versions(SETTLE_START - HALF_HOUR, 1, 50, timedelta(days=5))
    rows += versions(SETTLE_END, 1, 50, timedelta(days=5))
    for day in week:
        midnight = datetime(day.day.year, day.day.month, day.day.day, tzinfo=UTC)
        settled = [t for t in (midnight + HALF_HOUR * n for n in range(48)) if t not in day.missing_actuals]
        longest = day.longest_to_last_revision or timedelta(days=1)
        for n, slot_start in enumerate(settled):
            # share the day's revisions out over its first `revised_slots` half-hours
            revisions = len(range(n, day.revisions, day.revised_slots)) if n < day.revised_slots else 0
            rows += versions(
                slot_start,
                revisions,
                change=max(day.biggest_change - n, 0),
                last_after=longest - timedelta(minutes=n),
                final_forecast=None if slot_start in day.missing_forecasts else 110,
            )

    with psycopg.connect(collector_url) as conn:
        conn.execute(
            """
            INSERT INTO settled_slot (slot_start, fetched_at, actual, final_forecast)
            SELECT * FROM unnest(%s::timestamptz[], %s::timestamptz[], %s::smallint[], %s::smallint[])
            """,
            [list(column) for column in zip(*rows, strict=True)],
        )


def test_settle_query_reads_the_week_from_the_database(collector_url, analyst_url):
    fill_settled(collector_url, BAD_SETTLE_WEEK)

    with psycopg.connect(analyst_url) as conn, conn.cursor(row_factory=class_row(report.SettleReport)) as cur:
        rows = cur.execute(report.SETTLE_REPORT_QUERY, {"start": SETTLE_START, "end": SETTLE_END}).fetchall()

    assert rows == BAD_SETTLE_WEEK


# --- storage ---
@pytest.mark.parametrize(
    ("size", "unit", "precision", "expected"),
    [
        (1_000_000_000, "k", 0, "1,000,000"),
        (1_000_000_000, "M", 0, "1,000"),
        (1_000_000_000, "G", 0, "1"),
        (1_000_000, "k", 2, "1,000.00"),
        (5_000_000, "M", 2, "5.00"),
    ],
)
def test_fmt_storage_gives_correct_precision_and_unit(size, unit, precision, expected):
    assert report.fmt_storage(size, unit, precision) == expected


def storage_table(table_name, factor=1) -> report.StorageReport:
    """One table of the storage report. Row and size stats are multiplied by `factor`."""
    total_rows = 500 * factor
    week_rows = 250 * factor
    total_bytes = 200_000 * factor
    week_bytes = 100_000 * factor

    return report.StorageReport(
        table_name=table_name,
        total_rows=total_rows,
        week_rows=week_rows,
        total_bytes=total_bytes,
        week_bytes=week_bytes,
    )


STORAGE = [storage_table(str(i), i) for i in range(1, 5)]
TOTAL_STORAGE = sum(s.total_bytes for s in STORAGE) + 7200000


def test_storage_summary_shows_table_and_storage_estimate():
    lines = report.storage_report_summary(TOTAL_STORAGE, STORAGE, (WEEK_START, WEEK_END)).splitlines()

    assert lines[0] == "## Storage, 14 Dec to 20 Dec"
    assert lines[2] == "**9.20 MB of 1 GB used (0.9%).** At this week's rate, 61.20 MB in a year."
    assert lines[4] == "| Table | Total rows | Rows this week | Total size / kB | Size this week / kB |"
    assert lines[5] == "| -- | --: | --: | --: | --: |"
    assert lines[6:11] == [
        "| 1 | 500 | 250 | 200 | 100 |",
        "| 2 | 1,000 | 500 | 400 | 200 |",
        "| 3 | 1,500 | 750 | 600 | 300 |",
        "| 4 | 2,000 | 1,000 | 800 | 400 |",
        "| Total | 5,000 | 2,500 | 2,000 | 1,000 |",
    ]


def test_table_without_values_shows_na_and_totals_ignores_them():
    storage = STORAGE + [
        report.StorageReport(
            table_name="test",
            total_rows=None,
            week_rows=None,
            total_bytes=50000,
            week_bytes=None,
        )
    ]
    lines = report.storage_report_summary(TOTAL_STORAGE, storage, (WEEK_START, WEEK_END)).splitlines()

    assert lines[10:12] == [
        "| test | N/A | N/A | 50 | N/A |",
        "| Total | 5,000 | 2,500 | 2,050 | 1,000 |",
    ]


def test_no_table_with_values():
    storage = [
        report.StorageReport(
            table_name="test",
            total_rows=None,
            week_rows=None,
            total_bytes=50000,
            week_bytes=None,
        )
    ]
    lines = report.storage_report_summary(7_200_000, storage, (WEEK_START, WEEK_END)).splitlines()

    assert lines[2] == "**7.20 MB of 1 GB used (0.7%).** At this week's rate, 7.20 MB in a year."
    assert lines[6:8] == [
        "| test | N/A | N/A | 50 | N/A |",
        "| Total | 0 | 0 | 50 | 0 |",
    ]


# --- Storage, from the database ---

# (fetched_at, slot_count): 5 snapshots with 378 forecasts, of which 3 with 186 are in the week
STORAGE_SNAPSHOTS = [
    (WEEK_START - timedelta(minutes=1), 96),  # just before the week
    (WEEK_START, 96),  # the first moment that counts
    (WEEK_START + timedelta(days=3), 90),
    (WEEK_END - timedelta(minutes=1), 0),  # empty: a raw body, but no forecasts
    (WEEK_END, 96),  # the first moment that doesn't count
]

# (fetched_at, slots): 100 rows, of which 60 are in the week
STORAGE_SETTLED = [
    (WEEK_START - timedelta(minutes=1), 30),
    (WEEK_START, 40),
    (WEEK_END - timedelta(minutes=1), 20),
    (WEEK_END, 10),
]


def fill_storage(
    collector_url: str, snapshots: list[tuple[datetime, int]], settled: list[tuple[datetime, int]]
) -> None:
    """Store snapshots, each with its raw body and `slot_count` forecasts, and settled slots.

    Each settle fetch stores the `slots` half-hours that ended before the week, so counting settled
    slots by `slot_start` instead of `fetched_at` finds none in the week.
    """
    with psycopg.connect(collector_url) as conn, conn.cursor() as cur:
        cur.executemany(
            """
            WITH snapshot AS (
                INSERT INTO forecast_snapshot (fetched_at, runner, triggered_by, slot_count, first_slot)
                VALUES (%(fetched_at)s, 'test', 'manual', %(slot_count)s, %(first_slot)s)
                RETURNING snapshot_id
            ),
            raw AS (
                INSERT INTO forecast_raw (snapshot_id, body)
                SELECT snapshot_id, '{"data": []}' FROM snapshot
            )
            INSERT INTO forecast_value (snapshot_id, slot_start, forecast)
            SELECT snapshot_id, %(first_slot)s::timestamptz + n * interval '30 minutes', 150
            FROM snapshot
            CROSS JOIN generate_series(0, %(slot_count)s - 1) AS n
            """,
            [
                {"fetched_at": fetched_at, "slot_count": slot_count, "first_slot": WEEK_START if slot_count else None}
                for fetched_at, slot_count in snapshots
            ],
        )
        cur.executemany(
            "INSERT INTO settled_slot (slot_start, fetched_at, actual, final_forecast) VALUES (%s, %s, 100, 110)",
            [(WEEK_START - HALF_HOUR * n, fetched_at) for fetched_at, slots in settled for n in range(1, slots + 1)],
        )


def test_storage_query_counts_rows_and_measures_sizes(collector_url, analyst_url):
    fill_storage(collector_url, STORAGE_SNAPSHOTS, STORAGE_SETTLED)
    counts = {  # total rows, rows in the week
        "forecast_snapshot": (5, 3),
        "forecast_raw": (5, 3),
        "forecast_value": (378, 186),
        "settled_slot": (100, 60),
    }

    with psycopg.connect(analyst_url) as conn, conn.cursor(row_factory=class_row(report.StorageReport)) as cur:
        rows = cur.execute(report.STORAGE_REPORT_QUERY, {"start": WEEK_START, "end": WEEK_END}).fetchall()
        # sizes depend on Postgres, so get them instead of writing them here
        sizes: dict[str, int] = dict(
            conn.execute(
                "SELECT t, pg_total_relation_size(t::regclass) FROM unnest(%s::text[]) AS t", [list(counts)]
            ).fetchall()
        )

    assert {row.table_name: row for row in rows} == {
        table: report.StorageReport(
            table_name=table,
            total_rows=total,
            week_rows=week,
            total_bytes=sizes[table],
            week_bytes=sizes[table] * week // total,
        )
        for table, (total, week) in counts.items()
    }
    # biggest table first
    assert [row.total_bytes for row in rows] == sorted(sizes.values(), reverse=True)


def test_storage_query_on_empty_tables(analyst_url):
    with psycopg.connect(analyst_url) as conn, conn.cursor(row_factory=class_row(report.StorageReport)) as cur:
        rows = cur.execute(report.STORAGE_REPORT_QUERY, {"start": WEEK_START, "end": WEEK_END}).fetchall()

    assert len(rows) == 4
    # no rows to share the size between, so the week's size is unknown rather than 0
    assert {(row.total_rows, row.week_rows, row.week_bytes) for row in rows} == {(0, 0, None)}


# --- The whole report, from the database ---


@pytest.mark.parametrize(
    "now",
    [
        WEEK_END,  # Monday 00:00
        WEEK_END + timedelta(hours=10),
        WEEK_END + timedelta(days=6, hours=23, minutes=59, seconds=59),  # Sunday 23:59:59
    ],
)
def test_report_covers_the_right_weeks(now, collector_url, analyst_url, tmp_path, monkeypatch):
    fill_snapshots(collector_url, BAD_COLLECT_WEEK)
    fill_settled(collector_url, BAD_SETTLE_WEEK)

    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))

    assert report.report(analyst_url, now=now, sleep=lambda s: None) == 0

    lines = path.read_text(encoding="utf-8").splitlines()

    assert "## Forecast collection, 14 Dec to 20 Dec" in lines
    assert "## Actuals and final forecasts, 07 Dec to 13 Dec" in lines
    assert "## Storage, 14 Dec to 20 Dec" in lines

    # the storage rows are counted for the same week as its heading
    assert any(line.startswith("| forecast_snapshot | 293 | 291 |") for line in lines)


def test_unreachable_database_summary(tmp_path, monkeypatch):
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))

    with pytest.raises(psycopg.OperationalError, match="invalid.invalid"):
        report.report("host=invalid.invalid", now=WEEK_END, sleep=lambda s: None)

    text = path.read_text(encoding="utf-8")
    assert "❌ Weekly report not completed" in text
    assert "invalid.invalid" not in text


def test_summary_mentions_a_retry(collector_url, analyst_url, tmp_path, monkeypatch):
    fill_snapshots(collector_url, BAD_COLLECT_WEEK)
    fill_settled(collector_url, BAD_SETTLE_WEEK)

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

    assert report.report(analyst_url, now=WEEK_END, sleep=lambda s: None) == 0
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# Weekly report")
    assert text.endswith("Retried once: Database read failed (OperationalError).\n")
