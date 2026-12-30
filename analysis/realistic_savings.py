"""How much CO₂ the app would really have saved, planning with the forecast as it stood at 19:00.

savings_analysis.py plans with the final version of each forecast, which differs from what would
be present at 19:00.
This script reads the forecasts saved by the collector instead (see sql/nights_as_of.sql).

Each night is planned three times: with the forecast at 19:00, with the final forecast and with the actual
values. Every plan is measured with the actual values and compared with charging from 19:00.
"""

import itertools
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal, LiteralString, cast

import psycopg
from psycopg.rows import class_row
from pydantic import BaseModel, ConfigDict

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
from planner import emissions_kg, plan_charge
from schemas import ChargeRequest, Slot

SQL_PATH = Path(__file__).resolve().parent / "sql" / "nights_as_of.sql"
NIGHTS_AS_OF = cast(LiteralString, SQL_PATH.read_text(encoding="utf-8"))

HALF_HOUR = timedelta(minutes=30)

# Parameters of analysis
CHARGE_NEEDED_KWH = 28
CHARGE_RATE_KW = 7


class NightAsOf(BaseModel):
    """One row of `nights_as_of.sql`; field names match the query's column names"""

    model_config = ConfigDict(frozen=True)

    night_start: datetime
    deadline: datetime
    fetched_at: datetime | None
    age: timedelta | None
    slot_start: datetime | None
    forecast: int | None
    actual: int | None
    final_forecast: int | None


class NightSlot(BaseModel):
    """One slot obtained from `nights_as_of.sql`, with its start time, forecast, final forecast and actual."""

    model_config = ConfigDict(frozen=True)

    slot_start: datetime
    forecast: int
    actual: int | None
    final_forecast: int | None


class Night(BaseModel):
    """One night, with its half-hours in `slots`. `slots` is empty when there was no usable forecast."""

    model_config = ConfigDict(frozen=True)

    night_start: datetime
    deadline: datetime
    fetched_at: datetime | None
    age: timedelta | None
    slots: list[NightSlot]


class NightEmissions(BaseModel):
    """Real emissions in kg for one night: charging from 19:00, and with each of the three plans."""

    charge_now: float
    realistic: float  # planned with the forecast at 19:00
    final_forecast: float  # planned with the final forecast
    perfect: float  # planned with the actual values


def nights_as_of(url: str, start: date, end: date) -> list[NightAsOf]:
    """Run the query for the nights from `start` to `end`. One `NightAsOf` per row."""
    with psycopg.connect(url) as conn, conn.cursor(row_factory=class_row(NightAsOf)) as cur:
        return cur.execute(NIGHTS_AS_OF, {"start": start, "end": end}).fetchall()


def group_nights(rows: list[NightAsOf]) -> list[Night]:
    """Groups output of `nights_as_of.sql` by night and returns a list of `Night` objects.

    Rows are expected to be ordered by `night_start` and `slot_start`."""
    nights: list[Night] = []

    for _, group in itertools.groupby(rows, key=lambda r: r.night_start):
        night_rows = list(group)
        first = night_rows[0]

        slots = [
            NightSlot(slot_start=r.slot_start, forecast=r.forecast, actual=r.actual, final_forecast=r.final_forecast)
            for r in night_rows
            if r.slot_start is not None and r.forecast is not None
        ]
        nights.append(
            Night(
                night_start=first.night_start,
                deadline=first.deadline,
                fetched_at=first.fetched_at,
                age=first.age,
                slots=slots,
            )
        )
    return nights


def fmt_duration(td: timedelta | None) -> str:
    """Format a duration, e.g., '2 h 58 min' or '31 min'."""
    if td is None:
        return "none"
    minutes = round(td.total_seconds() / 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min" if hours else f"{minutes} min"


def skip_reason(night: Night) -> str | None:
    """Return why a night can't be used, or `None` if it can.

    A night needs a forecast, an actual and a final forecast for every half-hour from start to deadline.
    """
    day = f"{night.night_start:%d/%m/%Y}"
    if night.fetched_at is None:
        return f"There was no snapshot before 19:00 on {day}."
    if not night.slots:
        return f"No usable forecast on {day}: the last snapshot was {fmt_duration(night.age)} old."
    # Convert to UTC before checking enough slots are present
    expected_slots = (night.deadline.astimezone(UTC) - night.night_start.astimezone(UTC)) // HALF_HOUR
    if len(night.slots) < expected_slots:
        return f"Not enough slots are present on {day}. Expected {expected_slots}, got {len(night.slots)}."
    if any(s.actual is None for s in night.slots):
        return f"Some slots had no actual values on {day}."
    if any(s.final_forecast is None for s in night.slots):
        return f"Some slots had no final forecast values on {day}."
    return None


def slots_from(night: Night, source: Literal["actual", "forecast", "final_forecast"]) -> list[Slot]:
    """Return a list of `Slot` with the value of `source` as the slot's forecast to be used by `plan_charge`."""

    slots: list[Slot] = []
    for night_slot in night.slots:
        slots.append(
            Slot.model_validate(
                {
                    "from": night_slot.slot_start,
                    "to": night_slot.slot_start + HALF_HOUR,
                    "intensity": {"forecast": getattr(night_slot, source)},
                }
            )
        )
    return slots


def night_emissions(night: Night, mode: Literal["continuous", "discrete"]) -> NightEmissions:
    """Return the emissions measured on the actual values for plans made using forecast, final forecast and actual values."""
    request = ChargeRequest(
        charge_needed_kwh=CHARGE_NEEDED_KWH, charge_rate_kw=CHARGE_RATE_KW, deadline=night.deadline, mode=mode
    )

    plan_emissions = {}
    actual_slots = slots_from(night, "actual")
    for source in ("forecast", "final_forecast", "actual"):
        chosen, *_ = plan_charge(slots_from(night, source), request)
        chosen_starts = [c.start for c in chosen]
        chosen_actuals = [a for a in actual_slots if a.start in chosen_starts]
        plan_emissions[source] = emissions_kg(chosen_actuals, request)
    plan_emissions["charge_now"] = emissions_kg(actual_slots[: request.slots_needed], request)

    return NightEmissions(
        charge_now=plan_emissions["charge_now"],
        realistic=plan_emissions["forecast"],
        final_forecast=plan_emissions["final_forecast"],
        perfect=plan_emissions["actual"],
    )


# main
# nights = group_nights(nights_as_of())
# for night in nights:
# skip_reason
# night_emissions
# aggregate emissions (total emissions, total savings, error analysis)
