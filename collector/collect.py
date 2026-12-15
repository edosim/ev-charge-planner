"""Collect Carbon Intensity forecasts into Postgres.

Commands:
    forecast   save the current 48-hour national forecast as one snapshot
    settle     save actual values and final forecasts for the last 7 days
Environment:
    DATABASE_URL   connection string for the `collector` role
    RUNNER_NAME    who is running this, e.g. 'github-actions' (default: 'manual')

Usage (PowerShell):
    $env:DATABASE_URL = "<collector connection string>"
    python collector/collect.py forecast
    python collector/collect.py settle
"""

import argparse
import os
import sys
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TypeVar

import httpx
import psycopg
from psycopg.types.json import Jsonb
from pydantic import ValidationError

# Reuse the app's API address and models, as analysis/savings_analysis.py does.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
from planner import BASE_URL
from schemas import ForecastResponse, Slot

USER_AGENT = "ev-charge-planner forecast collector (https://github.com/edosim/ev-charge-planner)"
ATTEMPTS = 3  # retry count for NESO's API and Neon's database
SETTLE_LOOKBACK = timedelta(days=7)  # catches late-published actuals and several missed runs

T = TypeVar("T")

INSERT_SNAPSHOT = """
INSERT INTO forecast_snapshot (fetched_at, runner, slot_count, first_slot)
VALUES (%(fetched_at)s, %(runner)s, %(slot_count)s, %(first_slot)s)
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

def with_retries(
    action: Callable[[], T],  # [[params], output]
    is_transient: Callable[[Exception], bool],
    what: str,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Run `action`. If it fails with a transient error (checked by is_transient), wait 2 s then 4 s and try again.
    `what` should describe `action` for describing errors."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return action()
        except Exception as exc:
            if attempt == ATTEMPTS or not is_transient(exc):
                raise
            delay = 2**attempt
            print(f"{what} failed ({exc!r}); retrying in {delay} s", file=sys.stderr)
            sleep(delay)
    raise AssertionError("unreachable")


def http_is_transient(exc: Exception) -> bool:
    """Network errors, 429 (too many requests) and 5xx (server errors) may pass on a retry."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status == 429 or status >= 500
    return isinstance(exc, httpx.TransportError)  # the server did not answer: no network, timeout, connection dropped...


def db_is_transient(exc: Exception) -> bool:
    """Connection problems, e.g. Neon still waking up, may pass on a retry."""
    return isinstance(exc, psycopg.OperationalError)  # e.g., refused connection, timeout, connection lost


def get_json(path: str, transport: httpx.BaseTransport | None = None) -> Any:
    """GET `path` from the Carbon Intensity API and return the JSON exactly as received."""
    with httpx.Client(transport=transport, headers={"User-Agent": USER_AGENT}, timeout=10) as client:
        resp = client.get(f"{BASE_URL}{path}")
        resp.raise_for_status()
    return resp.json()


def fetch_body(now: datetime, transport: httpx.BaseTransport | None = None) -> Any:
    """The 48-hour forecast as of `now`."""
    return get_json(f"/intensity/{now:%Y-%m-%dT%H:%MZ}/fw48h", transport)


def fetch_settled(now: datetime, transport: httpx.BaseTransport | None = None) -> Any:
    """Actual values and final forecasts for the `SETTLE_LOOKBACK` before `now`."""
    start = now - SETTLE_LOOKBACK
    return get_json(f"/intensity/{start:%Y-%m-%dT%H:%MZ}/{now:%Y-%m-%dT%H:%MZ}", transport)

def store_snapshot(
    conn: psycopg.Connection, fetched_at: datetime, runner: str, body: Any, slots: list[Slot]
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
            },
        ).fetchone()
        if row is None:  # ON CONFLICT skipped the insert
            return None
        snapshot_id: int = row[0]
        conn.execute(INSERT_RAW, (snapshot_id, Jsonb(body)))
        with conn.cursor() as cur:
            cur.executemany(INSERT_VALUE, [(snapshot_id, s.start, s.forecast) for s in slots])
        return snapshot_id


def collect_forecast(
    database_url: str,
    runner: str,
    *,
    now: datetime | None = None,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Fetch the forecast and store it. Returns the exit code."""
    # Taken once and reused by every retry, so a retried insert hits ON CONFLICT.
    fetched_at = now or datetime.now(timezone.utc)

    body = with_retries(
        lambda: fetch_body(fetched_at, transport), http_is_transient, "Forecast request", sleep
    )

    # Validate with the app's own models. A body that fails is still stored (raw only),
    # and the run then fails so the problem is reported.
    problem = None
    try:
        all_slots = ForecastResponse.model_validate(body).data
    except ValidationError as exc:
        all_slots = []
        problem = f"The response failed validation:\n{exc}"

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
            return store_snapshot(conn, fetched_at, runner, body, slots)

    snapshot_id = with_retries(save, db_is_transient, "Database write", sleep)
    if snapshot_id is None:
        print(f"Snapshot fetched at {fetched_at:%Y-%m-%d %H:%M:%S} UTC was already stored.")
    elif slots:
        print(
            f"Stored snapshot {snapshot_id}: {len(slots)} slots "
            f"from {slots[0].start:%Y-%m-%d %H:%M} UTC."
        )
    else:
        print(f"Stored snapshot {snapshot_id} with its raw body only.")

    if problem:
        print(problem, file=sys.stderr)
        return 1
    return 0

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
        lambda: fetch_settled(fetched_at, transport), http_is_transient, "Settled request", sleep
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

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("forecast", help="save the current 48-hour forecast as one snapshot")
    commands.add_parser("settle", help="save actual values and final forecasts for the last 7 days")
    args = parser.parse_args(argv)

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        print("Set DATABASE_URL to the collector role's connection string.", file=sys.stderr)
        return 2
    runner = os.environ.get("RUNNER_NAME", "manual")

    if args.command == "forecast":
        return collect_forecast(database_url, runner)
    if args.command == "settle":
        return settle(database_url)
    raise AssertionError(f"Unknown command {args.command!r}")


if __name__ == "__main__":
    sys.exit(main())