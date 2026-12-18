from dataclasses import replace
from datetime import UTC, datetime

import pytest

from custom_components.hvac_manager.comparison import compare_schedules, result_at
from custom_components.hvac_manager.const import CHICAGO, POLICY
from custom_components.hvac_manager.inputs import HOUR, MINUTE
from custom_components.hvac_manager.model import Building, Model
from custom_components.hvac_manager.planner import Evaluation, plan, simulate
from custom_components.hvac_manager.types import (
    Demand,
    ForecastSlot,
    Hold,
    Peak,
    PlanStep,
    Ready,
    Snapshot,
    Thermostat,
)

NOW = datetime(2032, 1, 1, 16, tzinfo=UTC)
DEADLINE = NOW + 4 * HOUR
BOUNDS = (65, 80)
OCCUPIED = Demand("heat", 70)
MODEL = Model(
    thermal={"outdoor": 0.026, "slow": 0.16, "small": 4, "large": 7},
    errors={"heat": 0.015},
)
SETTINGS = {
    **POLICY,
    "deadband": 0.45,
    "heat1_kw": 0.6,
    "heat2_kw": 0.7,
    "heat1_btuh": 45000,
    "heat2_btuh": 50000,
    "stage_delta": 2.2,
    "stage_minutes": 120,
    "cycle_minutes": 3,
    "run_on_minutes": 1,
}
GAS = {(NOW + i * HOUR).astimezone(CHICAGO).date(): 0.65 for i in range(36)}


def snapshot(prices=(0.12,) * 4):
    slots = tuple(
        ForecastSlot(
            NOW + i * HOUR,
            NOW + (i + 1) * HOUR,
            30,
            65,
            price=prices[i] if i < 4 else 0.12,
            weather_issue=NOW,
        )
        for i in range(36)
    )
    return Snapshot(
        NOW,
        1,
        Thermostat("heat", "idle"),
        70,
        45,
        30,
        60,
        (False, False),
        slots,
        ready=Ready(70, DEADLINE, "heat"),
        intended_mode="heat",
    )


def recovery(start, duration, target):
    return {
        NOW + i * MINUTE: Demand(
            "heat", 67 if i < start else target, reason="preparation"
        )
        for i in range(0, start + duration, 15)
    }


def intervention_settings(reverse="off"):
    return {
        **SETTINGS,
        "stage_source": "climate.synthetic",
        "action_minutes": 10,
        "ecobee_thresholds": {
            "staging_rule": "temperature",
            "heat_stage_2_temp_delta": 4,
            "reverse_staging": reverse,
            "heat_differential": 1,
        },
    }


def stage_intervention(thermostat, proposed, *, reverse="off", delay=0):
    snap = replace(snapshot(), indoor=68, thermostat=thermostat, ready=None)
    grid = [NOW, NOW + 10 * MINUTE]
    demands = [proposed]
    if delay:
        grid.insert(1, NOW + delay * MINUTE)
        demands.insert(0, Demand("heat", thermostat.target))
    return simulate(
        snap,
        grid,
        demands,
        MODEL,
        intervention_settings(reverse),
        GAS,
        BOUNDS,
        exact_timers=True,
        opening_stage_evidence=True,
    )


@pytest.mark.parametrize(
    "old_target,new_target,first_stage",
    [
        (69, 73, "large call · inferred stage 2"),
        (69, 72, "large call · inferred stage 2"),
        (69, 71.99, "small call · observed stage 1"),
        (69, 69, "small call · observed stage 1"),
        (73, 73, "small call · observed stage 1"),
    ],
)
def test_immediate_retarget_uses_verified_temperature_threshold(
    old_target, new_target, first_stage
):
    thermostat = Thermostat("heat", "heating", old_target, heating_stage=1)
    result = stage_intervention(thermostat, Demand("heat", new_target))
    assert result.steps[0].stage == first_stage
    assert thermostat.heating_stage == 1 and thermostat.target == old_target


def test_immediate_retarget_uses_heating_low_in_dual_setpoint_mode():
    thermostat = Thermostat(
        "heat_cool", "heating", target=75, low=69, high=79, heating_stage=1
    )
    result = stage_intervention(thermostat, Demand("heat_cool", low=73, high=79))
    assert result.steps[0].stage == "large call · inferred stage 2"


