from pydantic import (
    BaseModel,
    Field,
    AwareDatetime,
    field_validator,
    model_validator,
    ConfigDict,
)
from typing import Any
from datetime import datetime, timezone, timedelta
from typing import Self, Literal
import math #for ceil

from constants import (
    MAX_CHARGE_KWH, MIN_CHARGE_KWH,
    MAX_CHARGE_RATE_KW, MIN_CHARGE_RATE_KW,
)



# Carbon Intensity API models
class Intensity(BaseModel):
    """Carbon intensity of one half-hour, as given by the Carbon Intensity API"""
    model_config = ConfigDict(frozen=True)

    forecast: int | None = Field(
        ge=0, description="Forecast carbon intensity, gCO₂/kWh. Never null in this API's responses."
    )
    actual: int | None = Field(
        None, description="Measured carbon intensity, gCO₂/kWh. Null until the half-hour is over, so usually null in this API's responses."
    )
    index: str | None =  Field(
        None, description='Upstream band, e.g. "low" or "high". Passed through unchecked.'
    )

class Slot(BaseModel):
    """One half-hour of the forecast"""
    model_config = ConfigDict(frozen=True)

    start: AwareDatetime = Field(
        alias="from", description="Start of the half-hour, UTC."
    )
    end: AwareDatetime = Field(
        alias="to", description="End of the half-hour, UTC."
    )
    intensity: Intensity = Field(description="Carbon intensity of this half-hour.")

    @field_validator("start", "end")
    @classmethod
    def to_utc(cls, value: datetime) -> datetime:
        """Converts `start` and `end` fields to UTC"""
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def check_half_hour(self) -> Self:
        """Checks that slot end is exactly 30 min after start."""
        if self.end - self.start != timedelta(minutes=30):
            raise ValueError("A slot must be 30 minutes long. "
                             f"Got {(self.end - self.start).total_seconds()/60} minutes")
        return self

    @property
    def forecast(self) -> int:
        """Forecast intensity. Only call this on slots known to have a forecast."""
        if self.intensity.forecast is None:
            raise ValueError(f"Slot starting {self.start} has no forecast")
        return self.intensity.forecast

class ForecastResponse(BaseModel):
    data: list[Slot]

    @model_validator(mode="after")
    def check_consecutive(self) -> Self:
        """Check that a slot end time is the same as the next's start time"""
        for previous, current in zip(self.data[:-1],self.data[1:]):
            if previous.end != current.start:
                raise ValueError("Slots must be consecutive. Found a gap after "
                                 f"{previous.end:%Y-%m-%d %H:%M} UTC")
        return self

# API request models

class ChargeRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    charge_needed_kwh: float = Field(gt=MIN_CHARGE_KWH, le=MAX_CHARGE_KWH, allow_inf_nan=False)
    charge_rate_kw: float = Field(gt=MIN_CHARGE_RATE_KW, le=MAX_CHARGE_RATE_KW, allow_inf_nan=False)
    deadline: AwareDatetime
    mode: Literal["discrete", "continuous"] = "discrete"

    @field_validator("deadline")
    @classmethod
    def to_utc(cls, value: datetime) -> datetime:
        """Converts `deadline` field to UTC"""
        return value.astimezone(timezone.utc)

    @property
    def slots_needed(self) -> int:
        """Number of half-hour needed to charge, rounded up"""
        half_hours = self.charge_needed_kwh / self.charge_rate_kw * 2
        # round first to remove floating-point noise e.g. 2.1/0.7*2 = 6.0(0)01
        return math.ceil(round(half_hours,6))


# Endpoint
def _example_slot(start: str, end: str, forecast: int, index: str) -> dict[str, Any]:
    return {"from": start, "to": end,
            "intensity": {"forecast": forecast, "actual": None, "index": index}}

SCHEDULE_RESPONSE_EXAMPLE: dict[str, Any] = {
    "slots": [
        _example_slot("2026-12-09T23:00:00Z", "2026-12-09T23:30:00Z", 90, "low"),
        _example_slot("2026-12-09T23:30:00Z", "2026-12-10T00:00:00Z", 80, "low"),
    ],
    "forecast": [
        _example_slot("2026-12-09T22:00:00Z", "2026-12-09T22:30:00Z", 150, "moderate"),
        _example_slot("2026-12-09T22:30:00Z", "2026-12-09T23:00:00Z", 140, "moderate"),
        _example_slot("2026-12-09T23:00:00Z", "2026-12-09T23:30:00Z", 90, "low"),
        _example_slot("2026-12-09T23:30:00Z", "2026-12-10T00:00:00Z", 80, "low"),
    ],
    "emissions_kg": 0.595,        # 3.5 × (90 + 80) g
    "charge_now_kg": 1.015,       # 3.5 × (150 + 140) g
    "saved_kg": 0.42,
    "charge_delivered_kwh": 7.0,
    "fully_charged": True,
}

class ScheduleResponse(BaseModel):
    """The charging plan and its CO₂ figures."""
    model_config = ConfigDict(json_schema_extra={"examples": [SCHEDULE_RESPONSE_EXAMPLE]})

    slots: list[Slot] = Field(
        description="Half-hours chosen for charging, in time order."
    )
    forecast: list[Slot] = Field(
        description="Every forecast half-hour from the next one onwards, including those after the deadline."
    )
    emissions_kg: float = Field(
        description="kg CO₂ for the plan, to 3 decimal places. The last half-hour may be only partly used."
    )
    charge_now_kg: float = Field(
        description="kg CO₂ if you plugged in now and charged without a break, to 3 decimal places."
    )
    saved_kg: float = Field(
        description="charge_now_kg minus emissions_kg. 0 when fully_charged is false, because the plan is then the same as charging now."
    )
    charge_delivered_kwh: float = Field(
        description="Energy the plan delivers, in kWh, to 2 decimal places. Equals charge_needed_kwh when fully_charged is true."
    )
    fully_charged: bool = Field(
        description="False if too few half-hours fit before the deadline to deliver the full charge."
    )

class ErrorMessage(BaseModel):
    detail: str = Field(description="What went wrong.")

class ValidationErrorMessage(BaseModel):
    detail: str | list[dict[str, Any]] = Field(
        description="A list of field errors for invalid parameters, "
                    "or a message for a problem with the deadline."
    )
