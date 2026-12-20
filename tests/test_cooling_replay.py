"""Synthetic summer cases only. No household readings or equipment writes."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from custom_components.hvac_manager import cooling_replay as lab
from custom_components.hvac_manager.const import POLICY
from custom_components.hvac_manager.inputs import HOUR, MINUTE
from custom_components.hvac_manager.model import Building, Model
from custom_components.hvac_manager.types import (
    ForecastSlot,
    Peak,
    Snapshot,
    Thermostat,
)

NOW = datetime(2030, 7, 15, 14, tzinfo=UTC)
START = NOW + 4 * HOUR
END = START + 2 * HOUR
MODEL = Model(
    thermal={"outdoor": 0.08, "slow": 0.1, "cool": -4.5},
    moisture={"exchange": 0.05, "removal": -0.0006},
    errors={"cool": 0.02},
)
EQUIPMENT = {
    **POLICY,
    "deadband": 0.5,
    "cycle_minutes": 5,
    "off_minutes": 5,
    "action_minutes": 20,
    "ac_kw": 3.2,
}
SLOTS = tuple(
    ForecastSlot(
        NOW + i * HOUR,
        NOW + (i + 1) * HOUR,
        94,
        35,
        price=0.60 if 4 <= i < 6 else 0.05,
        weather_issue=NOW,
    )
    for i in range(12)
)
AS_OF = {s.start: NOW for s in SLOTS}
SNAP = Snapshot(
    NOW,
    1,
    Thermostat("cool", "idle"),
    76,
    46,
    94,
    35,
    (False, False),
    SLOTS,
    intended_mode="cool",
)


def run(snap=SNAP, model=MODEL, settings=EQUIPMENT, as_of=AS_OF, **options):
    return lab.replay(snap, model, settings, (71, 82), START, END, 76, as_of, **options)


def test_shift_load_and_compare_both_trajectories():
    result = run()
    assert result.evaluated == 33
    assert result.status == "precool", result
    a, b = result.selected, result.reference
    assert a.minimum_savings == min(
        b.nominal_cost - a.nominal_cost, b.conservative_cost - a.conservative_cost
    )
    assert a.minimum_savings >= 0.01 and a.max_rh <= 60
    assert result == run()


def test_flat_rate_one_step_rounding_does_not_select_precooling():
    flat = tuple(replace(s, price=0.12) for s in SLOTS)
    result = run(replace(SNAP, forecasts=flat))
    assert result.status == "reference"
    assert result.selected == result.reference


def test_zero_prices_and_missing_or_future_input():
    assert (
        run(replace(SNAP, forecasts=tuple(replace(s, price=0) for s in SLOTS))).status
        == "reference"
    )
    assert run(as_of={**AS_OF, NOW: NOW + MINUTE}).status == "incomplete_as_of_inputs"
    assert run(replace(SNAP, forecasts=SLOTS[:-1])).status == "incomplete_as_of_inputs"
    assert run(replace(SNAP, forecasts=SLOTS + SLOTS[:1])).status == "duplicate_hours"
    assert run(replace(SNAP, doors=(True, False))).selected is None
    assert run(model=replace(MODEL, moisture={})).selected is None
    assert run(settings={**EQUIPMENT, "ac_kw": None}).selected is None
    assert run(max_rh=45).selected is None


def test_mandatory_event_and_lead_remain_off_in_all_trials(monkeypatch):
    event = Peak("peak", START, END, START - 10 * MINUTE, ("pjm",), NOW)
    real = lab.simulate
    calls = []

    def audit(*args, **kwargs):
        result = real(*args, **kwargs)
        protected = [s for s in result.steps if event.protect_from <= s.start < END]
        assert protected and all(
            s.demand.mode == "off" and s.runtime == 0 for s in protected
        )
        calls.append(1)
        return result

    monkeypatch.setattr(lab, "simulate", audit)
    result = run(replace(SNAP, peaks=(event,)))
    assert len(calls) == 2 * result.evaluated and len(calls) > 2


@pytest.mark.parametrize(
    "end", [Building(76.6, 76, 0.01), Building(76, 75, 0.01), Building(76, 76, 0.013)]
)
def test_terminal_service_must_match(end):
    assert not lab.equivalent(Building(76, 76, 0.01), end)


def test_signed_future_prices_can_reward_staying_on_reference():
    slots = tuple(
        replace(s, price=-0.40 if 4 <= i < 6 else 0) for i, s in enumerate(SLOTS)
    )
    result = run(replace(SNAP, forecasts=slots))
    assert result.reference.nominal_cost < 0
    assert result.status == "reference"


def test_no_future_declaration_or_weather_even_with_a_recent_observation():
    late = Peak("future", START, END, START, ("pjm",), NOW + HOUR)
    assert run(replace(SNAP, peaks=(late,))).status == "invalid_peak_evidence"
    revised = replace(SLOTS[0], weather_observed=NOW, weather_issue=NOW + HOUR)
    assert run(replace(SNAP, forecasts=(revised, *SLOTS[1:]))).selected is None


def test_damp_outdoor_air_and_failed_recovery_are_not_certified():
    humid = tuple(replace(s, humidity=98) for s in SLOTS)
    assert (
        run(replace(SNAP, forecasts=humid), max_rh=49).status
        == "reference_not_comparable"
    )
    assert run(settings={**EQUIPMENT, "action_minutes": None}).selected is None
