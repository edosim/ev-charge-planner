"""Tests for settle.py: storing new and revised actuals for the last 7 days.

Tests that use `collector_url` need the local Postgres (see conftest.py) and are skipped without it.
"""

from datetime import UTC, datetime, timedelta

import httpx
import psycopg
import pytest
from pydantic import ValidationError

import neso
import settle
from helpers import fake_api, ok, slot
from summary import HALF_HOUR, fmt_halfhour, start_of_halfhour

# --- Test SettledResponse ---
INTENSITY = {"forecast": 150, "actual": 140, "index": "moderate"}
DATA = [
    {"from": "2026-10-27T12:00Z", "to": "2026-10-27T12:30Z", "intensity": INTENSITY},
    {"from": "2026-10-27T12:30Z", "to": "2026-10-27T13:00Z", "intensity": INTENSITY},
    {"from": "2026-10-27T13:00Z", "to": "2026-10-27T13:30Z", "intensity": INTENSITY},
    # half-hour gap
    {"from": "2026-10-27T14:00Z", "to": "2026-10-27T14:30Z", "intensity": INTENSITY},
    # overlapping slot
    {"from": "2026-10-27T14:15Z", "to": "2026-10-27T14:45Z", "intensity": INTENSITY},
    # earlier slot
    {"from": "2026-10-27T11:00Z", "to": "2026-10-27T11:30Z", "intensity": INTENSITY},
    # repeated slot
    {"from": "2026-10-27T12:30Z", "to": "2026-10-27T13:00Z", "intensity": INTENSITY},
]


def test_settled_response_accepts_api_format_and_gap():
    data = settle.SettledResponse.model_validate({"data": DATA[:4]}).data
    assert len(data) == 4


def test_settled_response_rejects_overlapping_slots():
    with pytest.raises(ValidationError, match="must be ordered"):
        settle.SettledResponse.model_validate({"data": DATA[:5]})


def test_settled_response_rejects_slots_not_in_chronological_order():
    with pytest.raises(ValidationError, match="must be ordered"):
        settle.SettledResponse.model_validate({"data": DATA[:4] + [DATA[5]]})


def test_settled_response_rejects_repeated_slots():
    with pytest.raises(ValidationError, match="must be ordered"):
        settle.SettledResponse.model_validate({"data": DATA[:4] + [DATA[6]]})


# --- test settle ---
SETTLE_NOW = datetime(2026, 12, 15, 3, 17, tzinfo=UTC)
PAST_0 = datetime(2026, 12, 15, 2, 0, tzinfo=UTC)
PAST_1 = PAST_0 + HALF_HOUR
PAST_2 = PAST_0 + HALF_HOUR * 2  # in progress at 03:17: no actual yet

SETTLED = {"data": [slot(PAST_0, 150, 148), slot(PAST_1, 140, 145), slot(PAST_2, 130)]}


def settled_rows(url):
    """Every version stored in settled_slot, oldest first for each half-hour."""
    with psycopg.connect(url) as conn:
        return conn.execute(
            "SELECT slot_start, fetched_at, actual, final_forecast FROM settled_slot ORDER BY slot_start, fetched_at"
        ).fetchall()


def test_fetch_settled_asks_for_the_last_7_days():
    transport, requests = fake_api(ok(SETTLED))
    assert neso.fetch_settled(SETTLE_NOW, settle.SETTLE_LOOKBACK, transport) == SETTLED
    past_7days = SETTLE_NOW - timedelta(days=7)
    assert requests[0].url.path == f"/intensity/{past_7days:%Y-%m-%dT%H:%MZ}/{SETTLE_NOW:%Y-%m-%dT%H:%MZ}"


def test_settle_without_actuals_exits_with_1_before_touching_the_database(capsys):
    transport, _ = fake_api(ok({"data": [slot(PAST_2, 130)]}))
    # "host=invalid.invalid" would return an OperationalError if it connects to the database
    # before validating the slots
    assert settle.settle("host=invalid.invalid", now=SETTLE_NOW, transport=transport) == 1
    assert "no slots with an actual" in capsys.readouterr().err


def test_settle_stores_slots_that_have_an_actual(collector_url, capsys):
    transport, _ = fake_api(ok(SETTLED))
    assert settle.settle(collector_url, now=SETTLE_NOW, transport=transport) == 0
    assert (
        "Settled 2 slots with an actual value "
        "from 2026-12-15 02:00 to 2026-12-15 03:00 UTC: "
        "2 new, 0 revised, 0 unchanged."
    ) in capsys.readouterr().out

    assert settled_rows(collector_url) == [
        (PAST_0, SETTLE_NOW, 148, 150),
        (PAST_1, SETTLE_NOW, 145, 140),
    ]


