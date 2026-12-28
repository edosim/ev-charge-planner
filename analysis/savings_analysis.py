import itertools
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
from constants import UK
from planner import BASE_URL, plan_charge
from schemas import ChargeRequest, Slot

CHARGE_NEEDED = 28  # kWh
CHARGE_RATE = 7  # kW

# Here input the first and last dates of the time period you want to calculate
# carbon savings for
START_DATE = "2025-10-01"
END_DATE = "2026-10-01"
# Only calculated for charging between 7pm and 7am
# (during clock changes it uses the local 7pm and 7am to reflect people's behaviour)


def fetch_forecast(start: str, end: str) -> list[Slot]:
    resp = httpx.get(f"{BASE_URL}/intensity/{start}/{end}", timeout=10)
    resp.raise_for_status()
    return [Slot.model_validate(s) for s in resp.json()["data"]]


def split_dates_by_num_days(
    start_date: datetime,
    end_date: datetime,
    num_days: int = 14,
) -> list[tuple[str, str]]:
    """Split dates in chunks of `num_days` days 23 hours, 59 minutes,
    skipping one minute in between (12:01 - 12:00).
    Used for fetching forecast in `num_days` (14) days chunks."""

    # change time to midday
    start_date = start_date.replace(hour=12, minute=1, tzinfo=UTC)
    end_date = end_date.replace(hour=12, minute=0, tzinfo=UTC)

    dates_to_fetch = []
    start_period = start_date
    end_period = start_period + timedelta(days=num_days - 1, hours=23, minutes=59)

    while end_period < end_date:
        dates_to_fetch.append((start_period.strftime("%Y-%m-%dT%H:%M:%SZ"), end_period.strftime("%Y-%m-%dT%H:%M:%SZ")))

        start_period = start_period + timedelta(days=num_days)
        end_period = start_period + timedelta(days=num_days - 1, hours=23, minutes=59)

    dates_to_fetch.append((start_period.strftime("%Y-%m-%dT%H:%M:%SZ"), end_date.strftime("%Y-%m-%dT%H:%M:%SZ")))
    return dates_to_fetch


def all_present(values: list[int | None]) -> list[int] | None:
    """Returns None for empty lists or if the list contains None. Otherwise, the list."""
    present = [v for v in values if v is not None]
    if len(present) == len(values) and len(values) > 0:
        return present
    else:
        return None


def enough_slots(slots: list[Slot], start: datetime, deadline: datetime) -> bool:
    """Check that for a given night the `start` time is in the list of slots,
    the slots are consecutive (present) up until the deadline."""

    if start not in [s.start for s in slots]:
        return False
    # Check if they are consecutive
    for previous, current in itertools.pairwise(slots):
        if previous.end != current.start:
            return False
        if current.end >= deadline:
            return True
    return False


def main(start: str, end: str) -> None:
    """Run savings analysis for each night from `start` to `end` ('YYYY-MM-DD').
    Nights with `null` values or not all slots between '19:00' and '07:00' local time (BST or GMT) are skipped."""

    start_date = datetime.strptime(start, "%Y-%m-%d")
    end_date = datetime.strptime(end, "%Y-%m-%d")

    dates_to_fetch = split_dates_by_num_days(start_date, end_date, 14)

    # Fetch and validate slots
    slots = []
    for chunk_start, chunk_end in dates_to_fetch:
        slots += fetch_forecast(chunk_start, chunk_end)

    total_days = (end_date - start_date).total_seconds() / 86400
    print(
        f"Carbon saved between {start_date.strftime('%d/%m/%Y')} and {end_date.strftime('%d/%m/%Y')} "
        f"({total_days} days) compared to charging immediately."
    )

    for mode in ("discrete", "continuous"):
        forecasts = []
        actuals = []
        dates_skipped = []
        charge_nows = []
        date_utc = start_date
        while date_utc < end_date:
            date_uk = date_utc.replace(hour=19, minute=0, tzinfo=UK)
            # this adds 12 hours naively, i.e. always at 7am the next day even on clock
            # change days (which is what we want)
            deadline = date_uk + timedelta(hours=12)

            slots_of_date = [s for s in slots if s.start >= date_uk and s.end <= deadline]

            # Skip the night if a half-hour or a forecast is missing
            if (
                not enough_slots(slots_of_date, date_uk, deadline)
                or all_present([s.intensity.forecast for s in slots_of_date]) is None
            ):
                dates_skipped.append(date_uk)
                date_utc += timedelta(days=1)
                continue

            request_input = {
                "charge_needed_kwh": CHARGE_NEEDED,
                "charge_rate_kw": CHARGE_RATE,
                "deadline": deadline,
                "mode": mode,
            }
            request = ChargeRequest.model_validate(request_input)

            chosen, *_ = plan_charge(slots_of_date, request)

            # Check that slots chosen by plan do not have null actual values
            actuals_current = all_present([s.intensity.actual for s in chosen])
            charge_now_current = all_present([s.intensity.actual for s in slots_of_date[: len(chosen)]])

            # If any actual of a plan is None skip that night
            if actuals_current is None or charge_now_current is None:
                dates_skipped.append(date_uk)
            else:
                forecasts.append(sum(s.forecast for s in chosen))
                actuals.append(sum(actuals_current))
                charge_nows.append(sum(charge_now_current))

            date_utc += timedelta(days=1)

        forecasts_total = sum(forecasts) * CHARGE_RATE / 2 / 1000
        actuals_total = sum(actuals) * CHARGE_RATE / 2 / 1000
        charge_nows_total = sum(charge_nows) * CHARGE_RATE / 2 / 1000

        predicted_savings: float = sum([n - i for (n, i) in zip(charge_nows, forecasts, strict=True)])
        predicted_savings *= CHARGE_RATE / 2 / 1000
        actual_savings: float = sum([n - i for (n, i) in zip(charge_nows, actuals, strict=True)])
        actual_savings *= CHARGE_RATE / 2 / 1000

        # Remove skipped days
        days_counted = total_days - len(dates_skipped)
        if days_counted == 0:
            print(f"{mode.capitalize()} mode: every night was skipped")
            continue

        print()
        print(f"---- {mode.capitalize()} mode ----")
        if dates_skipped:
            skipped = ", ".join(d.strftime("%d/%m/%Y") for d in dates_skipped)
            print(
                f"Nights starting on {skipped} were skipped because a half-hour was missing, or a forecast or actual was null."
            )
        print(f"Predicted emissions: {forecasts_total:.3f} kg ({forecasts_total / days_counted:.3f} kg/day)")
        print(f"Actual emissions: {actuals_total:.3f} kg ({actuals_total / days_counted:.3f} kg/day)")
        print(f"'Charge now' emissions: {charge_nows_total:.3f} kg ({charge_nows_total / days_counted:.3f} kg/day)")
        print()
        print(f"Predicted savings: {predicted_savings:.3f} kg ({predicted_savings / days_counted:.3f} kg/day)")
        print(f"Actual savings: {actual_savings:.3f} kg ({actual_savings / days_counted:.3f} kg/day)")


if __name__ == "__main__":
    main(START_DATE, END_DATE)
