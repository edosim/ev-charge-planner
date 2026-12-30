"""Plain helpers shared by the analysis tests"""

from collections.abc import Sequence
from datetime import datetime, timedelta

HALF_HOUR = timedelta(minutes=30)


def slot(start, forecast, actual=None):
    """One slot in the API's JSON format."""
    end = start + timedelta(minutes=30)
    return {
        "from": f"{start:%Y-%m-%dT%H:%MZ}",
        "to": f"{end:%Y-%m-%dT%H:%MZ}",
        "intensity": {"forecast": forecast, "actual": actual, "index": "moderate"},
    }


def generate_slots(start: datetime, forecasts: int | Sequence[int | None]) -> list[dict]:
    """Generate consecutive slots. `forecasts` should be an int (number of slots with forecast 150)
    or a sequence of forecast values."""
    if isinstance(forecasts, int):
        return [slot(start + HALF_HOUR * n, 150) for n in range(forecasts)]
    return [slot(start + HALF_HOUR * n, f) for n, f in enumerate(forecasts)]
