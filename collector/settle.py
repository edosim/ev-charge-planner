"""Settling: fetch the last 7 days of actual values and final forecasts, and store the new or revised ones."""

import sys
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Literal, Self

import httpx
import psycopg
from psycopg.rows import class_row
from pydantic import BaseModel, ConfigDict, model_validator

from common import db_is_transient, with_retries
from neso import fetch_settled, http_is_transient
from schemas import Slot
from summary import (
    HALF_HOUR,
    MAX_RANGES_SHOWN,
    failure_summary,
    fmt_halfhour,
    fmt_moment,
    group_halfhours,
    ranges_as_markdown,
    retry_note,
    start_of_halfhour,
    write_summary,
)

SETTLE_LOOKBACK = timedelta(days=7)  # catches late-published actuals and several missed runs

# Append-only: a row is added only for a slot that is new, or whose actual or
# final forecast differs from its latest stored version. Every part of the WITH
# sees the table as it was before the statement, so `compared` isn't affected by
# `inserted`, and the final SELECT reports what each half-hour was before the insert.
SETTLE_QUERY = """
WITH incoming AS (
    SELECT *
    FROM unnest(%(starts)s::timestamptz[], %(actuals)s::smallint[], %(finals)s::smallint[])
           AS n(slot_start, actual, final_forecast)
),
compared AS (
    SELECT n.slot_start, n.actual, n.final_forecast,
           l.actual         AS old_actual,
           l.final_forecast AS old_final_forecast,
           CASE
               WHEN l.slot_start IS NULL THEN 'new'
               WHEN (l.actual, l.final_forecast) IS DISTINCT FROM (n.actual, n.final_forecast) THEN 'revised'
               ELSE 'unchanged'
           END AS change
    FROM incoming n
    LEFT JOIN settled_latest l USING (slot_start)
),
inserted AS (
    INSERT INTO settled_slot (slot_start, fetched_at, actual, final_forecast)
    SELECT slot_start, %(fetched_at)s, actual, final_forecast
    FROM compared
    WHERE change <> 'unchanged'
)
SELECT slot_start, change, old_actual, actual, old_final_forecast, final_forecast
FROM compared
ORDER BY slot_start
"""


class SettledResponse(BaseModel):
    """NESO's response to `/intensity/{from}/{to}`, as used by settle.
    Unlike `ForecastResponse` in the backend, gaps between slots are allowed.
    Half-hours must still be in order and not overlap.
    """

    data: list[Slot]

    # gaps are allowed. settle keeps no raw body, so it stores what it can and reports the rest as missing.
    @model_validator(mode="after")
    def check_ordered_and_not_overlapping(self) -> Self:
        """Check that slots are ordered and not overlapping in time."""
        for previous, current in zip(self.data[:-1], self.data[1:], strict=True):
            if previous.end > current.start:
                raise ValueError(
                    "Slots must be ordered and not overlap. The slot starting at "
                    f"{previous.start:%Y-%m-%d %H:%M} UTC ends at {previous.end:%Y-%m-%d %H:%M} UTC, "
                    f"which is later than the next slot starting at {current.start:%Y-%m-%d %H:%M} UTC"
                )
        return self


class SettledSlot(BaseModel):
    """One row of SETTLE_QUERY: an incoming half-hour, compared with its latest stored version."""

    model_config = ConfigDict(frozen=True)

    slot_start: datetime
    change: Literal["new", "revised", "unchanged"]
    old_actual: int | None  # None when the half-hour is new
    actual: int
    old_final_forecast: int | None
    final_forecast: int | None


def store_settled(conn: psycopg.Connection, fetched_at: datetime, slots: list[Slot]) -> list[SettledSlot]:
    """Append the slots whose actual or final forecast is new or changed.

    One statement, so it is all or nothing on its own.
    Returns every slot, labelled new, revised or unchanged.
    """
    with conn.cursor(row_factory=class_row(SettledSlot)) as cur:
        return cur.execute(
            SETTLE_QUERY,
            {
                "fetched_at": fetched_at,
                "starts": [s.start for s in slots],
                "actuals": [s.intensity.actual for s in slots],
                "finals": [s.intensity.forecast for s in slots],
            },
        ).fetchall()


