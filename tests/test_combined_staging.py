from dataclasses import replace

import pytest
from test_scheduled_recovery import (
    BOUNDS,
    GAS,
    MODEL,
    NOW,
    OCCUPIED,
    SETTINGS,
    cold_return,
)

from custom_components.hvac_manager.inputs import MINUTE
from custom_components.hvac_manager.model import stage_label
from custom_components.hvac_manager.planner import plan, simulate

NATIVE = {
    **SETTINGS["ecobee_thresholds"],
    "staging_rule": "temperature_or_runtime",
    "heat_stage_1_max_runtime": 120,
}
CONFIG = {
    **SETTINGS,
    "ecobee_thresholds": NATIVE,
    "heat1_btuh": 52000,
    "heat2_btuh": 80000,
}


def test_both_triggers_latch_and_reset():
    for gap, elapsed, stage in [(3.99, 119.99, 1), (4, 0, 2), (1, 120, 2)]:
        assert stage_label(gap, elapsed, CONFIG)[1] == stage
    assert stage_label(1, 10, CONFIG, 2)[1] == 2
    assert stage_label(1, 0, CONFIG)[1] == 1
    for key in ("heat_stage_1_max_runtime", "heat_stage_2_temp_delta", "staging_rule"):
        incomplete = {k: v for k, v in NATIVE.items() if k != key}
        assert (
            stage_label(5, 125, {**CONFIG, "ecobee_thresholds": incomplete})[1] is None
        )


def project(
    model=MODEL, stage=1, elapsed=119.5, indoor=70, active=True, recovery=False
):
    snap = cold_return()
    thermostat = replace(
        snap.thermostat, action="heating" if active else "idle", heating_stage=stage
    )
    return simulate(
        replace(snap, indoor=indoor, thermostat=thermostat),
        [NOW, NOW + 5 * MINUTE],
        [OCCUPIED],
        model,
        {**CONFIG, "action_minutes": elapsed},
        GAS,
        BOUNDS,
        opening_stage_evidence=recovery,
        exact_timers=recovery,
    )


@pytest.mark.parametrize("recovery", [False, True])
def test_split_cost_and_preserve_opening_evidence(recovery):
    first, last = project(recovery=recovery).steps
    assert first.end == last.start == NOW + 0.5 * MINUTE
    assert "observed stage 1" in first.stage and "inferred stage 2" in last.stage
    assert first.therms == pytest.approx(0.52 * 0.5 / 60)
    assert last.therms == pytest.approx(0.8 * 4.5 / 60)
    assert last.kwh == pytest.approx(CONFIG["heat2_kw"] * 4.5 / 60)
    assert project(stage=None, recovery=recovery).cost is None
    assert (
        "observed stage 1"
        in project(elapsed=10, indoor=67, recovery=recovery).steps[0].stage
    )


def test_capacity_is_only_a_forecast_prior():
    small = replace(
        MODEL, thermal={k: v for k, v in MODEL.thermal.items() if k != "large"}
    )

    def start(model):
        return project(model, None, 0, 68, False).steps[0]

    estimate = start(small)
    assert "capacity estimate" in estimate.stage
    expected = replace(small, thermal={**small.thermal, "large": 4 * 80000 / 52000})
    assert estimate.temperature == pytest.approx(start(expected).temperature)
    assert "large" not in small.thermal
    assert "capacity estimate" not in start(MODEL).stage
    assert start(MODEL).temperature < estimate.temperature


def test_daily_heating_plan_prices_only_verified_cycles():
    snap = replace(cold_return(), ready=None, indoor=66)

    def daily(settings):
        return plan(snap, MODEL, settings, GAS, BOUNDS, deadline=0)

    # Freeze schedule edits so both outcomes have the same terminal state.
    result = daily(CONFIG)
    assert result.cost is not None and result.baseline is not None
    unknown = daily(
        {**CONFIG, "ecobee_thresholds": {**NATIVE, "staging_rule": "unverified"}}
    )
    assert unknown.cost is None and unknown.baseline is None