@pytest.mark.parametrize(
    "reverse,expected",
    [
        ("off", "large call · observed stage 2"),
        ("on", "small call · inferred stage 1"),
    ],
)
def test_immediate_reverse_threshold_respects_verified_setting(reverse, expected):
    thermostat = Thermostat("heat", "heating", 73, heating_stage=2)
    result = stage_intervention(thermostat, Demand("heat", 68.5), reverse=reverse)
    assert result.steps[0].stage == expected


@pytest.mark.parametrize("stage", [None, 1])
def test_missing_prior_target_cannot_establish_stage_transition(stage):
    thermostat = Thermostat("heat", "heating", heating_stage=stage)
    result = stage_intervention(thermostat, Demand("heat", 73))
    if stage is None:
        assert result.cost is None
        assert all(step.therms is None for step in result.steps)
    else:
        assert all(
            step.stage == "small call · observed stage 1" for step in result.steps
        )


def test_immediate_and_one_minute_delayed_retarget_both_enter_stage_two():
    thermostat = Thermostat("heat", "heating", 69, heating_stage=1)
    proposed = Demand("heat", 73)
    immediate = stage_intervention(thermostat, proposed)
    delayed = stage_intervention(thermostat, proposed, delay=1)
    assert delayed.steps[0].stage == "small call · observed stage 1"
    assert delayed.steps[0].runtime == 1
    assert (
        sum(
            s.runtime
            for s in delayed.steps
            if s.stage == "large call · inferred stage 2"
        )
        == 9
    )
    assert (
        sum(
            s.runtime
            for s in immediate.steps
            if s.stage == "large call · inferred stage 2"
        )
        == 10
    )


def test_retargeting_active_heat_restores_reference_readiness_and_economic_comparison():
    snap = replace(
        snapshot((1.4, 1.4, 0.04, 0.04)),
        indoor=68,
        thermostat=Thermostat("heat", "heating", 69, heating_stage=1),
        ready=Ready(73, DEADLINE, "heat"),
    )
    alternatives = {str(i): recovery(i, 60, 73) for i in range(15, 181, 15)}
    result = compare_schedules(
        snap,
        MODEL,
        intervention_settings(),
        GAS,
        BOUNDS,
        alternatives,
        occupied=Demand("heat", 73),
    )
    reference = result.candidates[0]
    assert reference.nominal_ready and reference.conservative_ready
    assert reference.stage_minutes["large call · inferred stage 2"] > 0
    assert result.disposition == "economic_comparison"
    assert result.chosen == "180"
    assert (
        next(row for row in result.candidates if row.name == result.chosen).savings > 0
    )


@pytest.mark.parametrize("partial_native", [False, True])
def test_opening_observed_stage_is_distinct_from_generic_future_staging(partial_native):
    snap = snapshot((1.4, 1.4, 0.04, 0.04))
    alternatives = {
        f"{minute}/{target}": recovery(minute, 60, target)
        for minute in range(15, 181, 15)
        for target in (70, 71, 72)
    }
    settings = {**SETTINGS, "stage_source": "climate.synthetic", "action_minutes": 1}
    if partial_native:
        settings["ecobee_thresholds"] = {"heat_dissipation_time": 60}

    def evaluate(stage):
        return compare_schedules(
            replace(
                snap, thermostat=Thermostat("heat", "heating", heating_stage=stage)
            ),
            MODEL,
            settings,
            GAS,
            BOUNDS,
            alternatives,
            occupied=OCCUPIED,
        )

    known = evaluate(2)
    unknown = evaluate(None)
    assert unknown.candidates[0].cost is None
    assert unknown.candidates[0].coverage["unknown_gas_usage_intervals"] > 0
    assert all(row.savings is None for row in unknown.candidates)
    assert known.candidates[0].cost is not None
    assert known.candidates[0].stage_minutes["large call · observed stage 2"] > 0
    assert known.candidates[0].stage_minutes["small call · inferred stage 1"] > 0


