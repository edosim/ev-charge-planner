"""Functions for fetching and storing a forecast_snapshot, used in `collect.py`"""

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import sys
import time
from typing import Any

import httpx
import psycopg
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from common import db_is_transient, with_retries
from neso import fetch_body, http_is_transient
from schemas import ForecastResponse, Slot
from summary import (
    HALF_HOUR, failure_summary, fmt_duration, fmt_halfhour, fmt_moment,
    group_halfhours, ranges_as_markdown, retry_note, write_summary,
)

EXPECTED_SLOTS = 96                   # 48 hours, from the half-hour in progress
MAX_SHORTFALL = timedelta(hours=6)    # normal responses end up to 2 h 30 min early (excluding outage started on 17 Dec)

# must match values in db/migrations/004_snapshot_trigger.sql,
# tested by ./tests/test_forecast.py::test_triggered_by_values_match_the_database_check
TRIGGERED_BY_VALUES = ("manual", "schedule", "cron-job.org")

INSERT_SNAPSHOT = """
INSERT INTO forecast_snapshot (fetched_at, runner, slot_count, first_slot, triggered_by)
VALUES (%(fetched_at)s, %(runner)s, %(slot_count)s, %(first_slot)s, %(triggered_by)s)
ON CONFLICT (runner, fetched_at) DO NOTHING
RETURNING snapshot_id
"""

INSERT_RAW = """
INSERT INTO forecast_raw (snapshot_id, body)
VALUES (%s, %s)
"""

INSERT_VALUE = """
INSERT INTO forecast_value (snapshot_id, slot_start, forecast)
VALUES (%s, %s, %s)
"""


def store_snapshot(
    conn: psycopg.Connection,
    fetched_at: datetime,
    body: Any,
    slots: list[Slot],
    *,
    runner: str,
    triggered_by: str,
) -> int | None:
    """Save one snapshot, its raw body and its slots in one transaction.

    `slots` may be empty: the snapshot is then stored with its raw body only.
    Returns the new snapshot_id, or None if this snapshot was already stored.
    """
    with conn.transaction():
        row = conn.execute(
            INSERT_SNAPSHOT,
            {
                "fetched_at": fetched_at,
                "runner": runner,
                "slot_count": len(slots),
                "first_slot": slots[0].start if slots else None,
                "triggered_by": triggered_by,
            },
        ).fetchone()
        if row is None:  # ON CONFLICT skipped the insert
            return None
        snapshot_id: int = row[0]
        conn.execute(INSERT_RAW, (snapshot_id, Jsonb(body)))
        with conn.cursor() as cur:
            cur.executemany(INSERT_VALUE, [(snapshot_id, s.start, s.forecast) for s in slots])
        return snapshot_id


def missing_halfhours(fetched_at: datetime, slots: list[Slot]) -> list[datetime]:
    """The expected half-hours that aren't in `slots`."""
    first = fetched_at.replace(minute=fetched_at.minute // 30 * 30, second=0, microsecond=0)
    expected = [first + HALF_HOUR * n for n in range(EXPECTED_SLOTS)]
    saved = {s.start for s in slots}
    return [t for t in expected if t not in saved]


def stored_summary(
    run: str, fetched_at: datetime, snapshot_id: int, slots: list[Slot], nulls: list[datetime]
) -> str:
    """The run page for a stored forecast. `nulls` are the half-hours the API sent without a forecast."""
    missing = missing_halfhours(fetched_at, slots)
    shortfall = HALF_HOUR * len(missing)
    look = shortfall > MAX_SHORTFALL or not set(nulls).isdisjoint(missing)

    saved = f"Saved {EXPECTED_SLOTS - len(missing)} of {EXPECTED_SLOTS} expected slots"
    if missing:
        saved += f" ({fmt_duration(shortfall)} short)"
    lines = [
        "## ⚠️ Forecast stored, some missing" if look else "## ✅ Forecast stored",
        "",
        run,
        "",
        f"- Snapshot {snapshot_id}, {fmt_halfhour(slots[0].start)} to {fmt_halfhour(slots[-1].end)}",
        f"- {saved}",
    ]
    if look:
        lines += ["", "Missing:", "", ranges_as_markdown(group_halfhours(missing))]
    return "\n".join(lines)


def rejected_summary(run: str, problem: str) -> str:
    """The run page for a response that was kept raw only. `problem` is a reason, then any details."""
    reason, _, details = problem.partition("\n")
    lines = ["## ❌ Forecast rejected", "", run, "", f"{reason} The raw body was kept."]
    if details:
        lines += ["", "<details><summary>Details</summary>", "", "```text", details, "```", "", "</details>"]
    return "\n".join(lines)


def collect_forecast(
    database_url: str,
    *,
    runner: str,
    triggered_by: str,
    now: datetime | None = None,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Fetch the forecast and store it. Returns the exit code."""
    # Taken once and reused by every retry, so a retried insert hits ON CONFLICT.
    fetched_at = now or datetime.now(timezone.utc)

    run = f"{fmt_moment(fetched_at)}, by `{runner}`, triggered by `{triggered_by}`."
    retried: list[str] = []

    with failure_summary("Forecast not stored", run, "The request to NESO"):
        body = with_retries(
            lambda: fetch_body(fetched_at, transport), http_is_transient, "Forecast request", sleep, retried
        )

    # Validate with the app's own models. A body that fails is still stored (raw only),
    # and the run then fails so the problem is reported.
    problem = None
    try:
        all_slots = ForecastResponse.model_validate(body).data
    except ValidationError as exc:
        all_slots = []
        problem = f"The response failed validation.\n{exc}"

    # Keep every slot with a forecast, including those after a missing one.
    slots = [s for s in all_slots if s.intensity.forecast is not None]
    missing = [s.start for s in all_slots if s.intensity.forecast is None]
    if missing:
        times = ", ".join(f"{t:%Y-%m-%d %H:%M}" for t in missing)
        print(f"Warning: skipped {len(missing)} slot(s) without a forecast: {times} UTC",
              file=sys.stderr)
    if problem is None and not slots:
        problem = "The API returned no slots with a forecast."

    def save() -> int | None:
        with psycopg.connect(database_url, autocommit=True, connect_timeout=15) as conn:
            return store_snapshot(conn, fetched_at, body, slots, runner=runner, triggered_by=triggered_by)

    with failure_summary("Forecast not stored", run, "The database write"):
        snapshot_id = with_retries(save, db_is_transient, "Database write", sleep, retried)
    if snapshot_id is None:
        print(f"Snapshot fetched at {fetched_at:%Y-%m-%d %H:%M:%S} UTC was already stored.")
    elif slots:
        print(
            f"Stored snapshot {snapshot_id}: {len(slots)} slots "
            f"from {slots[0].start:%Y-%m-%d %H:%M} UTC."
        )
    else:
        print(f"Stored snapshot {snapshot_id} with its raw body only.")

    # The snapshot is committed by now, so a mistake in a summary can't lose it.
    if problem:
        print(problem, file=sys.stderr)
        write_summary(rejected_summary(run, problem) + retry_note(retried))
        return 1
    if snapshot_id is None:
        write_summary(f"## ✅ Forecast already stored\n\n{run}" + retry_note(retried))
    else:
        write_summary(stored_summary(run, fetched_at, snapshot_id, slots, missing) + retry_note(retried))
    return 0