def test_settle_again_with_the_same_values_adds_nothing(collector_url, capsys):
    transport, _ = fake_api(ok(SETTLED))
    assert settle.settle(collector_url, now=SETTLE_NOW, transport=transport) == 0
    assert settle.settle(collector_url, now=SETTLE_NOW + timedelta(days=1), transport=transport) == 0
    assert "0 new, 0 revised, 2 unchanged" in capsys.readouterr().out
    assert len(settled_rows(collector_url)) == 2


@pytest.mark.parametrize(
    "revised",
    [
        slot(PAST_1, 140, 147),  # actual revised
        slot(PAST_1, 139, 145),  # final forecast revised
    ],
)
def test_settle_keeps_both_versions_of_a_revised_slot(collector_url, capsys, revised):
    later = SETTLE_NOW + timedelta(days=1)
    first, _ = fake_api(ok(SETTLED))
    second, _ = fake_api(ok({"data": [slot(PAST_0, 150, 148), revised]}))

    assert settle.settle(collector_url, now=SETTLE_NOW, transport=first) == 0
    assert settle.settle(collector_url, now=later, transport=second) == 0

    assert "0 new, 1 revised, 1 unchanged" in capsys.readouterr().out

    rows = settled_rows(collector_url)
    assert [r for r in rows if r[0] == PAST_0] == [(PAST_0, SETTLE_NOW, 148, 150)]  # unchanged: one version
    past_1 = [r for r in rows if r[0] == PAST_1]
    assert [r[1] for r in past_1] == [SETTLE_NOW, later]  # two versions

    with psycopg.connect(collector_url) as conn:
        latest = conn.execute(
            "SELECT actual, final_forecast FROM settled_latest WHERE slot_start = %s", (PAST_1,)
        ).fetchone()
    intensity = revised["intensity"]
    assert latest == (intensity["actual"], intensity["forecast"])


@pytest.mark.parametrize(
    ("before", "after", "change"),
    [
        (None, None, "unchanged"),  # still no final forecast
        (None, 150, "revised"),  # a final forecast appears
        (150, None, "revised"),  # a final forecast disappears
    ],
)
def test_a_missing_final_forecast_is_compared_as_a_value(collector_url, before, after, change):
    first = settle.SettledResponse.model_validate({"data": [slot(PAST_0, before, 148)]}).data
    second = settle.SettledResponse.model_validate({"data": [slot(PAST_0, after, 148)]}).data

    with psycopg.connect(collector_url, autocommit=True) as conn:
        settle.store_settled(conn, SETTLE_NOW, first)
        settled = settle.store_settled(conn, SETTLE_NOW + timedelta(days=1), second)

    assert [s.change for s in settled] == [change]
    assert len(settled_rows(collector_url)) == (1 if change == "unchanged" else 2)


def test_store_settled_labels_each_half_hour(collector_url):
    later = SETTLE_NOW + timedelta(days=1)
    first = settle.SettledResponse.model_validate({"data": [slot(PAST_0, 150, 148), slot(PAST_1, 140, 145)]}).data
    second = settle.SettledResponse.model_validate(
        {"data": [slot(PAST_0, 150, 148), slot(PAST_1, 140, 147), slot(PAST_2, 130, 131)]}
    ).data

    with psycopg.connect(collector_url, autocommit=True) as conn:
        settle.store_settled(conn, SETTLE_NOW, first)
        settled = settle.store_settled(conn, later, second)

    assert [(s.slot_start, s.change, s.old_actual, s.actual) for s in settled] == [
        (PAST_0, "unchanged", 148, 148),
        (PAST_1, "revised", 145, 147),
        (PAST_2, "new", None, 131),
    ]
    assert len(settled_rows(collector_url)) == 4  # 2 first, then the revision and the new one


@pytest.mark.parametrize(
    ("fetched_at", "newest", "first", "count"),
    [
        # newest is the latest returned slot
        (SETTLE_NOW, PAST_1, datetime(2026, 12, 8, 3, 0, tzinfo=UTC), 336),
        # fetched_now past the half hour
        (datetime(2026, 12, 15, 3, 47, tzinfo=UTC), PAST_2, datetime(2026, 12, 8, 3, 30, tzinfo=UTC), 336),
        # newest is before the latest returned slot
        (SETTLE_NOW, PAST_0, datetime(2026, 12, 8, 3, 0, tzinfo=UTC), 335),
        # run exactly on the hour
        (datetime(2026, 12, 15, 3, 0, tzinfo=UTC), PAST_1, datetime(2026, 12, 8, 3, 0, tzinfo=UTC), 336),
    ],
)
def test_expected_halfhours_are_correct(fetched_at, newest, first, count):
    expected = settle.expected_halfhours(fetched_at, newest)

    assert len(expected) == count
    assert expected[0] == first
    assert expected[-1] == newest


