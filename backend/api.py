import json
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Literal

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from constants import (
    DEFAULT_CHARGE_RATE_KW,
    MAX_CHARGE_KWH,
    MAX_CHARGE_RATE_KW,
    MIN_CHARGE_KWH,
    MIN_CHARGE_RATE_KW,
    UK,
)
from openapi_docs import SCHEDULE_RESPONSES
from planner import emissions_kg, fetch_forecast, plan_charge
from schemas import ChargeRequest, ScheduleResponse, Slot

TITLE_API = "EV Charge Planner"
DESCRIPTION_API = (
    "Plans when to charge an EV in Great Britain so it uses the lowest-carbon electricity, "
    "using NESO's 48-hour Carbon Intensity forecast."
)
VERSION_API = "1.0.0"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    async with httpx.AsyncClient() as client:
        app.state.client = client      # created once when the server starts
        yield                          # the server runs here
    # client closed automatically when the server stops


app = FastAPI(title=TITLE_API,
              description=DESCRIPTION_API,
              version=VERSION_API,
              lifespan=lifespan)

def get_client(request: Request) -> httpx.AsyncClient:
    client: httpx.AsyncClient = request.app.state.client
    return client

def get_now() -> datetime:
    """Get current time in UTC. A dependency so planner and endpoint share the same
    time and tests can pin the clock."""
    return datetime.now(UTC)

def deadline_in_the_future(deadline:datetime, now: datetime | None = None) -> None:
    """Check that the deadline is in the future, before calling carbon intensity API."""
    if now is None:
        now = datetime.now(UTC)
    if deadline <= now:
        raise ValueError("Deadline must be in the future.")

def deadline_in_forecast(deadline: datetime, slots: list[Slot]) -> None:
    """Check that the deadline is in the data from the Carbon Intensity API."""
    if deadline > slots[-1].end:
        raise ValueError(f"Deadline is too late. The forecast data is available until {slots[-1].end.astimezone(UK):%a %H:%M} UK time.")

def uk_deadline(date_deadline: date, time_deadline: time) -> datetime:
    """Combines UK date and time into datetime object with UK timezone

    Raises `ValueError` for a time with a timezone.
    Raises `ValueError` for a time skipped when the clocks go forward.
    A time that happens twice when the clocks go back means the first one."""
    if time_deadline.tzinfo is not None:
        raise ValueError("Give the time without a time zone: it is read as UK time.")

    deadline = datetime.combine(date_deadline, time_deadline, tzinfo=UK)
    deadline_utc_uk = deadline.astimezone(UTC).astimezone(UK)
    if deadline_utc_uk.replace(tzinfo=None) != deadline.replace(tzinfo=None):
        raise ValueError(f"{time_deadline:%H:%M} does not exist on {date_deadline:%d/%m/%Y}")
    return deadline

# the endpoint
@app.get("/schedule",
         response_model=ScheduleResponse,
         summary="Plan a low-carbon charging schedule before a deadline",
         responses=SCHEDULE_RESPONSES
         )
