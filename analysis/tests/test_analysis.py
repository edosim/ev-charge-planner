"""Test for split_dates_by_num_days, all_present, enough_slots and main in analysis script"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import pytest

import savings_analysis
from savings_analysis import UK, all_present, enough_slots, main, split_dates_by_num_days
from schemas import Slot

START_DATE = datetime(2026, 9, 1)
END_DATE = datetime(2026, 10, 1)
NUM_DAYS = 13
HALF_HOUR = timedelta(minutes=30)


# ---- helpers ----
def to_datetime(dates: list[tuple[str, str]]) -> list[tuple[datetime, datetime]]:
    return [
        (datetime.strptime(d[0], "%Y-%m-%dT%H:%M:%SZ"), datetime.strptime(d[1], "%Y-%m-%dT%H:%M:%SZ")) for d in dates
    ]


def slot(start, forecast, actual=None):
    """One slot in the API's JSON format."""
    end = start + timedelta(minutes=30)
    return {
        "from": f"{start:%Y-%m-%dT%H:%MZ}",
        "to": f"{end:%Y-%m-%dT%H:%MZ}",
        "intensity": {"forecast": forecast, "actual": actual, "index": "moderate"},
    }


def generate_slots(start: datetime, forecasts: int | Sequence[int | None]) -> list[Slot]:
    """Generate consecutive slots. `forecasts` should be an int (number of slots with forecast 150)
    or a sequence of forecast values."""
    if isinstance(forecasts, int):
        return [Slot.model_validate(slot(start + HALF_HOUR * n, 150)) for n in range(forecasts)]
    return [Slot.model_validate(slot(start + HALF_HOUR * n, f)) for n, f in enumerate(forecasts)]


# ----- split_dates_by_num_days ----


def test_each_chunk_at_most_num_days_long():
    dates = to_datetime(split_dates_by_num_days(START_DATE, END_DATE, NUM_DAYS))
    for date in dates:
        assert date[1] - date[0] <= timedelta(days=NUM_DAYS)


def test_gaps_are_1_minute_long():
    dates = to_datetime(split_dates_by_num_days(START_DATE, END_DATE, NUM_DAYS))
    for i in range(len(dates) - 1):
        assert dates[i + 1][0] - dates[i][1] == timedelta(minutes=1)


def test_chunks_cover_full_range():
    dates = to_datetime(split_dates_by_num_days(START_DATE, END_DATE, NUM_DAYS))
    assert dates[0][0].date() == START_DATE.date()
    assert dates[-1][1].date() == END_DATE.date()


@pytest.mark.parametrize(
    "start_date, end_date, expected",
    [
        (datetime(2026, 9, 1), datetime(2026, 9, 1) + timedelta(days=NUM_DAYS), 1),
        (datetime(2026, 9, 1), datetime(2026, 9, 1) + timedelta(days=2 * NUM_DAYS), 2),
    ],
)
def test_multiples_of_num_days(start_date, end_date, expected):
    dates = split_dates_by_num_days(start_date, end_date, NUM_DAYS)
    assert len(dates) == expected


# --------- all_present ----------------


@pytest.mark.parametrize(
    "values,  expected",
    [
        ([0, 1, 2], [0, 1, 2]),  # nothing missing: return list
        ([0, None, 2], None),  # values missing: return None
        ([None, None], None),  # all values missing: return None
        ([], None),  # no values: return None
    ],
)
def test_all_present(values, expected):
    assert all_present(values) == expected


# --- enough_slots ---


@pytest.mark.parametrize(
    "n_slots, expected",
    [
        (22, True),  # 11 hours: 7 pm GMT to 7 am BST
        (21, False),  # 10.30 hours: 7 pm GMT to 6.30 am BST
        (24, True),  # 12 hours: 7 pm GMT to 8 am BST
    ],
)
def test_enough_slots_handles_spring_clock_change(n_slots, expected):
    start = datetime(2027, 3, 27, 19, 0, tzinfo=UK).astimezone(UTC)
    deadline = datetime(2027, 3, 28, 7, 0, tzinfo=UK).astimezone(UTC)

    slots = generate_slots(start, n_slots)
    assert enough_slots(slots, start, deadline) is expected


@pytest.mark.parametrize(
    "n_slots, expected",
    [
        (24, False),  # 12 hours: 7 pm BST to 6 am GMT
        (26, True),  # 13 hours: 7 pm BST to 7 am GMT
    ],
)
def test_enough_slots_handles_autumn_clock_change(n_slots, expected):
    start = datetime(2026, 10, 24, 19, 0, tzinfo=UK).astimezone(UTC)
    deadline = datetime(2026, 10, 25, 7, 0, tzinfo=UK).astimezone(UTC)

    slots = generate_slots(start, n_slots)
    assert enough_slots(slots, start, deadline) is expected


