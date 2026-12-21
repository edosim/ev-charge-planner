"""Settling: fetch the last 7 days of actual values and final forecasts, and store the new or revised ones."""

import sys
import time
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Literal

import httpx
import psycopg
from pydantic import BaseModel, ConfigDict
from psycopg.rows import class_row

from common import db_is_transient, with_retries
from neso import fetch_settled, http_is_transient
from schemas import ForecastResponse, Slot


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


class SettledSlot(BaseModel):
    """One row of SETTLE_QUERY: an incoming half-hour, compared with its latest stored version."""

    model_config = ConfigDict(frozen=True)

    slot_start: datetime
    change: Literal["new", "revised", "unchanged"]
    old_actual: int | None              # None when the half-hour is new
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


def settle(
    database_url: str,
    *,
    now: datetime | None = None,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Fetch the last 7 days and store new or revised actuals. Returns the exit code."""
    fetched_at = now or datetime.now(timezone.utc)

    body = with_retries(
        lambda: fetch_settled(fetched_at, SETTLE_LOOKBACK, transport), http_is_transient, "Settled request", sleep
    )
    # A response the app's models reject raises ValidationError, so the run fails.
    all_slots = ForecastResponse.model_validate(body).data

    # The half-hour in progress has no actual yet.
    slots = [s for s in all_slots if s.intensity.actual is not None]
    if not slots:
        print("The API returned no slots with an actual value.", file=sys.stderr)
        return 1

    def save() -> list[SettledSlot]:
        with psycopg.connect(database_url, autocommit=True, connect_timeout=15) as conn:
            return store_settled(conn, fetched_at, slots)

    settled = with_retries(save, db_is_transient, "Database write", sleep)
    counts = Counter(s.change for s in settled)
    print(
        f"Settled {len(settled)} slots with an actual value "
        f"from {slots[0].start:%Y-%m-%d %H:%M} to {slots[-1].end:%Y-%m-%d %H:%M} UTC: "
        f"{counts['new']} new, {counts['revised']} revised, {counts['unchanged']} unchanged."
    )
    return 0