# --- Summary markdown ---

RUN = "Fetched NOW."


def good_full_week(fetched_at, newest) -> list[settle.SettledSlot]:
    """Generate a week of unchanged `SettledSlot`s as would be returned from the `SETTLE_QUERY`
    SQL query. The last 24 hours are new. Uses `expected_halfhours` to generate the slots.
    """

    expected = settle.expected_halfhours(fetched_at, newest)
    slots = []
    for slot_start in expected:
        if slot_start > start_of_halfhour(fetched_at) - timedelta(days=1, minutes=30):
            change = "new"
        else:
            change = "unchanged"
        slots.append(
            settle.SettledSlot(
                slot_start=slot_start,
                change=change,
                old_actual=140,
                actual=140,
                old_final_forecast=150,
                final_forecast=150,
            )
        )
    return slots


def test_settled_summary_of_a_normal_run_is_correct():
    settled = good_full_week(SETTLE_NOW, PAST_1)

    lines = settle.settled_summary(RUN, SETTLE_NOW, settled).splitlines()

    assert lines[0] == "## ✅ Actuals settled"
    assert lines[2] == RUN
    # Window
    assert fmt_halfhour(datetime(2026, 12, 8, 3, 0, tzinfo=UTC)) in lines[4]
    assert fmt_halfhour(datetime(2026, 12, 15, 3, 0, tzinfo=UTC)) in lines[4]

    assert lines[5] == f"- Newest actual: {fmt_halfhour(PAST_1)}"
    # here settled and expected are the same
    assert lines[9] == f"| Expected in the window | {len(settled)} |"
    assert lines[10] == f"| Received with an actual | {len(settled)} |"
    assert lines[11] == "| New | 48 |"
    assert lines[12] == "| Revised | 0 |"
    assert lines[13] == f"| Unchanged | {len(settled) - 48} |"
    # No missing or revised
    assert lines[13] == lines[-1]


def test_summary_shows_a_whole_day_missing_correctly():
    settled = good_full_week(SETTLE_NOW, PAST_1)
    # remove 10 Dec
    settled = [s for s in settled if s.slot_start.day != 10]

    lines = settle.settled_summary(RUN, SETTLE_NOW, settled).splitlines()

    assert lines[0] == "## ⚠️ Actuals settled, some missing"
    assert lines[2] == RUN

    assert lines[5] == f"- Newest actual: {fmt_halfhour(PAST_1)}"
    assert lines[9] == f"| Expected in the window | {len(settled) + 48} |"
    assert lines[10] == f"| Received with an actual | {len(settled)} |"
    assert lines[11] == "| New | 48 |"
    assert lines[12] == "| Revised | 0 |"
    assert lines[13] == f"| Unchanged | {len(settled) - 48} |"
    assert lines[15] == "Missing:"
    assert lines[17] == "- 10 Dec 00:00 to 11 Dec 00:00 (48 half-hours)"
    # No revised
    assert lines[17] == lines[-1]


def test_summary_writes_revisions():
    settled = good_full_week(SETTLE_NOW, PAST_1)
    # add 3 changes
    settled[50] = settled[50].model_copy(update={"change": "revised", "old_actual": 100})
    settled[80] = settled[80].model_copy(update={"change": "revised", "final_forecast": 100})
    settled[90] = settled[90].model_copy(update={"change": "revised", "old_actual": None})

    lines = settle.settled_summary(RUN, SETTLE_NOW, settled).splitlines()

    assert lines[0] == "## ✅ Actuals settled"

    assert lines[11] == "| New | 48 |"
    assert lines[12] == "| Revised | 3 |"
    assert lines[13] == f"| Unchanged | {len(settled) - 51} |"

    assert "Missing:" not in lines

    assert lines[15] == "Revisions:"
    assert lines[17] == "| Half-hour | Actual | Final forecast |"
    assert "| 100 → 140 | 150 |" in lines[19]
    assert "| 140 | 150 → 100 |" in lines[20]
    assert "| none → 140 | 150 |" in lines[21]


def test_summary_collapses_revisions():
    settled = good_full_week(SETTLE_NOW, PAST_1)

    for i in range(40, 62, 2):  # 11 non-consecutive slots
        settled[i] = settled[i].model_copy(update={"change": "revised", "old_actual": 100})

    lines = settle.settled_summary(RUN, SETTLE_NOW, settled).splitlines()

    assert "<details><summary>11 revisions</summary>" in lines


