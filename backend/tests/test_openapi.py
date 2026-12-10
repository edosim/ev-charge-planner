"""Test openapi documentation"""

from datetime import datetime, timezone

from api import app
from planner import emissions_kg, plan_charge
from schemas import SCHEDULE_RESPONSE_EXAMPLE, ChargeRequest, ScheduleResponse

def test_example_is_a_valid_schedule_response():
    ScheduleResponse.model_validate(SCHEDULE_RESPONSE_EXAMPLE)

def test_example_matches_the_planner():
    example = ScheduleResponse.model_validate(SCHEDULE_RESPONSE_EXAMPLE)
    request = ChargeRequest(
        charge_needed_kwh=7,
        charge_rate_kw=7,
        deadline=datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc),
        mode="discrete",
    )

    plan, delivered, fully_charged = plan_charge(example.forecast, request)
    smart_kg = emissions_kg(plan, request)
    now_kg = emissions_kg(example.forecast[:len(plan)], request)

    assert plan == example.slots
    assert round(smart_kg, 3) == example.emissions_kg
    assert round(now_kg, 3) == example.charge_now_kg
    assert round(now_kg - smart_kg, 3) == example.saved_kg
    assert round(delivered, 2) == example.charge_delivered_kwh
    assert fully_charged == example.fully_charged

def test_schedule_is_fully_documented():
    spec = app.openapi()
    operation = spec["paths"]["/schedule"]["get"]

    assert {"200", "422", "503"} <= operation["responses"].keys()
    for param in operation["parameters"]:
        assert param.get("description"), f"query parameter {param['name']} has no description"

    for model in ("ScheduleResponse", "Slot", "Intensity"):
        for name, prop in spec["components"]["schemas"][model]["properties"].items():
            assert prop.get("description"), f"{model}.{name} has no description"