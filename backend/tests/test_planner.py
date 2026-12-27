"""Test for the charging planner: plan_charge, emissions_kg, get_smallest_window"""

import random

import pytest

from helpers import make_slots, FAR_FUTURE
from planner import discrete_mode, emissions_kg, plan_charge
from schemas import ChargeRequest


# -------- emissions_kg --------------
def test_emissions_kg_partial_last_slot():
    request = ChargeRequest(charge_needed_kwh=4,
                            charge_rate_kw=7,
                            deadline=FAR_FUTURE,
                            mode="discrete")
    # 50 and 100 gCO2/kWh; first fully counted, second only partially
    # first slot: 50 * 3.5 = 175 gCO2
    # second slot: 100 * 0.5 = 50 gCO2
    # total: 225 g = 0.225 g
    assert emissions_kg(make_slots([50,100]), request) == pytest.approx(0.225)


def test_emissions_kg_whole_last_slot():
    request = ChargeRequest(charge_needed_kwh=7,
                            charge_rate_kw=7,
                            deadline=FAR_FUTURE,
                            mode="discrete")
    # 50 and 100 gCO2/kWh; both fully counted
    # (50+100) * 3.5 = 525 gCO2 = 0.525 kgCO2
    assert emissions_kg(make_slots([50,100]), request) == pytest.approx(0.525)


def test_emissions_kg_of_empty_plan_is_zero():
    request = ChargeRequest(charge_needed_kwh=4,
                            charge_rate_kw=7,
                            deadline=FAR_FUTURE,
                            mode="discrete")
    assert emissions_kg([], request) == 0


# --------- plan_charge: number of slots -----------
@pytest.mark.parametrize("charge_needed_kwh, charge_rate_kw, expected_slots",[
    (3.5, 7, 1),    #exactly 30 min
    (3.6, 7, 2),    # slightly more than 30 min: round up
    (10.5, 7, 3),   # 3 * 30 min
    (20, 7, 6),     # 20 / 3.5 = 5.7 -> 6
    (30, 7, 9),     #30 / 3.5 = 8.6 -> 9
])
@pytest.mark.parametrize("mode", ["discrete", "continuous"])
def test_plan_uses_correct_number_of_slots(charge_needed_kwh, charge_rate_kw, expected_slots, mode):
    slots = (make_slots([50,]*30))
    request = ChargeRequest(charge_needed_kwh=charge_needed_kwh, charge_rate_kw=charge_rate_kw, deadline=FAR_FUTURE, mode=mode)
    plan, *_ = plan_charge(slots, request)
    assert len(plan) == expected_slots


# ----- plan_charge: slot selection -----

def test_discrete_chooses_greenest_slots_overall_in_time_order():
    slots = make_slots([50, 100, 40, 70, 30])
    request = ChargeRequest(charge_needed_kwh=7, charge_rate_kw=7, deadline=FAR_FUTURE, mode="discrete")
    plan, *_ = plan_charge(slots, request)
    assert [s.intensity.forecast for s in plan] == [40, 30]
    assert [s.start for s in plan] == sorted([s.start for s in plan])


def test_continuous_chooses_greenest_continuous_window():
    #discrete chooses 10, 50. continuous should choose 50, 50
    slots = make_slots([10, 100, 50, 50, 100])
    request = ChargeRequest(charge_needed_kwh=7, charge_rate_kw=7, deadline=FAR_FUTURE, mode="continuous")
    plan, *_ = plan_charge(slots, request)
    assert [s.intensity.forecast for s in plan] == [50, 50]


def test_continuous_has_no_time_gaps():
    # check order of four slots
    slots = make_slots([40, 100, 50, 50, 100, 30, 80, 20])
    request = ChargeRequest(charge_needed_kwh=14, charge_rate_kw=7, deadline=FAR_FUTURE, mode="continuous")
    plan, *_ = plan_charge(slots, request)
    for first, second in zip(plan[:-1], plan[1:]):
        assert first.end == second.start


def test_discrete_mode_counts_last_slot_as_partial():
    # 4 kWh at 7 kW = one full slot (3.5 kWh) + 0.5 kWh in the last one
    # two greenest slots, 20 and 10:  20 * 3.5 + 10 * 0.5 = 75 g
    # best plan, 10 and 25:           10 * 3.5 + 25 * 0.5 = 47.5 g
    slots = make_slots([20, 100, 10, 25])
    request = ChargeRequest(charge_needed_kwh=4, charge_rate_kw=7, deadline=FAR_FUTURE, mode="discrete")
    plan, *_ = plan_charge(slots, request)
    assert [s.intensity.forecast for s in plan] == [10, 25]


