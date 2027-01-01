"""Plain helpers shared by the analysis tests"""

from collections.abc import Sequence
from datetime import datetime, timedelta

import psycopg

import forecast
import settle
from schemas import ForecastResponse

HALF_HOUR = timedelta(minutes=30)


def slot(start: datetime, forecast: int | None, actual: int | None = None) -> dict:
    """One slot in the API's JSON format."""
    end = start + timedelta(minutes=30)
    return {
        "from": f"{start:%Y-%m-%dT%H:%MZ}",
        "to": f"{end:%Y-%m-%dT%H:%MZ}",
        "intensity": {"forecast": forecast, "actual": actual, "index": None},
    }


def generate_slots(start: datetime, forecasts: int | Sequence[int | None]) -> list[dict]:
    """Generate consecutive slots. `forecasts` should be an int (number of slots with forecast 150)
    or a sequence of forecast values."""
    if isinstance(forecasts, int):
        return [slot(start + HALF_HOUR * n, 150) for n in range(forecasts)]
    return [slot(start + HALF_HOUR * n, f) for n, f in enumerate(forecasts)]


def fill(
    collector_url: str,
    fetched_at: datetime,
    settled_until: datetime | None,
    slot_count: int = 96,
    forecast_value: int = 150,
    actual_value: int = 130,
) -> None:
    """Store one snapshot at `fetched_at` with `slot_count` slots,
    and actuals for the 7 days up to `settled_until`.
    """
    with psycopg.connect(collector_url, autocommit=True) as conn:
        start = fetched_at.replace(minute=0 if fetched_at.minute < 30 else 30, second=0, microsecond=0)
        body = {"data": generate_slots(start, [forecast_value] * slot_count)}
        slots = ForecastResponse.model_validate(body).data
        forecast.store_snapshot(conn, fetched_at, body, slots, runner="test", triggered_by="manual")
        if settled_until:
            half_hours = sorted(settled_until - timedelta(minutes=30 * i) for i in range(7 * 48))
            settled = [
                ForecastResponse.model_validate({"data": [slot(t, 100, actual_value)]}).data[0] for t in half_hours
            ]
            settle.store_settled(conn, settled_until, settled)
