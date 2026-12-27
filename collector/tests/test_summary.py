"""Tests for summary.py: formatting durations, times and ranges, grouping half-hours,
and writing the summary file.

No database needed.
"""

from datetime import UTC, datetime, timedelta, timezone

import pytest

import summary
from helpers import HALF_HOUR, SLOT_0


@pytest.mark.parametrize(
    ("duration", "text"),
    [
        (timedelta(minutes=31), "31 min"),
        (timedelta(hours=2, minutes=57, seconds=31.37), "2 h 58 min"),
        (timedelta(hours=30), "30 h 00 min"),
        (None, "none"),
    ],
)
def test_durations_are_printed_nicely(duration, text):
    assert summary.fmt_duration(duration) == text


@pytest.mark.parametrize(
    ("moment", "text"),
    [
        (datetime(2026, 12, 15, 20, 15, tzinfo=timezone(timedelta(hours=-5))), "Wed 16 Dec 2026, 01:15 UTC"),
        (datetime(2026, 12, 15, 20, 15, tzinfo=UTC), "Tue 15 Dec 2026, 20:15 UTC"),
        (datetime(2026, 12, 15, 20, 15, tzinfo=timezone(timedelta(hours=1))), "Tue 15 Dec 2026, 19:15 UTC"),
    ],
)
def test_moment_with_timezone_is_displayed_as_UTC(moment, text):
    assert summary.fmt_moment(moment) == text


@pytest.mark.parametrize(
    ("moment", "text"),
    [
        (SLOT_0.replace(tzinfo=timezone(timedelta(hours=-5))), "15 Dec 03:00"),
        (SLOT_0, "14 Dec 22:00"),
        (SLOT_0.replace(tzinfo=timezone(timedelta(hours=1))), "14 Dec 21:00"),
    ],
)
def test_halfhour_with_timezone_is_displayed_as_UTC(moment, text):
    assert summary.fmt_halfhour(moment) == text


@pytest.mark.parametrize(
    ("td", "text"),
    [
        # i.e., SLOT_0, SLOT_0 + td
        (timedelta(hours=5, minutes=30), "15 Dec 20:30 to 16 Dec 02:00 (11 half-hours)"),
        (HALF_HOUR, "15 Dec 20:30 to 15 Dec 21:00 (1 half-hour)"),
    ],
)
def test_range_is_formatted_correctly(td, text):
    start = datetime(2026, 12, 15, 20, 30, tzinfo=UTC)
    assert summary.fmt_range(summary.TimeRange(start, start + td)) == text


def test_no_starts_gives_empty_list():
    assert summary.group_halfhours([]) == []


def test_consecutive_starts_give_one_range():
    starts = [SLOT_0 + HALF_HOUR * n for n in range(5)]
    expected = [summary.TimeRange(SLOT_0, SLOT_0 + HALF_HOUR * 5)]
    assert summary.group_halfhours(starts) == expected


def test_starts_with_gaps_give_more_ranges():
    starts = [SLOT_0 + HALF_HOUR * n for n in range(5)]
    starts += [SLOT_0 + timedelta(hours=10) + HALF_HOUR * n for n in range(2)]
    expected = [
        summary.TimeRange(SLOT_0, SLOT_0 + HALF_HOUR * 5),
        summary.TimeRange(SLOT_0 + timedelta(hours=10), SLOT_0 + timedelta(hours=10) + HALF_HOUR * 2),
    ]

    assert summary.group_halfhours(starts) == expected


def test_unsorted_starts_are_sorted_before_formatting_ranges():
    starts = [SLOT_0 + timedelta(hours=10) + HALF_HOUR * n for n in range(2)]
    starts += [SLOT_0 + HALF_HOUR * n for n in range(5)]
    expected = [
        summary.TimeRange(SLOT_0, SLOT_0 + HALF_HOUR * 5),
        summary.TimeRange(SLOT_0 + timedelta(hours=10), SLOT_0 + timedelta(hours=10) + HALF_HOUR * 2),
    ]

    assert summary.group_halfhours(starts) == expected


@pytest.mark.parametrize(("count", "hidden"), [(10, 0), (12, 2)])
def test_ranges_beyond_the_limit_are_collapsed(count, hidden):
    ranges = summary.group_halfhours(SLOT_0 + timedelta(hours=n) for n in range(count))
    visible, _, collapsed = summary.ranges_as_markdown(ranges).partition("<details>")
    assert visible.count("- ") == count - hidden
    assert collapsed.count("- ") == hidden
    assert (f"{hidden} more" in collapsed) == (hidden > 0)


def test_summaries_are_added_to_the_file(tmp_path, monkeypatch):
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))
    summary.write_summary("## ✅ First")
    summary.write_summary("Second")
    assert path.read_text(encoding="utf-8") == "## ✅ First\nSecond\n"


def test_nothing_is_written_outside_github_actions(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    summary.write_summary("## ✅ First")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("retried", "note"),
    [
        ([], ""),
        (["error 1"], "\n\nRetried once: error 1."),
        (["error 1", "error 2"], "\n\nRetried 2 times: error 1; error 2."),
    ],
)
def test_retry_note_returns_correct_string(retried, note):
    assert summary.retry_note(retried) == note


@pytest.mark.parametrize(
    ("dt", "expected"),
    [
        (datetime(2026, 12, 21, 20, 7, tzinfo=UTC), datetime(2026, 12, 21, 20, 0, tzinfo=UTC)),
        (datetime(2026, 12, 21, 20, 37, tzinfo=UTC), datetime(2026, 12, 21, 20, 30, tzinfo=UTC)),
        (datetime(2026, 12, 21, 20, 0, tzinfo=UTC), datetime(2026, 12, 21, 20, 0, tzinfo=UTC)),
        (datetime(2026, 12, 21, 20, 30, tzinfo=UTC), datetime(2026, 12, 21, 20, 30, tzinfo=UTC)),
    ],
)
def test_start_of_half_hour_rounds_down_to_00_or_30(dt, expected):
    assert summary.start_of_halfhour(dt) == expected