def test_optional_unpriced_tail_does_not_replace_valid_24_hour_comparison():
    snap = snapshot((0.04, 0.04, 2.10, 2.10))
    unpriced = replace(
        snap,
        forecasts=tuple(
            slot if index < 24 else replace(slot, price=None)
            for index, slot in enumerate(snap.forecasts)
        ),
    )
    early = {"early": recovery(30, 60, 72)}
    both = {**early, "late": recovery(165, 75, 70)}
    reference = compare_schedules(
        unpriced, MODEL, SETTINGS, GAS, BOUNDS, early, occupied=OCCUPIED
    )
    result = compare_schedules(
        unpriced, MODEL, SETTINGS, GAS, BOUNDS, both, occupied=OCCUPIED
    )
    assert result.horizon == reference.horizon == NOW + 24 * HOUR
    assert result.chosen == reference.chosen == "early"
    assert result.candidates[:2] == reference.candidates
    assert result.candidates[1].savings == pytest.approx(0.585533333333333)
    assert result.candidates[2].savings is None
    assert any(
        reason.startswith("terminal_") for reason in result.candidates[2].reasons
    )


def test_supported_tail_uses_one_horizon_and_missing_mandatory_tail_keeps_it_unpriced():
    snap = snapshot((0.04, 0.04, 2.10, 2.10))
    both = {"early": recovery(30, 60, 72), "late": recovery(165, 75, 70)}
    extended = compare_schedules(
        snap, MODEL, SETTINGS, GAS, BOUNDS, both, occupied=OCCUPIED
    )
    assert extended.horizon == NOW + 30 * HOUR
    assert all(
        row.coverage["nominal_complete"] and row.coverage["conservative_complete"]
        for row in extended.candidates
    )
    assert all(row.savings is not None for row in extended.candidates)
    peak = Peak(
        "synthetic",
        NOW + 19 * HOUR,
        NOW + 20 * HOUR,
        NOW + 19 * HOUR,
        ("synthetic",),
        NOW,
    )
    incomplete = replace(
        snap,
        peaks=(peak,),
        forecasts=tuple(
            slot if index < 24 else replace(slot, price=None)
            for index, slot in enumerate(snap.forecasts)
        ),
    )
    required = compare_schedules(
        incomplete, MODEL, SETTINGS, GAS, BOUNDS, both, occupied=OCCUPIED
    )
    assert required.horizon == NOW + 26 * HOUR
    assert all(row.savings is None for row in required.candidates)
    assert "incomplete_cost_inputs" in required.candidates[0].reasons


def test_opening_stage_evidence_respects_verified_reverse_staging_only_in_shadow():
    start = replace(
        snapshot(),
        indoor=68.6,
        thermostat=Thermostat("heat", "heating", heating_stage=2),
        ready=None,
    )
    grid = [NOW, NOW + 10 * MINUTE]
    generic = {**SETTINGS, "stage_source": "climate.synthetic", "action_minutes": 1}
    no_reverse = simulate(
        start,
        grid,
        [OCCUPIED],
        MODEL,
        generic,
        GAS,
        BOUNDS,
        exact_timers=True,
        opening_stage_evidence=True,
    )
    assert [step.stage for step in no_reverse.steps] == [
        "large call · observed stage 2"
    ] * 2
    # At the same temperature, the first forward step crosses the verified
    # reverse-staging differential but has not reached the shutoff target.
    configured = {
        **generic,
        "ecobee_thresholds": {"reverse_staging": "on", "heat_differential": 1},
    }
    reverse = simulate(
        start,
        grid,
        [OCCUPIED],
        MODEL,
        configured,
        GAS,
        BOUNDS,
        exact_timers=True,
        opening_stage_evidence=True,
    )
    assert [step.stage for step in reverse.steps] == [
        "large call · observed stage 2",
        "small call · inferred stage 1",
    ]
    legacy = simulate(start, grid, [OCCUPIED], MODEL, generic, GAS, BOUNDS)
    legacy_without = simulate(
        replace(start, thermostat=replace(start.thermostat, heating_stage=None)),
        grid,
        [OCCUPIED],
        MODEL,
        generic,
        GAS,
        BOUNDS,
    )
    assert legacy == legacy_without


