"""Tests for analysis/realistic_savings.py

Tests that use `collector_url` and `analyst_url` need the local Postgres (see db/tests/db_fixtures.py) and are skipped without it.
"""

import random
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta

import pytest

import realistic_savings
from constants import UK
from helpers import HALF_HOUR, fill, generate_slots
from realistic_savings import (
    Night,
    NightAsOf,
    NightSlot,
    group_nights,
    main,
    night_emissions,
    nights_as_of,
    print_results,
    skip_reason,
    slots_from,
)
from schemas import Slot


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


def generate_night(
    start=date(2026, 12, 16),
    age: timedelta | None = timedelta(minutes=59),
    forecasts: int | Sequence[int] = 24,
    actuals: int | Sequence[int | None] = 24,
    final_forecasts: int | Sequence[int | None] = 24,
) -> Night:
    """Generate a night starting at 7pm UK time on `start` with deadline at 7 am UK time the next day. `forecasts`, `actuals`, `final_forecasts` should be an int (number of slots with values of 150, 130 and 100, respectively).
    `fetched_at` is calculated from age if age is not None, otherwise it is also None."""
    night_start = datetime.combine(start, time(19, 0), tzinfo=UK)
    deadline = ((night_start + timedelta(days=1)).replace(hour=7)).astimezone(UTC)
    night_start = night_start.astimezone(UTC)
    if age is None:
        fetched_at = None
        return Night(night_start=night_start, deadline=deadline, fetched_at=None, age=age, slots=[])

    if isinstance(forecasts, int):
        forecasts = [150] * forecasts
    if isinstance(actuals, int):
        actuals = [130] * actuals
    if isinstance(final_forecasts, int):
        final_forecasts = [100] * final_forecasts

    fetched_at = night_start - age
    slots: list[NightSlot] = []

    for i, (f, a, ff) in enumerate(zip(forecasts, actuals, final_forecasts, strict=True)):
        s = night_start + HALF_HOUR * i
        slots.append(NightSlot(slot_start=s, forecast=f, actual=a, final_forecast=ff))
    return Night(night_start=night_start, deadline=deadline, fetched_at=fetched_at, age=age, slots=slots)


def get_smallest_window(nums: list, n: int) -> int:
    """Gets the first index of the first smallest window. Equivalent to continuous mode when slots are counted fully."""

    current_sum = sum(nums[:n])
    min_sum = current_sum
    min_sum_idx = 0

    for i in range(1, len(nums) + 1 - n):
        current_sum = current_sum - nums[i - 1] + nums[i + n - 1]
        if current_sum < min_sum:
            min_sum = current_sum
            min_sum_idx = i
    return min_sum_idx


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


@pytest.mark.parametrize(
    "night, reason",
    [
        (generate_night(date(2026, 12, 16)), None),  # GMT
        (generate_night(date(2027, 6, 16)), None),  # BST
        (generate_night(date(2027, 3, 27), forecasts=22, actuals=22, final_forecasts=22), None),
        (
            generate_night(date(2027, 3, 27), forecasts=21, actuals=21, final_forecasts=21),
            "Not enough slots are present on 27/03/2027. Expected 22, got 21.",
        ),
        (generate_night(date(2026, 10, 24), forecasts=26, actuals=26, final_forecasts=26), None),
        (
            generate_night(date(2026, 10, 24), forecasts=25, actuals=25, final_forecasts=25),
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
            generate_night(age=timedelta(hours=1), forecasts=0, actuals=0, final_forecasts=0),
            f"No usable forecast on {NIGHT_STRING}: the last snapshot was 1 h 00 min old.",
        ),
        (
            generate_night(forecasts=0, actuals=0, final_forecasts=0),
            f"No usable forecast on {NIGHT_STRING}: the last snapshot was 59 min old.",
        ),
        (
            generate_night(forecasts=23, actuals=23, final_forecasts=23),
            f"Not enough slots are present on {NIGHT_STRING}. Expected 24, got 23.",
        ),
        (
            generate_night(actuals=[130] * 10 + [None] + [130] * 13),
            f"Some slots had no actual values on {NIGHT_STRING}.",
        ),
        (
            generate_night(final_forecasts=[100] * 2 + [None] + [100] * 21),
            f"Some slots had no final forecast values on {NIGHT_STRING}.",
        ),
    ],
)
def test_skip_reason_skips_bad_nights(night, reason):
    assert skip_reason(night) == reason


def test_skip_reason_checks_missing_slots_before_missing_actuals_or_final_forecasts():
    first = generate_night(forecasts=5, actuals=[None] * 5, final_forecasts=5)
    second = generate_night(forecasts=5, actuals=5, final_forecasts=[None] * 5)
    reason = f"Not enough slots are present on {NIGHT_STRING}. Expected 24, got 5."

    assert skip_reason(first) == reason
    assert skip_reason(second) == reason


