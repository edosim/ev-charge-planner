from datetime import UTC, datetime
from typing import assert_never

import httpx

from schemas import ChargeRequest, ForecastResponse, Slot

BASE_URL = "https://api.carbonintensity.org.uk"


async def fetch_forecast(client: httpx.AsyncClient, now: datetime | None = None) -> list[Slot]:
    """Fetch data from Carbon intensity API. Return slots up to where
    `slot.intensity.forecast is None`."""
    if now is None:
        now = datetime.now(UTC)
    timestamp = now.strftime("%Y-%m-%dT%H:%MZ")

    resp = await client.get(f"{BASE_URL}/intensity/{timestamp}/fw48h", timeout=10)
    resp.raise_for_status()
    slots = ForecastResponse.model_validate(resp.json()).data

    slots_usable = []
    for slot in slots:
        if slot.intensity.forecast is None:
            break
        slots_usable.append(slot)
    return slots_usable


def discrete_mode(slots: list[Slot], request: ChargeRequest) -> list[Slot]:
    """Calculates the slots that give the lowest possible emissions, while keeping the last
    slot partial."""
    lowest_emission = float("inf")
    best_plan = []

    for i in range(request.slots_needed - 1, len(slots)):
        # Get best slots before current slot
        greenest_slots = sorted(slots[:i], key=lambda s: s.forecast)[: request.slots_needed - 1]
        plan = greenest_slots + [slots[i]]
        emission = emissions_kg(plan, request)
        if emission < lowest_emission:
            lowest_emission = emission
            best_plan = plan
    return sorted(best_plan, key=lambda s: s.start)


def plan_charge(slots: list[Slot], request: ChargeRequest) -> tuple[list[Slot], float, bool]:
    """Returns `slots` of planned charge;
    `charge_delivered_kwh`: the energy that will be delivered with the plan;
    and `fully_charged`: `bool` of whether it gets fully charged.
      Note: charge_delivered_kwh will match the requested charge if `fully_charged is True."""

    slots_available = [s for s in slots if s.end <= request.deadline]
    # If there are not enough slots charge now.
    if request.slots_needed > len(slots_available):
        charge_delivered_kwh = request.charge_rate_kw * 0.5 * len(slots_available)
        return slots_available, charge_delivered_kwh, False
    else:
        match request.mode:
            case "discrete":
                # Find the best slots overall
                return discrete_mode(slots_available, request), request.charge_needed_kwh, True
            case "continuous":
                # Get minimum emission window
                idx = min(
                    range(len(slots_available) - request.slots_needed + 1),
                    key=lambda i: emissions_kg(slots_available[i : i + request.slots_needed], request),
                )
                return slots_available[idx : idx + request.slots_needed], request.charge_needed_kwh, True
            case _:
                assert_never(request.mode)


def emissions_kg(slots: list[Slot], request: ChargeRequest) -> float:
    """CO2 emissions in kg for charging in `slots`, in order, until
    `charge_needed_kwh` is delivered. The last slot may be partial."""
    energy_per_slot = request.charge_rate_kw * 0.5
    remaining = request.charge_needed_kwh
    grams = 0.0
    for slot in slots:
        energy = min(energy_per_slot, remaining)
        grams += energy * slot.forecast
        remaining -= energy
    return grams * 1e-3