def test_unknown_opening_recovers_after_crossing_verified_runtime_trigger():
    snap = replace(
        snapshot(), indoor=68, thermostat=Thermostat("heat", "heating"), ready=None
    )
    settings = {
        **SETTINGS,
        "stage_source": "climate.synthetic",
        "action_minutes": 4,
        "ecobee_thresholds": {"staging_rule": "runtime", "heat_stage_1_max_runtime": 5},
    }
    result = simulate(
        snap,
        [NOW, NOW + 5 * MINUTE],
        [OCCUPIED],
        MODEL,
        settings,
        GAS,
        BOUNDS,
        opening_stage_evidence=True,
        exact_timers=True,
    )
    assert result.steps[0].runtime == 1 and result.steps[0].therms is None
    assert result.steps[1].runtime == 4 and result.steps[1].therms is not None
    assert result.steps[1].stage == "large call · inferred stage 2"
    assert result.cost is None


@pytest.mark.parametrize(
    "prices,winner",
    [
        ((0.04, 0.04, 2.10, 2.10), "early-stage-two"),
        ((-0.3, 1.40, 1.40, 1.40), "early-stage-two"),
        ((1.4, 1.4, 0.04, 0.04), "late"),
    ],
)
def test_signed_prices_choose_early_or_late_recovery_and_stage_two_can_save(
    prices, winner
):
    alternatives = {
        "early-stage-two": recovery(30, 60, 72),
        "early-stage-one": recovery(30, 60, 70),
        "late": recovery(165, 75, 70),
        "late-misses": recovery(180, 60, 72),
    }
    result = compare_schedules(
        snapshot(prices), MODEL, SETTINGS, GAS, BOUNDS, alternatives, occupied=OCCUPIED
    )
    candidates = {row.name: row for row in result.candidates}
    row = candidates[winner]
    assert result.chosen == winner
    assert result.disposition == "economic_comparison"
    assert NOW + 24 * HOUR <= result.horizon <= NOW + 30 * HOUR
    assert row.nominal_ready and row.conservative_ready and row.savings >= 0.01
    assert row.cost == pytest.approx(
        row.energy["electric_cost"] + row.energy["gas_cost"]
    )
    assert row.savings == pytest.approx(candidates["reference"].cost - row.cost)
    assert candidates["late-misses"].savings is None
    if winner == "early-stage-two":
        assert row.stage_minutes["large call · inferred stage 2"] > candidates[
            "early-stage-one"
        ].stage_minutes.get("large call · inferred stage 2", 0)
        assert row.cost < candidates["early-stage-one"].cost


def test_deadline_hold_peak_horizon_and_missing_weather_cannot_be_bypassed():
    snap = snapshot()
    peak = Peak("test", NOW + 5 * HOUR, NOW + 6 * HOUR, NOW + 4 * HOUR, ("test",), NOW)
    snap = replace(snap, peaks=(peak,), hold=Hold(68, NOW + 30 * MINUTE, "heat"))
    edits = {
        "hold": {NOW: Demand("heat", 73)},
        "peak": {peak.protect_from: Demand("heat", 73)},
    }
    result = compare_schedules(
        snap, MODEL, SETTINGS, GAS, BOUNDS, edits, occupied=OCCUPIED
    )
    assert all("immutable_schedule" in row.reasons for row in result.candidates[1:])
    truncated = replace(snap, forecasts=snap.forecasts[:23])
    result = compare_schedules(
        truncated, MODEL, SETTINGS, GAS, BOUNDS, {}, occupied=OCCUPIED
    )
    assert result.candidates[0].reasons == ("incomplete_weather",)
    beyond = replace(snap, ready=Ready(70, NOW + 36 * HOUR, "heat"))
    result = compare_schedules(
        beyond, MODEL, SETTINGS, GAS, BOUNDS, {}, occupied=OCCUPIED
    )
    assert result.candidates[0].reasons == ("horizon_cap",)


def test_unknown_cost_inputs_have_no_point_winner_or_control_effect():
    snap = snapshot((None,) * 4)
    # Use a pinned deadline for the legacy planner so running the Shadow
    # comparison cannot introduce any wall-time-dependent sweep differences.
    legacy = plan(snap, MODEL, SETTINGS, GAS, BOUNDS, deadline=0)
    result = compare_schedules(
        snap,
        MODEL,
        SETTINGS,
        {},
        BOUNDS,
        {"late": recovery(165, 75, 70)},
        occupied=OCCUPIED,
    )
    assert "incomplete_cost_inputs" in result.candidates[0].reasons
    assert all(row.savings is None for row in result.candidates)
    assert plan(snap, MODEL, SETTINGS, GAS, BOUNDS, deadline=0) == legacy


