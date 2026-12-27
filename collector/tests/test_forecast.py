"""Tests for forecast.py: validating and storing a snapshot, its raw body and its slots.

Tests that use `collector_url` need the local Postgres (see conftest.py) and are skipped without it.
"""

from datetime import timedelta

import httpx
import psycopg
import pytest

import forecast
from helpers import HALF_HOUR, NOW, RESPONSE, SLOT_0, SLOT_1, SLOT_2, fake_api, generate_slots, ok, slot
from schemas import ForecastResponse

RESPONSE_WITH_GAP = {"data": [slot(SLOT_0, 150), slot(SLOT_1, None), slot(SLOT_2, 130)]}
INVALID_RESPONSE = {"data": [{"to": "2026-12-14T22:00Z"}]}  # missing "from" and "intensity"


def stored(url):
    """Everything the collector stored: snapshots, values and raw bodies."""
    with psycopg.connect(url) as conn:
        return (
            conn.execute(
                "SELECT fetched_at, runner, triggered_by, slot_count, first_slot FROM forecast_snapshot"
            ).fetchall(),
            conn.execute("SELECT slot_start, forecast FROM forecast_value ORDER BY slot_start").fetchall(),
            conn.execute("SELECT body FROM forecast_raw").fetchall(),
        )


def test_stores_snapshot_slots_and_raw_body(collector_url):
    transport, _ = fake_api(ok())
    assert (
        forecast.collect_forecast(
            collector_url,
            runner="test",
            triggered_by="cron-job.org",
            now=NOW,
            transport=transport,
        )
        == 0
    )

    snapshots, values, raws = stored(collector_url)
    assert snapshots == [(NOW, "test", "cron-job.org", 2, SLOT_0)]
    assert values == [(SLOT_0, 150), (SLOT_1, 140)]
    assert raws == [(RESPONSE,)]


def test_slots_after_a_missing_forecast_are_stored(collector_url, capsys):
    transport, _ = fake_api(ok(RESPONSE_WITH_GAP))
    assert (
        forecast.collect_forecast(
            collector_url,
            runner="test",
            triggered_by="manual",
            now=NOW,
            transport=transport,
        )
        == 0
    )
    assert f"skipped 1 slot(s) without a forecast: {SLOT_1:%Y-%m-%d %H:%M}" in capsys.readouterr().err

    snapshots, values, raws = stored(collector_url)
    assert snapshots == [(NOW, "test", "manual", 2, SLOT_0)]
    assert values == [(SLOT_0, 150), (SLOT_2, 130)]
    assert raws == [(RESPONSE_WITH_GAP,)]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (INVALID_RESPONSE, "failed validation"),
        ({"data": [slot(SLOT_0, 150), slot(SLOT_2, 130)]}, "failed validation"),  # 22:30 missing
        ({"data": [slot(SLOT_0, None)]}, "no slots with a forecast"),
        ({"data": []}, "no slots with a forecast"),
    ],
)
def test_unusable_response_is_kept_raw_and_the_run_fails(collector_url, capsys, body, message):
    transport, requests = fake_api(ok(body))
    assert (
        forecast.collect_forecast(
            collector_url,
            runner="test",
            triggered_by="manual",
            now=NOW,
            transport=transport,
        )
        == 1
    )
    assert message in capsys.readouterr().err
    assert len(requests) == 1  # bad data is not retried

    snapshots, values, raws = stored(collector_url)
    assert snapshots == [(NOW, "test", "manual", 0, None)]
    assert values == []
    assert raws == [(body,)]


def test_same_snapshot_twice_is_stored_once(collector_url):
    slots = ForecastResponse.model_validate(RESPONSE).data

    with psycopg.connect(collector_url, autocommit=True) as conn:
        first = forecast.store_snapshot(conn, NOW, RESPONSE, slots, runner="test", triggered_by="manual")
        second = forecast.store_snapshot(conn, NOW, RESPONSE, slots, runner="test", triggered_by="manual")

    assert first is not None
    assert second is None
    snapshots, values, raws = stored(collector_url)
    assert (len(snapshots), len(values), len(raws)) == (1, 2, 1)


def test_other_runner_at_same_time_is_a_separate_snapshot(collector_url):
    slots = ForecastResponse.model_validate(RESPONSE).data

    with psycopg.connect(collector_url, autocommit=True) as conn:
        first = forecast.store_snapshot(conn, NOW, RESPONSE, slots, runner="github-actions", triggered_by="schedule")
        second = forecast.store_snapshot(conn, NOW, RESPONSE, slots, runner="manual", triggered_by="manual")
    assert first is not None
    assert second is not None
    assert len(stored(collector_url)[0]) == 2