@pytest.mark.parametrize(
    "n_slots, expected",
    [
        (23, False),  # 11.5 hours: 7 pm to 6.30 am
        (24, True),  # 12 hours: 7 pm to 7 am
    ],
)
def test_enough_slots_on_normal_days(n_slots, expected):
    for month in (6, 12):
        start = datetime(2026, month, 24, 19, 0, tzinfo=UK).astimezone(UTC)
        deadline = datetime(2026, month, 25, 7, 0, tzinfo=UK).astimezone(UTC)

        slots = generate_slots(start, n_slots)
        assert enough_slots(slots, start, deadline) is expected


@pytest.mark.parametrize("missing_idx", [0, 12, 23])
def test_enough_slots_catches_missing_slots(missing_idx):
    start = datetime(2026, 12, 24, 19, 0, tzinfo=UK).astimezone(UTC)
    deadline = datetime(2026, 12, 25, 7, 0, tzinfo=UK).astimezone(UTC)

    slots = [s for i, s in enumerate(generate_slots(start, 24)) if i != missing_idx]
    assert enough_slots(slots, start, deadline) is False


def test_enough_slots_catches_empty_list():
    start = datetime(2026, 12, 24, 19, 0, tzinfo=UK).astimezone(UTC)
    deadline = datetime(2026, 12, 25, 7, 0, tzinfo=UK).astimezone(UTC)

    assert enough_slots([], start, deadline) is False


# --- main ---


def test_main_handles_good_nights_and_one_with_missing_forecast(capsys, monkeypatch):

    start = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    slots = [Slot.model_validate(slot(start + HALF_HOUR * n, 150, 130)) for n in range(96)]

    start = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    forecasts = [150] * 24 + [None] + [150] * 23
    slots += [Slot.model_validate(slot(start + HALF_HOUR * n, f, 130)) for n, f in enumerate(forecasts)]

    monkeypatch.setattr(savings_analysis, "fetch_forecast", lambda *args: slots)
    main("2026-12-01", "2026-12-04")
    out = capsys.readouterr().out.splitlines()

    assert out[0] == "Carbon saved between 01/12/2026 and 04/12/2026 (3.0 days) compared to charging immediately."
    assert out[2] == "---- Discrete mode ----"
    assert (
        out[3]
        == out[12]
        == "Nights starting on 03/12/2026 were skipped because a half-hour was missing, or a forecast or actual was null."
    )

    # only two nights: 28 * 150 = 4,200 g/day
    assert out[4] == "Predicted emissions: 8.400 kg (4.200 kg/day)"


def test_main_handles_good_nights_and_one_with_null_actual(capsys, monkeypatch):
    start = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    slots = [Slot.model_validate(slot(start + HALF_HOUR * n, 150, 130)) for n in range(96)]

    start = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    actuals = [130] * 14 + [None] + [130] * 33
    slots += [Slot.model_validate(slot(start + HALF_HOUR * n, 150, a)) for n, a in enumerate(actuals)]

    monkeypatch.setattr(savings_analysis, "fetch_forecast", lambda *args: slots)
    main("2026-12-01", "2026-12-04")
    out = capsys.readouterr().out.splitlines()

    assert out[0] == "Carbon saved between 01/12/2026 and 04/12/2026 (3.0 days) compared to charging immediately."
    assert out[2] == "---- Discrete mode ----"
    assert (
        out[3]
        == out[12]
        == "Nights starting on 03/12/2026 were skipped because a half-hour was missing, or a forecast or actual was null."
    )

    # only two nights: 28 * 150 = 4,200 g/day
    assert out[4] == "Predicted emissions: 8.400 kg (4.200 kg/day)"


def test_main_skips_a_night_with_a_missing_half_hour(capsys, monkeypatch):
    start = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    slots = [Slot.model_validate(slot(start + HALF_HOUR * n, 150, 130)) for n in range(3 * 48)]
    missing = datetime(2026, 12, 4, 0, 0, tzinfo=UTC)
    slots = [s for s in slots if s.start != missing]

    monkeypatch.setattr(savings_analysis, "fetch_forecast", lambda *args: slots)
    main("2026-12-01", "2026-12-04")
    out = capsys.readouterr().out

    assert out.count("Nights starting on 03/12/2026 were skipped") == 2  # once per mode
    assert out.count("Predicted emissions: 8.400 kg (4.200 kg/day)") == 2