def expected_halfhours(fetched_at: datetime, newest: datetime) -> list[datetime]:
    """Half-hours from the one the look-back window starts in, up to the newest one received.

    `/intensity/{from}/{to}` also returns the half-hour that `from` falls in, so it is expected.
    The list stops at `newest`, as the health check's does: NESO publishes an actual a few
    minutes after its half-hour ends, so a run just after :00 or :30 may not have the latest one yet.
    """
    first = start_of_halfhour(fetched_at - SETTLE_LOOKBACK)
    return [first + HALF_HOUR * n for n in range((newest - first) // HALF_HOUR + 1)]


def fmt_change(old: int | None, new: int | None) -> str:
    """A value that may have changed, e.g. '120 → 125', '110' or 'none'."""

    def show(value: int | None) -> str:
        return "none" if value is None else str(value)

    return show(new) if old == new else f"{show(old)} → {show(new)}"


def settled_summary(run: str, fetched_at: datetime, settled: list[SettledSlot]) -> str:
    """The run page for a settle run: counts, any missing half-hours, then the revisions."""
    newest = max(s.slot_start for s in settled)
    expected = expected_halfhours(fetched_at, newest)
    received = {s.slot_start for s in settled}
    missing = [t for t in expected if t not in received]
    counts = Counter(s.change for s in settled)
    revised = [s for s in settled if s.change == "revised"]

    lines = [
        "## ⚠️ Actuals settled, some missing" if missing else "## ✅ Actuals settled",
        "",
        run,
        "",
        f"- Window: {fmt_halfhour(expected[0])} to {fmt_halfhour(newest + HALF_HOUR)}",
        f"- Newest actual: {fmt_halfhour(newest)}",
        "",
        "| Half-hours | Count |",
        "|---|---|",
        f"| Expected in the window | {len(expected)} |",
        f"| Received with an actual | {len(settled)} |",
        f"| New | {counts['new']} |",
        f"| Revised | {counts['revised']} |",
        f"| Unchanged | {counts['unchanged']} |",
    ]
    if missing:
        lines += ["", "Missing:", "", ranges_as_markdown(group_halfhours(missing))]
    if revised:
        table = ["| Half-hour | Actual | Final forecast |", "|---|---|---|"]
        table += [
            f"| {fmt_halfhour(s.slot_start)} | {fmt_change(s.old_actual, s.actual)} "
            f"| {fmt_change(s.old_final_forecast, s.final_forecast)} |"
            for s in revised
        ]
        if len(revised) > MAX_RANGES_SHOWN:
            # GitHub only renders Markdown inside <details> after a blank line.
            table = [f"<details><summary>{len(revised)} revisions</summary>", "", *table, "", "</details>"]
        lines += ["", "Revisions:", "", *table]
    return "\n".join(lines)


def settle(
    database_url: str,
    *,
    now: datetime | None = None,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Fetch the last 7 days and store new or revised actuals. Returns the exit code."""
    fetched_at = now or datetime.now(UTC)
    run = f"Fetched {fmt_moment(fetched_at)}."
    retried: list[str] = []

    with failure_summary("Actuals not settled", run, "The request to NESO"):
        body = with_retries(
            lambda: fetch_settled(fetched_at, SETTLE_LOOKBACK, transport),
            http_is_transient,
            "Settled request",
            sleep,
            retried,
        )

    with failure_summary("Actuals not settled", run, "Checking the response"):
        all_slots = SettledResponse.model_validate(body).data

    # The half-hour in progress has no actual yet.
    slots = [s for s in all_slots if s.intensity.actual is not None]
    if not slots:
        print("The API returned no slots with an actual value.", file=sys.stderr)
        write_summary(
            f"## ❌ No actuals to settle\n\n{run}\n\nThe API returned no slots with an actual value."
            + retry_note(retried)
        )
        return 1

    def save() -> list[SettledSlot]:
        with psycopg.connect(database_url, autocommit=True, connect_timeout=15) as conn:
            return store_settled(conn, fetched_at, slots)

    with failure_summary("Actuals not settled", run, "The database write"):
        settled = with_retries(save, db_is_transient, "Database write", sleep, retried)
    counts = Counter(s.change for s in settled)
    print(
        f"Settled {len(settled)} slots with an actual value "
        f"from {slots[0].start:%Y-%m-%d %H:%M} to {slots[-1].end:%Y-%m-%d %H:%M} UTC: "
        f"{counts['new']} new, {counts['revised']} revised, {counts['unchanged']} unchanged."
    )
    write_summary(settled_summary(run, fetched_at, settled) + retry_note(retried))
    return 0