def test_summary_shows_neso_503_failure_and_error_is_raised(tmp_path, monkeypatch):
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))

    transport, _ = fake_api(httpx.Response(503))
    with pytest.raises(httpx.HTTPStatusError):
        settle.settle(
            "host=invalid.invalid",
            now=SETTLE_NOW,
            transport=transport,
            sleep=lambda s: None,
        )

    messages = [
        "## ❌ Actuals not settled",
        "Fetched Tue 15 Dec 2026, 03:17 UTC",
        "The request to NESO failed: HTTP 503",
    ]
    for message in messages:
        assert message in path.read_text(encoding="utf-8")


def test_summary_shows_validation_failure_and_raises_error(tmp_path, monkeypatch):
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))

    transport, _ = fake_api(ok({"data": [{"to": "2026-12-15T02:00Z"}]}))
    with pytest.raises(ValidationError):
        settle.settle(
            "host=invalid.invalid",
            now=SETTLE_NOW,
            transport=transport,
            sleep=lambda s: None,
        )

    messages = [
        "## ❌ Actuals not settled",
        "Fetched Tue 15 Dec 2026, 03:17 UTC",
        "Checking the response failed: ValidationError",
    ]
    for message in messages:
        assert message in path.read_text(encoding="utf-8")


def test_summary_does_not_show_operational_error_message(tmp_path, monkeypatch):
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))
    transport, _ = fake_api(ok(SETTLED))

    with pytest.raises(psycopg.OperationalError, match="invalid.invalid"):
        settle.settle(
            "host=invalid.invalid",
            now=SETTLE_NOW,
            transport=transport,
            sleep=lambda s: None,
        )

    messages = ["❌ Actuals not settled", "The database write failed: OperationalError."]

    text = path.read_text(encoding="utf-8")
    for message in messages:
        assert message in text
    assert "invalid.invalid" not in text


def test_summary_shows_no_actuals_were_received(tmp_path, monkeypatch):
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))
    transport, _ = fake_api(ok())

    assert (
        settle.settle(
            "host=invalid.invalid",
            now=SETTLE_NOW,
            transport=transport,
            sleep=lambda s: None,
        )
        == 1
    )

    messages = ["❌ No actuals to settle", "The API returned no slots with an actual value."]

    text = path.read_text(encoding="utf-8")
    for message in messages:
        assert message in text


def test_settle_writes_summary(collector_url, tmp_path, monkeypatch):
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))

    transport, _ = fake_api(ok(SETTLED))

    assert (
        settle.settle(
            collector_url,
            now=SETTLE_NOW,
            transport=transport,
            sleep=lambda s: None,
        )
        == 0
    )

    assert "## ⚠️ Actuals settled, some missing" in path.read_text(encoding="utf-8")


def test_summary_mentions_a_request_retry(collector_url, tmp_path, monkeypatch):
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))

    transport, _ = fake_api(httpx.Response(503), ok(SETTLED))
    assert (
        settle.settle(
            collector_url,
            now=SETTLE_NOW,
            transport=transport,
            sleep=lambda s: None,
        )
        == 0
    )

    lines = path.read_text(encoding="utf-8").splitlines()

    assert lines[0] == "## ⚠️ Actuals settled, some missing"
    assert lines[-1] == "Retried once: Settled request failed (HTTP 503)."


def test_summary_mentions_a_database_retry(collector_url, tmp_path, monkeypatch):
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

    transport, _ = fake_api(ok(SETTLED))
    assert (
        settle.settle(
            collector_url,
            now=SETTLE_NOW,
            transport=transport,
            sleep=lambda s: None,
        )
        == 0
    )

    lines = path.read_text(encoding="utf-8").splitlines()

    assert lines[0] == "## ⚠️ Actuals settled, some missing"
    assert lines[-1] == "Retried once: Database write failed (OperationalError)."

    assert len(settled_rows(collector_url)) == 2


def test_settle_response_with_gaps_is_accepted(collector_url, tmp_path, monkeypatch):
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))

    response = {"data": [slot(PAST_0 - HALF_HOUR, 150, 148), slot(PAST_1, 140, 130)]}
    transport, _ = fake_api(ok(response))

    assert settle.settle(collector_url, now=SETTLE_NOW, transport=transport) == 0
    rows = settled_rows(collector_url)
    assert len(rows) == 2
    assert [r[0] for r in rows] == [PAST_0 - HALF_HOUR, PAST_1]

    messages = [
        "## ⚠️ Actuals settled, some missing",
        "Missing:",
        "- 15 Dec 02:00 to 15 Dec 02:30 (1 half-hour)",
    ]
    for message in messages:
        assert message in path.read_text(encoding="utf-8")