@pytest.mark.parametrize("source, value", [("forecast", 150), ("actual", 130), ("final_forecast", 100)])
def test_slots_from_returns_slots_from_right_source(source, value):
    night = generate_night()
    expected = [Slot.model_validate(s) for s in generate_slots(datetime(2026, 12, 16, 19, 0, tzinfo=UTC), [value] * 24)]
    assert slots_from(night, source) == expected


def test_night_emissions_gives_correct_emissions_in_continuous_mode():
    forecasts = [100] + [50] * 8 + [200] * 14 + [20]
    final_forecasts = [100] * 3 + [50] * 8 + [200] * 12 + [20]
    actuals = [100] * 5 + [50] * 8 + [200] * 10 + [20]

    night = generate_night(forecasts=forecasts, actuals=actuals, final_forecasts=final_forecasts)

    night_emission = night_emissions(night, "continuous")

    assert night_emission.charge_now == pytest.approx(sum(actuals[:8]) * 3.5 / 1000)
    assert night_emission.realistic == pytest.approx(
        sum(actuals[1:9]) * 3.5 / 1000,
    )
    assert night_emission.final_forecast == pytest.approx(sum(actuals[3:11]) * 3.5 / 1000)
    assert night_emission.perfect == pytest.approx(50 * 8 * 3.5 / 1000)


def test_night_emissions_gives_correct_emissions_in_discrete_mode():
    forecasts = [50, 100, 150] * 8
    final_forecasts = [150, 50, 100] * 8
    actuals = [100, 150, 50] * 8

    night = generate_night(forecasts=forecasts, actuals=actuals, final_forecasts=final_forecasts)

    night_emission = night_emissions(night, "discrete")

    assert night_emission.charge_now == pytest.approx(sum(actuals[:8]) * 3.5 / 1000)
    assert night_emission.realistic == pytest.approx(100 * 8 * 3.5 / 1000)
    assert night_emission.final_forecast == pytest.approx(150 * 8 * 3.5 / 1000)
    assert night_emission.perfect == pytest.approx(50 * 8 * 3.5 / 1000)


@pytest.mark.parametrize("seed", range(100))
def test_night_emissions_gives_correct_emissions_in_discrete_mode_with_random_values(seed):
    rng = random.Random(seed)
    forecasts = [rng.randint(20, 40) for _ in range(24)]
    final_forecasts = [rng.randint(20, 40) for _ in range(24)]
    actuals = [rng.randint(20, 40) for _ in range(24)]

    night = generate_night(forecasts=forecasts, actuals=actuals, final_forecasts=final_forecasts)

    night_emission = night_emissions(night, "discrete")

    realistic_emissions = (
        sum([item for _, item in sorted(zip(forecasts, actuals, strict=True), key=lambda p: p[0])][:8]) * 3.5 / 1000
    )
    final_forecast_emissions = (
        sum([item for _, item in sorted(zip(final_forecasts, actuals, strict=True), key=lambda p: p[0])][:8])
        * 3.5
        / 1000
    )
    actual_emissions = sum(sorted(actuals)[:8]) * 3.5 / 1000

    assert night_emission.charge_now == pytest.approx(sum(actuals[:8]) * 3.5 / 1000)
    assert night_emission.realistic == pytest.approx(realistic_emissions)
    assert night_emission.final_forecast == pytest.approx(final_forecast_emissions)
    assert night_emission.perfect == pytest.approx(actual_emissions)


@pytest.mark.parametrize("seed", range(100))
def test_night_emissions_gives_correct_emissions_in_continuous_mode_with_random_values(seed):
    rng = random.Random(seed)
    forecasts = [rng.randint(20, 40) for _ in range(24)]
    final_forecasts = [rng.randint(20, 40) for _ in range(24)]
    actuals = [rng.randint(20, 40) for _ in range(24)]

    night = generate_night(forecasts=forecasts, actuals=actuals, final_forecasts=final_forecasts)

    night_emission = night_emissions(night, "continuous")

    realistic_i = get_smallest_window(forecasts, 8)
    final_forecast_i = get_smallest_window(final_forecasts, 8)
    actuals_i = get_smallest_window(actuals, 8)

    realistic_emissions = sum(actuals[realistic_i : realistic_i + 8]) * 3.5 / 1000
    final_forecast_emissions = sum(actuals[final_forecast_i : final_forecast_i + 8]) * 3.5 / 1000
    actual_emissions = sum(actuals[actuals_i : actuals_i + 8]) * 3.5 / 1000

    assert night_emission.charge_now == pytest.approx(sum(actuals[:8]) * 3.5 / 1000)
    assert night_emission.realistic == pytest.approx(realistic_emissions)
    assert night_emission.final_forecast == pytest.approx(final_forecast_emissions)
    assert night_emission.perfect == pytest.approx(actual_emissions)