def test_triggered_by_values_match_the_database_check(collector_url):
    with psycopg.connect(collector_url) as conn:
        check = conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'triggered_by_known'"
        ).fetchone()
    assert check is not None
    # Expected: "CHECK ((triggered_by = ANY (ARRAY['manual'::text, 'schedule'::text, 'cron-job.org'::text])))"
    assert set(check[0].split("'")[1::2]) == set(forecast.TRIGGERED_BY_VALUES)


# --- Summary markdown ---


def split_slots(raw):
    """Parse slots as collect_forecast does. Those with a forecast, and the start times of those without."""
    all_slots = ForecastResponse.model_validate({"data": raw}).data
    return (
        [s for s in all_slots if s.intensity.forecast is not None],
        [s.start for s in all_slots if s.intensity.forecast is None],
    )


RUN = "NOW, by RUNNER, triggered by TRIGGER."
FULL_RESPONSE = {"data": generate_slots(SLOT_0, 96)}
RESPONSE_WITH_NULL = {"data": generate_slots(SLOT_0, [150] * 10 + [None] + [140] * (96 - 11))}

STORED = "## ✅ Forecast stored"
SOME_MISSING = "## ⚠️ Forecast stored, some missing"


@pytest.mark.parametrize(
    ("slots", "heading"),
    [
        (generate_slots(SLOT_0, 96), STORED),
        (generate_slots(SLOT_0 - HALF_HOUR, 97), STORED),  # with extra past slot
        (generate_slots(SLOT_0, 84), STORED),  # exactly 6h short
        (generate_slots(SLOT_0, 83), SOME_MISSING),  # just over 6 h
        (generate_slots(SLOT_0, 10), SOME_MISSING),  # well over 6 h
        (RESPONSE_WITH_NULL["data"], SOME_MISSING),  # null in the middle
        (generate_slots(SLOT_0 - HALF_HOUR, [None] + [150] * 96), STORED),  # null in extra past slot
    ],
)
def test_stored_summary_has_the_right_heading(slots, heading):
    lines = forecast.stored_summary(RUN, NOW, 1234, *split_slots(slots)).splitlines()

    assert lines[0] == heading


@pytest.mark.parametrize(
    ("slots", "gap"),
    [
        (generate_slots(SLOT_0, 96), []),  # All slots
        (
            generate_slots(SLOT_0, [150] * 10 + [None] + [140] * (96 - 11)),
            [SLOT_0 + 10 * HALF_HOUR],
        ),  # None in the middle
        (generate_slots(SLOT_0 - HALF_HOUR, [None] + [150] * 96), []),  # None in extra past slot
        (generate_slots(SLOT_0, [150] * 95 + [None]), [SLOT_0 + 95 * HALF_HOUR]),  # None at the end
    ],
)
def test_missing_halfhours_are_found(slots, gap):
    slots, _ = split_slots(slots)

    assert forecast.missing_halfhours(NOW, slots) == gap


def test_missing_halfhours_behaves_the_same_at_00_and_30_past_the_hour():
    slots, _ = split_slots(generate_slots(SLOT_0 + HALF_HOUR, [150] * 10 + [None] + [140] * (96 - 11)))

    assert forecast.missing_halfhours(NOW + HALF_HOUR, slots) == [SLOT_0 + (10 + 1) * HALF_HOUR]


def test_summary_shows_neso_503_failure_and_error_is_raised(tmp_path, monkeypatch):
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))
    transport, _ = fake_api(httpx.Response(503))

    with pytest.raises(httpx.HTTPStatusError):
        forecast.collect_forecast(
            "host=invalid.invalid",
            runner="test",
            triggered_by="cron-job.org",
            now=NOW,
            transport=transport,
            sleep=lambda s: None,
        )
    messages = [
        "❌ Forecast not stored",
        "Mon 14 Dec 2026, 22:07 UTC, by `test`, triggered by `cron-job.org`.",
        "The request to NESO failed: HTTP 503",
    ]
    for message in messages:
        assert message in path.read_text(encoding="utf-8")


def test_summary_does_not_show_operational_error_message(tmp_path, monkeypatch):
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))
    transport, _ = fake_api(ok())

    with pytest.raises(psycopg.OperationalError, match="invalid.invalid"):
        forecast.collect_forecast(
            "host=invalid.invalid",
            runner="test",
            triggered_by="cron-job.org",
            now=NOW,
            transport=transport,
            sleep=lambda s: None,
        )

    messages = ["❌ Forecast not stored", "The database write failed: OperationalError."]
    text = path.read_text(encoding="utf-8")
    for message in messages:
        assert message in text
    assert "invalid.invalid" not in text


