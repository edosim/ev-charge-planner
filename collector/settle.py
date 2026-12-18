"""Settling: fetch the last 7 days of actual values and final forecasts, and store the new or revised ones."""

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import sys
import time

import httpx
import psycopg

from common import db_is_transient, with_retries
from neso import fetch_settled, http_is_transient
from schemas import ForecastResponse, Slot


SETTLE_LOOKBACK = timedelta(days=7)  # catches late-published actuals and several missed runs

# Append-only: a row is added only for a slot that is new, or whose actual or
# final forecast differs from its latest stored version.
INSERT_SETTLED = """
INSERT INTO settled_slot (slot_start, fetched_at, actual, final_forecast)
SELECT n.slot_start, %(fetched_at)s, n.actual, n.final_forecast
FROM unnest(%(starts)s::timestamptz[], %(actuals)s::smallint[], %(finals)s::smallint[])
       AS n(slot_start, actual, final_forecast)
LEFT JOIN settled_latest l USING (slot_start)
WHERE (l.actual, l.final_forecast) IS DISTINCT FROM (n.actual, n.final_forecast)
"""

def store_settled(conn: psycopg.Connection, fetched_at: datetime, slots: list[Slot]) -> int:
    """Append the slots whose actual or final forecast is new or changed.

    One INSERT ... SELECT statement, so it is all or nothing on its own.
    Returns the number of rows added.
    """
    cur = conn.execute(
        INSERT_SETTLED,
        {
            "fetched_at": fetched_at,
            "starts": [s.start for s in slots],
            "actuals": [s.intensity.actual for s in slots],
            "finals": [s.intensity.forecast for s in slots],
        },
    )
    return cur.rowcount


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

    def save() -> int:
        with psycopg.connect(database_url, autocommit=True, connect_timeout=15) as conn:
            return store_settled(conn, fetched_at, slots)

    added = with_retries(save, db_is_transient, "Database write", sleep)
    print(
        f"Stored {added} new or revised slot(s), out of {len(slots)} with an actual value "
        f"from {slots[0].start:%Y-%m-%d %H:%M} to {slots[-1].start:%Y-%m-%d %H:%M} UTC."
    )
    return 0