async def schedule(
    charge_needed_kwh: float = Query(
        gt=MIN_CHARGE_KWH, le=MAX_CHARGE_KWH, allow_inf_nan=False,
        description=(f"Energy needed for car in kWh. Must be more than {MIN_CHARGE_KWH} "
                     f"(so every plan has at least one half-hour) and at most {MAX_CHARGE_KWH}.")
    ),
    deadline_date: date = Query(description="Date when the car should finish charging, UK time, e.g. 2026-10-25"),
    deadline_time: time = Query(description="Time when the car should finish charging, UK time, e.g. 07:00"),
    charge_rate_kw: float = Query(
        DEFAULT_CHARGE_RATE_KW, gt=MIN_CHARGE_RATE_KW, le=MAX_CHARGE_RATE_KW, allow_inf_nan=False,
        description=f"Charge power in kW. Must be more than {MIN_CHARGE_RATE_KW} and at most {MAX_CHARGE_RATE_KW}."
    ),
    mode: Literal["discrete","continuous"] = Query(
        "discrete", description="discrete: greenest individual half-hours, may be split up; continuous: greenest unbroken block"
    ),
    client: httpx.AsyncClient = Depends(get_client),
    now: datetime = Depends(get_now),
) -> ScheduleResponse:
    """
    Choose the half-hours to charge in so the EV is charged by the deadline
    with the least CO₂, and show how much that saves compared with charging now.

    **How it works**

    - Fetches NESO's national 48-hour carbon intensity forecast for Great Britain,
      in half-hour slots.
    - Skips the half-hour in progress, so charging starts at the next half-hour at the earliest.
    - Charges at a constant `charge_rate_kw`, only in half-hours that end by the deadline:
        - `discrete`: the greenest half-hours, which may be spread out.
        - `continuous`: the greenest unbroken block.
    - The last half-hour may be only partly used.

    **Deadline**

    - `deadline_date` and `deadline_time` are UK time (GMT or BST).
    - When the clocks go back and a time happens twice, the first one is used.
    - The earliest deadline is the end of the next half-hour; the latest is the end
      of the forecast, up to 48 hours ahead. Anything else returns a 422.

    **Not enough time**

    If too few half-hours fit before the deadline, the plan charges in all of them,
    `fully_charged` is `false` and `charge_delivered_kwh` shows how much the car gets.
    `saved_kg` is then 0, because the plan is the same as charging now.

    **Savings**

    `charge_now_kg` is the CO₂ from plugging in now and charging without a break.
    `saved_kg` is that minus `emissions_kg`, the CO₂ from the plan.
    """

    try:
        deadline = uk_deadline(deadline_date, deadline_time)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    request = ChargeRequest(
         charge_needed_kwh = charge_needed_kwh,
         charge_rate_kw = charge_rate_kw,
         deadline = deadline,
         mode = mode
    )

    try:
        deadline_in_the_future(request.deadline, now)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    try:
        slots = await fetch_forecast(client, now)
    except (httpx.HTTPError, ValidationError, json.JSONDecodeError) as e:
        raise HTTPException(status_code=503, detail="Carbon Intensity API is unavailable") from e

    # Keep only slots starting now or later, so the half-hour in progress is excluded
    slots = [s for s in slots if s.start >= now]

    if not slots:
        raise HTTPException(status_code=503, detail="No forecast data available")
    # If the deadline does not finish after the end of the first allowed slot, a plan cannot be made.
    if request.deadline < slots[0].end:
        earliest = slots[0].end.astimezone(UK)
        raise HTTPException(422, f"Deadline is too soon. The earliest a charge can finish is {earliest:%H:%M} UK time.")

    try:
        deadline_in_forecast(request.deadline, slots)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


    plan, charge_delivered_kwh, fully_charged = plan_charge(slots, request)
    #Get emissions
    smart_kg = emissions_kg(plan, request)
    now_kg = emissions_kg(slots[:len(plan)], request)
    saved_kg = now_kg - smart_kg

    return ScheduleResponse(slots=plan,
                            forecast=slots,
                            emissions_kg=round(smart_kg,3),
                            charge_now_kg=round(now_kg,3),
                            saved_kg=round(saved_kg, 3), #same precision as two above
                            charge_delivered_kwh=round(charge_delivered_kwh, 2),
                            fully_charged=fully_charged
    )


# Serve the built React page. Must come at the end of file

#get path of distribution of front end
STATIC_DIR = Path(os.environ.get(
    "STATIC_DIR",
    Path(__file__).resolve().parent.parent / "frontend" / "dist",
))

def mount_app(app: FastAPI, static_dir: Path) -> None:

    if static_dir.is_dir():
        # attach subapplication at a path
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="frontend")

mount_app(app, STATIC_DIR)