NOW = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def run_main(monkeypatch, capsys):
    """Run main on made-up nights, without a database, and return the lines it prints."""

    def run(nights):
        monkeypatch.setenv("DATABASE_URL", "not used")
        monkeypatch.setattr(realistic_savings, "nights_as_of", lambda url, start, end: [])
        monkeypatch.setattr(realistic_savings, "group_nights", lambda rows: nights)
        main("2026-12-16", "2026-12-31", now=NOW)
        return capsys.readouterr().out.splitlines()

    return run


def test_main_calculates_totals_and_savings(run_main):
    first = generate_night(
        date(2026, 12, 16),
        actuals=[200] * 8 + [150] * 8 + [50] * 8,
        # discrete picks the eight 40s: 4 at 150 and 4 at 50. continuous picks the 8 at 150
        forecasts=[90] * 8 + [40, 60] * 8,
        # both modes pick the eight 10s: 2 at 150 and 6 at 50
        final_forecasts=[90] * 14 + [10] * 8 + [90] * 2,
    )
    # every plan emits the same: 28 kWh at 300 is 8.4 kg
    second = generate_night(date(2026, 12, 17), actuals=[300] * 24)

    lines = run_main([first, second])

    assert lines[lines.index("Discrete mode (2 nights)") + 4 :][:4] == [
        "Charge now            14.0      7.00",
        "Realistic             11.2      5.60       2.8      1.40   20.0%",
        "Final forecast        10.5      5.25       3.5      1.75   25.0%",
        "Perfect                9.8      4.90       4.2      2.10   30.0%",
    ]
    assert lines[lines.index("Continuous mode (2 nights)") + 4 :] == [
        "Charge now            14.0      7.00",
        "Realistic             12.6      6.30       1.4      0.70   10.0%",
        "Final forecast        10.5      5.25       3.5      1.75   25.0%",
        "Perfect                9.8      4.90       4.2      2.10   30.0%",
    ]


def test_main_with_the_database(monkeypatch, collector_url, analyst_url, capsys):
    """One usable night, one without a snapshot, one without actuals and one that is too recent."""
    monkeypatch.setenv("DATABASE_URL", analyst_url)
    fill(
        collector_url,
        datetime(2026, 12, 21, 18, 37, tzinfo=UK),
        settled_until=datetime(2026, 12, 22, 6, 30, tzinfo=UK),
    )
    # skip 22 Dec
    for day in (23, 24):
        fill(collector_url, datetime(2026, 12, day, 18, 37, tzinfo=UK), settled_until=None)

    main("2026-12-21", "2026-12-24", now=NOW)

    lines = capsys.readouterr().out.splitlines()
    assert lines[:9] == [
        "Carbon saved by planning with the forecast at 19:00, compared with charging from 19:00",
        "Charge:    28 kWh at 7 kW, done by 07:00 (UK time)",
        "Nights:    21/12/2026 to 23/12/2026",
        "Used:      1 of 3",
        "Left out:  1 newer nights, because their actual values can still change",
        "",
        "Skipped:",
        "  - No usable forecast on 22/12/2026: the last snapshot was 24 h 23 min old.",
        "  - Some slots had no actual values on 23/12/2026.",
    ]
    assert "Discrete mode (1 nights)" in lines
    assert "Continuous mode (1 nights)" in lines


def test_main_uses_nights_that_ended_at_least_8_days_ago(run_main):
    last_used = generate_night(date(2026, 12, 23))  # ends on 24 December, 8 days before NOW
    too_recent = generate_night(date(2026, 12, 24))

    lines = run_main([last_used, too_recent])

    assert "Nights:    23/12/2026 to 23/12/2026" in lines
    assert "Used:      1 of 1" in lines
    assert "Left out:  1 newer nights, because their actual values can still change" in lines


def test_main_with_only_recent_nights(run_main):
    lines = run_main([generate_night(date(2026, 12, 24))])
    assert lines == ["No nights to analyse: they all ended less than 8 days ago."]


def test_main_with_every_night_skipped(run_main):
    lines = run_main([generate_night(date(2026, 12, 16), age=None)])

    assert "Used:      0 of 1" in lines
    assert lines[-1] == "Every night was skipped."


def test_main_does_not_mention_skipped_or_left_out_nights_when_there_are_none(run_main):
    lines = run_main([generate_night(date(2026, 12, 16))])

    assert "Used:      1 of 1" in lines
    assert not [line for line in lines if line.startswith(("Left out", "Skipped"))]


def test_main_without_database_url(monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)

    main("2026-12-16", "2026-12-31", now=NOW)

    expected = "Analysis failed. Set DATABASE_URL to the database analyst connection string.\n"
    assert capsys.readouterr().out == expected


def test_print_results_shows_a_negative_saving(capsys):
    print_results("discrete", charge_now=10.0, plans={"Realistic": 11.0}, n_nights=2)

    last_line = capsys.readouterr().out.splitlines()[-1]
    assert last_line == "Realistic             11.0      5.50      -1.0     -0.50  -10.0%"