def test_continuous_counts_last_slot_as_partial():
    # 4 kWh at 7 kW = one full slot (3.5 kWh) + 0.5 kWh in the last one
    # lowest sum, 60 and 20:    60 * 3.5 + 20 * 0.5 = 220 g
    # charge now, 10 and 100:   10 * 3.5 + 100 * 0.5 = 85 g
    slots = make_slots([10, 100, 60, 20])
    request = ChargeRequest(charge_needed_kwh=4, charge_rate_kw=7, deadline=FAR_FUTURE, mode="continuous")
    plan, *_ = plan_charge(slots, request)
    assert [s.intensity.forecast for s in plan] == [10, 100]


@pytest.mark.parametrize("seed", range(200))
def test_discrete_never_worse_than_continuous_never_worse_than_now(seed):
    rng = random.Random(seed)
    slots = make_slots([rng.randint(0, 300) for _ in range(12)])
    for charge_needed_kwh in [3.5, 4, 7, 7.5, 10.5, 20, 30]:
        request_continuous = ChargeRequest(charge_needed_kwh=charge_needed_kwh, charge_rate_kw=7, deadline=FAR_FUTURE, mode="continuous")
        request_discrete = ChargeRequest(charge_needed_kwh=charge_needed_kwh, charge_rate_kw=7, deadline=FAR_FUTURE, mode="discrete")

        continuous, *_ = plan_charge(slots, request_continuous)
        discrete, *_ = plan_charge(slots, request_discrete)

        discrete_kg = emissions_kg(discrete, request_discrete)
        continuous_kg = emissions_kg(continuous, request_continuous) + 1e-9
        now_kg = emissions_kg(slots[:len(continuous)], request_continuous) + 2e-9

        assert discrete_kg <= continuous_kg + 1e-9
        assert continuous_kg <= now_kg + 1e-9

# --------plan_charge: deadline ------

@pytest.mark.parametrize("mode", ["discrete", "continuous"])
def test_slots_after_deadline_are_ignored(mode):
    slots = make_slots([40, 50, 60, 1, 1]) # the best slots are at the end
    deadline = slots[2].end
    request = ChargeRequest(charge_needed_kwh=7, charge_rate_kw=7, deadline=deadline, mode=mode)
    plan, *_ = plan_charge(slots, request)
    assert [s.intensity.forecast for s in plan] == [40, 50]


def test_slot_ending_at_deadline_is_allowed():
    # deadline at 7am, the 6.30-7am slot should be allowed
    slots = make_slots([100, 50])
    deadline = slots[1].end
    request = ChargeRequest(charge_needed_kwh=3.5, charge_rate_kw=7, deadline=deadline)
    plan, *_ = plan_charge(slots, request)
    assert [s.intensity.forecast for s in plan] == [50]


# --------plan_charge: charge delivered ------
@pytest.mark.parametrize("mode", ["discrete", "continuous"])
def test_enough_slots_give_requested_charge(mode):
    slots = make_slots([50, 100, 40, 70, 30])
    request = ChargeRequest(charge_needed_kwh=8, charge_rate_kw=7, deadline=FAR_FUTURE, mode=mode)
    _, charge_delivered_kwh, _ = plan_charge(slots, request)
    assert charge_delivered_kwh == 8


@pytest.mark.parametrize("mode", ["discrete", "continuous"])
def test_not_enough_slots_give_partial_charge(mode):
    slots = make_slots([50, 100])
    request = ChargeRequest(charge_needed_kwh=8, charge_rate_kw=7, deadline=FAR_FUTURE, mode=mode)
    _, charge_delivered_kwh, _ = plan_charge(slots, request)
    assert charge_delivered_kwh == 7


# --------plan_charge: fully charged bool ------
@pytest.mark.parametrize("mode", ["discrete", "continuous"])
def test_not_enough_time_to_charge_to_completion(mode):
    slots = make_slots([100, 50, 10, 40])
    deadline = slots[1].end  # 2 slots before deadline
    request = ChargeRequest(charge_needed_kwh=14, charge_rate_kw=7, deadline=deadline, mode=mode)
    plan,_ ,fully_charged = plan_charge(slots, request) #4 slots needed to charge fully
    assert [s.intensity.forecast for s in plan] == [100, 50]
    assert fully_charged == False


@pytest.mark.parametrize("mode", ["discrete", "continuous"])
def test_enough_time_to_charge_to_completion(mode):
    slots = make_slots([100, 50, 10, 40])
    request = ChargeRequest(charge_needed_kwh=7, charge_rate_kw=7, deadline=FAR_FUTURE, mode=mode)
    *_, fully_charged = plan_charge(slots, request) #2 slots needed
    assert fully_charged == True
