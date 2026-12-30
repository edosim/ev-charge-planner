"""Tests for analysis/realistic_savings.py

Tests that use `collector_url` and `analyst_url` need the local Postgres (see db/tests/db_fixtures.py) and are skipped without it.
"""

from datetime import UTC, date, datetime, time, timedelta

import pytest

from constants import UK
from helpers import HALF_HOUR, fill
from realistic_savings import Night, NightAsOf, NightSlot, group_nights, nights_as_of, skip_reason


def generate_nightasof(
    start: date,
    nights: int = 1,
    missing_actuals: tuple[datetime, ...] = (),
    missing_finals: tuple[datetime, ...] = (),
) -> list[NightAsOf]:
    """Generate a list of `NightAsOf` starting at `start` for n nights."""
    start_dt = datetime.combine(start, time(19, 0), tzinfo=UK)
    night_rows = []
    for night in range(nights):
        night_start = start_dt + timedelta(days=night)
        deadline = ((night_start + timedelta(days=1)).replace(hour=7)).astimezone(UTC)
        # Convert only after deadline
        night_start = night_start.astimezone(UTC)

        fetched_at = night_start - timedelta(minutes=23)
        age = timedelta(minutes=23)
        for s in range((deadline - night_start) // HALF_HOUR):
            slot_start = night_start + HALF_HOUR * s
            night_rows.append(
                NightAsOf(
                    night_start=night_start,
                    deadline=deadline,
                    fetched_at=fetched_at,
                    age=age,
                    slot_start=slot_start,
                    forecast=150,
                    actual=None if slot_start in missing_actuals else 130,
                    final_forecast=None if slot_start in missing_finals else 100,
                )
            )
    return night_rows


def test_one_normal_night_and_one_with_missing_actuals(collector_url, analyst_url):
    start = datetime(2026, 12, 16, 19, 0, tzinfo=UK)
    for day in (16, 17):
        fill(
            collector_url,
            datetime(2026, 12, day, 18, 37, tzinfo=UK),
            forecast_value=150,
            settled_until=datetime(2026, 12, day + 1, 3, 0, tzinfo=UK),
        )
    rows = nights_as_of(analyst_url, date(2026, 12, 16), date(2026, 12, 17))

    assert len(rows) == 48
    # one full row
    assert rows[0].fetched_at == datetime(2026, 12, 16, 18, 37, tzinfo=UK)
    assert rows[0].slot_start == start
    assert rows[0].forecast == 150
    assert rows[0].final_forecast == 100
    assert rows[0].actual == 130
    assert rows[0].age == timedelta(minutes=23)
    # one row with missing actual
    assert rows[47].slot_start == start + timedelta(days=1, hours=11, minutes=30)
    assert rows[47].forecast == 150
    assert rows[47].final_forecast is None  # not yet settled
    assert rows[47].actual is None


def test_no_snapshot_gives_one_row(analyst_url):

    rows = nights_as_of(analyst_url, date(2026, 12, 16), date(2026, 12, 16))

    assert len(rows) == 1
    assert rows[0].night_start == datetime(2026, 12, 16, 19, 0, tzinfo=UK).astimezone(UTC)
    assert rows[0].deadline == datetime(2026, 12, 17, 7, 0, tzinfo=UK).astimezone(UTC)
    for col in ("fetched_at", "age", "slot_start", "forecast", "actual", "final_forecast"):
        assert getattr(rows[0], col) is None


def test_snapshot_with_no_forecast_gives_one_row(collector_url, analyst_url):
    fill(
        collector_url,
        datetime(2026, 12, 16, 18, 37, tzinfo=UTC),
        slot_count=0,
        settled_until=datetime(2026, 12, 17, 3, 0, tzinfo=UTC),
    )

    rows = nights_as_of(analyst_url, date(2026, 12, 16), date(2026, 12, 16))

    assert len(rows) == 1
    assert rows[0].night_start == datetime(2026, 12, 16, 19, 0, tzinfo=UK).astimezone(UTC)
    assert rows[0].deadline == datetime(2026, 12, 17, 7, 0, tzinfo=UK).astimezone(UTC)
    assert rows[0].fetched_at == datetime(2026, 12, 16, 18, 37, tzinfo=UK).astimezone(UTC)
    assert rows[0].age == timedelta(minutes=23)
    for col in ("slot_start", "forecast", "actual", "final_forecast"):
        assert getattr(rows[0], col) is None


def test_group_nights_groups_good_rows():
    start = date(2026, 6, 1)
    night_rows = generate_nightasof(start, 3)

    nights = group_nights(night_rows)

    assert len(nights) == 3
    assert [n.night_start for n in nights] == [
        datetime(2026, 6, d, 19, 0, tzinfo=UK).astimezone(UTC) for d in range(1, 4)
    ]
    assert [n.deadline for n in nights] == [datetime(2026, 6, d, 7, 0, tzinfo=UK).astimezone(UTC) for d in range(2, 5)]
    assert [n.fetched_at for n in nights] == [
        datetime(2026, 6, d, 18, 37, tzinfo=UK).astimezone(UTC) for d in range(1, 4)
    ]
    assert [n.age for n in nights] == [timedelta(minutes=23)] * 3

    for n in nights:
        assert len(n.slots) == 24
        assert all([n.night_start <= s.slot_start < n.deadline for s in n.slots])


def test_group_nights_keeps_nights_with_snapshots_with_no_forecasts():
    night_start = datetime(2026, 12, 1, 19, 0, tzinfo=UK).astimezone(UTC)
    deadline = (night_start + timedelta(days=1)).replace(hour=7)
    fetched_at = night_start - timedelta(minutes=14)
    age = timedelta(minutes=14)

    night_rows = [
        NightAsOf(
            night_start=night_start,
            deadline=deadline,
            fetched_at=fetched_at,
            age=age,
            slot_start=None,
            forecast=None,
            actual=None,
            final_forecast=None,
        ),
    ]

    night_rows += generate_nightasof(date(2026, 12, 2))

    nights = group_nights(night_rows)

    assert len(nights) == 2
    assert [n.night_start for n in nights] == [
        datetime(2026, 12, d, 19, 0, tzinfo=UK).astimezone(UTC) for d in range(1, 3)
    ]
    assert [n.deadline for n in nights] == [datetime(2026, 12, d, 7, 0, tzinfo=UK).astimezone(UTC) for d in range(2, 4)]
    assert [n.fetched_at for n in nights] == [
        datetime(2026, 12, 1, 18, 46, tzinfo=UK).astimezone(UTC),
        datetime(2026, 12, 2, 18, 37, tzinfo=UK).astimezone(UTC),
    ]
    assert [n.age for n in nights] == [timedelta(minutes=14), timedelta(minutes=23)]

    assert nights[0].slots == []
    assert len(nights[1].slots) == 24


def test_group_nights_keeps_nights_with_no_snapshots():
    night_rows = [
        NightAsOf(
            night_start=datetime(2026, 12, 1, 19, 0, tzinfo=UK).astimezone(UTC),
            deadline=datetime(2026, 12, 2, 7, 0, tzinfo=UK).astimezone(UTC),
            fetched_at=None,
            age=None,
            slot_start=None,
            forecast=None,
            actual=None,
            final_forecast=None,
        ),
    ]

    night_rows += generate_nightasof(date(2026, 12, 2))

    nights = group_nights(night_rows)

    assert len(nights) == 2
    assert [n.night_start for n in nights] == [
        datetime(2026, 12, d, 19, 0, tzinfo=UK).astimezone(UTC) for d in range(1, 3)
    ]
    assert [n.deadline for n in nights] == [datetime(2026, 12, d, 7, 0, tzinfo=UK).astimezone(UTC) for d in range(2, 4)]
    assert [n.fetched_at for n in nights] == [None, datetime(2026, 12, 2, 18, 37, tzinfo=UK).astimezone(UTC)]
    assert [n.age for n in nights] == [None, timedelta(minutes=23)]

    assert nights[0].slots == []
    assert len(nights[1].slots) == 24


def test_group_nights_keeps_slots_with_missing_actuals_and_final_forecasts():
    night_rows = generate_nightasof(
        date(2026, 12, 1),
        2,
        missing_actuals=(datetime(2026, 12, 1, 23, 30, tzinfo=UK).astimezone(UTC),),
        missing_finals=(datetime(2026, 12, 3, 4, 30, tzinfo=UK).astimezone(UTC),),
    )

    nights = group_nights(night_rows)
    assert len(nights) == 2

    assert len(nights[0].slots) == 24
    assert len(nights[1].slots) == 24

    assert [s.actual for s in nights[0].slots] == [130] * 9 + [None] + [130] * 14
    assert [s.final_forecast for s in nights[1].slots] == [100] * 19 + [None] + [100] * 4


def generate_night(
    start: date = date(2026, 12, 16),
    age: timedelta | None = timedelta(minutes=59),
    n_slots: int = 24,
    missing_actuals: tuple[datetime, ...] = (),
    missing_finals: tuple[datetime, ...] = (),
):
    night_start = datetime.combine(start, time(19, 0), tzinfo=UK)
    deadline = ((night_start + timedelta(days=1)).replace(hour=7)).astimezone(UTC)
    night_start = night_start.astimezone(UTC)
    slots = []
    if age is None:
        fetched_at = None
    else:
        fetched_at = night_start - age
        # Slots can only exist if age is not None
        for s in range(n_slots):
            slot_start = night_start + HALF_HOUR * s
            slots.append(
                NightSlot(
                    slot_start=slot_start,
                    forecast=150,
                    actual=None if slot_start in missing_actuals else 130,
                    final_forecast=None if slot_start in missing_finals else 100,
                )
            )

    return Night(night_start=night_start, deadline=deadline, fetched_at=fetched_at, age=age, slots=slots)


@pytest.mark.parametrize(
    "night, reason",
    [
        (generate_night(date(2026, 12, 16), n_slots=24), None),  # GMT
        (generate_night(date(2027, 6, 16), n_slots=24), None),  # BST
        (generate_night(date(2027, 3, 27), n_slots=22), None),
        (
            generate_night(date(2027, 3, 27), n_slots=21),
            "Not enough slots are present on 27/03/2027. Expected 22, got 21.",
        ),
        (generate_night(date(2026, 10, 24), n_slots=26), None),
        (
            generate_night(date(2026, 10, 24), n_slots=25),
            "Not enough slots are present on 24/10/2026. Expected 26, got 25.",
        ),
    ],
)
def test_skip_reason_handles_different_n_slots_needed(night, reason):
    assert skip_reason(night) == reason


NIGHT_STRING = "16/12/2026"


@pytest.mark.parametrize(
    "night, reason",
    [
        (generate_night(age=None), f"There was no snapshot before 19:00 on {NIGHT_STRING}."),
        (
            generate_night(n_slots=0, age=timedelta(hours=1)),
            f"No usable forecast on {NIGHT_STRING}: the last snapshot was 1 h 00 min old.",
        ),
        (generate_night(n_slots=0), f"No usable forecast on {NIGHT_STRING}: the last snapshot was 59 min old."),
        (generate_night(n_slots=23), f"Not enough slots are present on {NIGHT_STRING}. Expected 24, got 23."),
        (
            generate_night(missing_actuals=(datetime(2026, 12, 17, 1, 0, tzinfo=UTC),)),
            f"Some slots had no actual values on {NIGHT_STRING}.",
        ),
        (
            generate_night(missing_finals=(datetime(2026, 12, 16, 23, 0, tzinfo=UTC),)),
            f"Some slots had no final forecast values on {NIGHT_STRING}.",
        ),
    ],
)
def test_skip_reason_skips_bad_nights(night, reason):
    assert skip_reason(night) == reason


def test_skip_reason_checks_missing_slots_before_missing_actuals_or_final_forecasts():
    first = generate_night(n_slots=5, missing_actuals=(datetime(2026, 12, 16, 20, 0, tzinfo=UTC),))
    second = generate_night(n_slots=5, missing_finals=(datetime(2026, 12, 16, 20, 0, tzinfo=UTC),))
    reason = f"Not enough slots are present on {NIGHT_STRING}. Expected 24, got 5."

    assert skip_reason(first) == reason
    assert skip_reason(second) == reason
