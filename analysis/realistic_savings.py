"""How much CO₂ the app would really have saved, planning with the forecast as it stood at 19:00.

savings_analysis.py plans with the final version of each forecast, which differs from what would
be present at 19:00.
This script reads the forecasts saved by the collector instead (see sql/nights_as_of.sql).

Each night is planned three times: with the forecast at 19:00, with the final forecast and with the actual
values. Every plan is measured with the actual values and compared with charging from 19:00.
"""

import itertools
import os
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


def print_results(mode: str, charge_now: float, plans: dict[str, float], n_nights: int) -> None:
    """Print one table with the emissions of each plan, and its savings against charging now."""
    print()
    print(f"{mode.capitalize()} mode ({n_nights} nights)")
    print(f"{'':<16}{'Emissions':^20}{'Saved':^20}")
    print(f"{'Plan':<16}{'kg':>10}{'kg/night':>10}{'kg':>10}{'kg/night':>10}{'%':>8}")
    print("-" * 64)
    print(f"{'Charge now':<16}{charge_now:>10.1f}{charge_now / n_nights:>10.2f}")
    for name, total in plans.items():
        saved = charge_now - total
        print(
            f"{name:<16}{total:>10.1f}{total / n_nights:>10.2f}"
            f"{saved:>10.1f}{saved / n_nights:>10.2f}{saved / charge_now:>8.1%}"
        )


def main(start: str, end: str, now: datetime | None = None) -> None:
    """Print the savings of each plan for the nights from `start` to `end` ('YYYY-MM-DD', both included).

    Nights that ended less than 8 days before `now` are left out, because their actual values can still change.
    Nights with missing data are skipped and listed. Needs DATABASE_URL, with the read-only `analyst` role.
    """
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        print("Analysis failed. Set DATABASE_URL to the database analyst connection string.")
        return None
    if now is None:
        now = datetime.now(UTC)

    start_date = datetime.strptime(start, "%Y-%m-%d").date()
    end_date = datetime.strptime(end, "%Y-%m-%d").date()
    all_nights = group_nights(nights_as_of(database_url, start_date, end_date))

    # Only use nights that ended more than 7 days ago: until then, settle can still change their actual values
    cutoff_date = now.date() - timedelta(days=8)
    nights = [n for n in all_nights if n.deadline.date() <= cutoff_date]
    if not nights:
        print("No nights to analyse: they all ended less than 8 days ago.")
        return None

    nights_usable: list[Night] = []
    skip_reasons: list[str] = []
    for night in nights:
        reason = skip_reason(night)
        if reason is None:
            nights_usable.append(night)
        else:
            skip_reasons.append(reason)

    print("Carbon saved by planning with the forecast at 19:00, compared with charging from 19:00")
    print(f"Charge:    {CHARGE_NEEDED_KWH} kWh at {CHARGE_RATE_KW} kW, done by 07:00 (UK time)")
    print(f"Nights:    {nights[0].night_start:%d/%m/%Y} to {nights[-1].night_start:%d/%m/%Y}")
    print(f"Used:      {len(nights_usable)} of {len(nights)}")
    if len(all_nights) > len(nights):
        print(f"Left out:  {len(all_nights) - len(nights)} newer nights, because their actual values can still change")
    if skip_reasons:
        print("\nSkipped:")
        for reason in skip_reasons:
            print(f"  - {reason}")
    if not nights_usable:
        print("\nEvery night was skipped.")
        return None

    days_counted = len(nights_usable)

    for mode in ("discrete", "continuous"):
        emissions = [night_emissions(n, mode) for n in nights_usable]

        # Total emissions
        total_charge_now = sum([e.charge_now for e in emissions])
        total_realistic = sum([e.realistic for e in emissions])
        total_final_forecast = sum([e.final_forecast for e in emissions])
        total_perfect = sum([e.perfect for e in emissions])

        plans = {
            "Realistic": total_realistic,
            "Final forecast": total_final_forecast,
            "Perfect": total_perfect,
        }
        print_results(mode, total_charge_now, plans, days_counted)


if __name__ == "__main__":
    main("2026-12-15", "2026-12-31")