def test_each_outcome_writes_its_heading(collector_url, tmp_path, monkeypatch):
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))

    runs = [
        (FULL_RESPONSE, NOW),
        (FULL_RESPONSE, NOW),  # same time, already stored
        (INVALID_RESPONSE, NOW),
        (RESPONSE_WITH_NULL, NOW + timedelta(seconds=1)),
    ]
    for body, now in runs:
        transport, _ = fake_api(ok(body=body))
        forecast.collect_forecast(
            collector_url,
            runner="test",
            triggered_by="cron-job.org",
            now=now,
            transport=transport,
            sleep=lambda s: None,
        )

    lines = path.read_text(encoding="utf-8").splitlines()
    headings = [line for line in lines if line.startswith("## ")]
    assert headings == [
        "## ✅ Forecast stored",
        "## ✅ Forecast already stored",
        "## ❌ Forecast rejected",
        "## ⚠️ Forecast stored, some missing",
    ]


def test_broken_summary_does_not_affect_write_to_database(collector_url, monkeypatch):
    def fail_if_called(*args, **kwargs):
        raise AssertionError("broken summary")

    monkeypatch.setattr(forecast, "stored_summary", fail_if_called)

    transport, _ = fake_api(ok(body=FULL_RESPONSE))
    with pytest.raises(AssertionError, match="broken summary"):
        forecast.collect_forecast(
            collector_url,
            runner="test",
            triggered_by="cron-job.org",
            now=NOW,
            transport=transport,
            sleep=lambda s: None,
        )

    snapshots, values, raws = stored(collector_url)
    assert snapshots == [(NOW, "test", "cron-job.org", 96, SLOT_0)]
    assert len(values) == 96
    assert raws == [(FULL_RESPONSE,)]


@pytest.mark.parametrize(
    ("raw", "covered", "saved"),
    [
        (generate_slots(SLOT_0, 96), "14 Dec 22:00 to 16 Dec 22:00", "Saved 96 of 96 expected slots"),
        (
            generate_slots(SLOT_0 - HALF_HOUR, 97),  # the extra past slot isn't counted
            "14 Dec 21:30 to 16 Dec 22:00",
            "Saved 96 of 96 expected slots",
        ),
        (
            generate_slots(SLOT_0, 91),
            "14 Dec 22:00 to 16 Dec 19:30",
            "Saved 91 of 96 expected slots (2 h 30 min short)",
        ),
    ],
)
def test_stored_summary_shows_what_was_saved(raw, covered, saved):
    slots, nulls = split_slots(raw)
    lines = forecast.stored_summary(RUN, NOW, 1234, slots, nulls).splitlines()

    assert RUN in lines
    assert f"- Snapshot 1234, {covered}" in lines
    assert f"- {saved}" in lines


def test_missing_ranges_are_listed_only_with_a_warning():
    warning = forecast.stored_summary(RUN, NOW, 1234, *split_slots(generate_slots(SLOT_0, 80)))
    fine = forecast.stored_summary(RUN, NOW, 1234, *split_slots(generate_slots(SLOT_0, 91)))

    assert warning.endswith("Missing:\n\n- 16 Dec 14:00 to 16 Dec 22:00 (16 half-hours)")
    assert "Missing:" not in fine


def test_rejected_summary_shows_the_reason_and_details():
    text = forecast.rejected_summary(RUN, "The response failed validation.\nField required")

    assert RUN in text
    assert "The response failed validation. The raw body was kept." in text
    assert "<details>" in text
    assert "Field required" in text


def test_rejected_summary_without_details_has_no_details_block():
    text = forecast.rejected_summary(RUN, "The API returned no slots with a forecast.")

    assert "The API returned no slots with a forecast. The raw body was kept." in text
    assert "<details>" not in text


def test_summary_mentions_a_request_retry(collector_url, tmp_path, monkeypatch):
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))

    transport, _ = fake_api(httpx.Response(503), ok(FULL_RESPONSE))
    assert (
        forecast.collect_forecast(
            collector_url,
            runner="test",
            triggered_by="cron-job.org",
            now=NOW,
            transport=transport,
            sleep=lambda s: None,
        )
        == 0
    )

    lines = path.read_text(encoding="utf-8").splitlines()

    assert lines[0] == STORED
    assert lines[-1] == "Retried once: Forecast request failed (HTTP 503)."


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

    transport, _ = fake_api(ok(FULL_RESPONSE))
    assert (
        forecast.collect_forecast(
            collector_url,
            runner="test",
            triggered_by="cron-job.org",
            now=NOW,
            transport=transport,
            sleep=lambda s: None,
        )
        == 0
    )

    lines = path.read_text(encoding="utf-8").splitlines()

    assert lines[0] == STORED
    assert lines[-1] == "Retried once: Database write failed (OperationalError)."
    snapshots, values, _ = stored(collector_url)
    assert len(snapshots) == 1 and len(values) == 96