def trace(
    air=70,
    slow=70,
    deadline_air=70,
    end=DEADLINE + 15 * MINUTE,
    cost=5,
    violations=(0, 0, 0),
):
    steps = (
        PlanStep(
            NOW,
            DEADLINE,
            OCCUPIED,
            deadline_air,
            None,
            cost=cost,
            electric_cost=cost,
            gas_cost=0,
        ),
        PlanStep(
            DEADLINE, end, OCCUPIED, air, None, cost=0, electric_cost=0, gas_cost=0
        ),
    )
    return Evaluation(
        steps, Building(air, slow, None), violations, 0, 0, cost, True, DEADLINE, 0
    )


def test_terminal_mass_sensitivity_conservative_deadline_and_unequal_horizons():
    reference = trace(), trace()
    snap = snapshot()
    end = DEADLINE + 15 * MINUTE
    colder = trace(slow=69.65, cost=3)
    strict = result_at("cold", (colder, colder), reference, snap, end, 0.25)
    loose = result_at("cold", (colder, colder), reference, snap, end, 0.5)
    assert strict.reasons == ("terminal_mass",) and strict.savings is None
    assert loose.savings == 2
    late = result_at(
        "late", (colder, trace(deadline_air=68)), reference, snap, end, 0.25
    )
    assert "conservative_readiness" in late.reasons and not late.feasibility
    short = result_at(
        "short", (trace(end=end - MINUTE), colder), reference, snap, end, 0.25
    )
    assert "truncated_horizon" in short.reasons and short.cost is None
    assert short.terminal_air is None and short.conservative_terminal_slow is None
    short_reference = result_at(
        "full",
        (colder, colder),
        (trace(end=end - MINUTE), trace()),
        snap,
        end,
        0.25,
    )
    assert "reference_truncated_horizon" in short_reference.reasons
    assert short_reference.terminal_slow is None and short_reference.savings is None
    incomparable = result_at(
        "comfort", (trace(violations=(1, 0, 0)), colder), reference, snap, end, 0.25
    )
    assert (
        "incomparable_comfort" in incomparable.reasons and incomparable.savings is None
    )


def test_exact_furnace_cycle_expiry_splits_within_the_simulation_step():
    snap = replace(snapshot(), thermostat=Thermostat("heat", "heating"), indoor=74)
    result = simulate(
        snap,
        [NOW, NOW + 10 * MINUTE],
        [OCCUPIED],
        MODEL,
        SETTINGS,
        GAS,
        BOUNDS,
        exact_timers=True,
    )
    assert result.steps[0].end == NOW + 3 * MINUTE
    assert sum(step.runtime for step in result.steps) == 3


def test_exact_compressor_expiry_is_independent_of_furnace_and_at_fractional_step():
    snap = replace(snapshot(), thermostat=Thermostat("cool", "idle"), indoor=75)
    settings = {
        **SETTINGS,
        "ac_kw": 1.5,
        "last_cooling_end": NOW,
        "ecobee_thresholds": {"compressor_min_cycle_off_time": 150},
    }
    result = simulate(
        snap,
        [NOW, NOW + 5 * MINUTE],
        [Demand("cool", 70)],
        MODEL,
        settings,
        GAS,
        BOUNDS,
        exact_timers=True,
    )
    assert [step.runtime for step in result.steps] == [0, 2.5]


def test_comfort_recovery_and_best_effort_display_no_savings():
    snap = replace(snapshot(), indoor=67, ready=Ready(71, NOW + HOUR, "heat"))
    fast = {
        NOW + i * MINUTE: Demand("heat", 73, reason="preparation")
        for i in range(0, 60, 15)
    }
    result = compare_schedules(
        snap, MODEL, SETTINGS, GAS, BOUNDS, {"fast": fast}, occupied=Demand("heat", 69)
    )
    assert result.chosen == "fast"
    assert result.disposition == "comfort_recovery"
    assert result.candidates[1].savings is None
    result = compare_schedules(
        replace(snap, ready=Ready(77, NOW + HOUR, "heat")),
        MODEL,
        SETTINGS,
        GAS,
        BOUNDS,
        {"fast": fast},
        occupied=Demand("heat", 69),
    )
    assert result.chosen == "fast"
    assert result.disposition == "best_effort"
    assert result.candidates[1].savings is None
