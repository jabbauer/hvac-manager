from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from math import sin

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

from custom_components.hvac_manager import calibration
from custom_components.hvac_manager.calibration import (
    calibrate,
    fitted_terms,
    residual_terms,
    windows,
)
from custom_components.hvac_manager.inputs import ECOBEE_STAGE_MISMATCH, HOUR, MINUTE
from custom_components.hvac_manager.model import (
    Building,
    Model,
    advance,
    opening_stage_transition,
    stage_label,
)
from custom_components.hvac_manager.planner import plan, simulate
from custom_components.hvac_manager.stage_recovery import (
    CALL_LIMIT,
    FullCalls,
    StageRecovery,
)
from custom_components.hvac_manager.types import Thermostat

SOURCE = "climate.synthetic"
SAMPLES = "climate.synthetic/sensor.synthetic/sensor.synthetic_rh"
TRUE = Model(
    thermal={
        "outdoor": 0.025,
        "slow": 0.17,
        "small": 4.4,
        "large": 6.1,
        "intercept": 0.04,
    }
)
OLD = Model(thermal={"outdoor": 0.033, "slow": 0.1, "small": 3.0, "large": 4.35})


def known_call(index, stage, *, short=False, gap=34, opening=None, switch=5):
    now = NOW - timedelta(days=26) + index * 8 * HOUR
    air = 68 + 1.5 * sin(index)
    building = Building(air, air + 2 * sin(index * 0.8))
    points = []
    duration = 5 if short else 29 + index % 6
    stage_minutes = {}
    for minute in range(duration + 16):
        outdoor = air - gap + 2 * sin(index + minute / 30)
        heating = minute < duration
        active = opening if opening is not None and minute < switch else stage
        if heating:
            stage_minutes[str(active)] = stage_minutes.get(str(active), 0) + 1
        points.append(
            {
                "at": (now + minute * MINUTE).timestamp(),
                "air": building.air,
                "slow": building.slow,
                "outdoor": outdoor,
                "valid": True,
                "stage": active if heating else None,
                "stage_quality": f"Ecobee stage {active}"
                if heating
                else "Ecobee reporting",
                "action": "heating" if heating else "idle",
                "target": None,
            }
        )
        building = advance(
            OLD if minute < 7 else TRUE,
            building,
            1 / 60,
            outdoor,
            None,
            heating and active == 1,
            heating and active == 2,
        )
    for point in points:
        point["target"] = points[duration]["air"]
    return {
        "id": now.isoformat(),
        "start": points[0]["at"],
        "end": points[duration]["at"],
        "points": points,
        "source": SOURCE,
        "sample_source": SAMPLES,
        "complete": True,
        "short": short,
        "verified_fractions": {
            stage: minutes / duration for stage, minutes in stage_minutes.items()
        },
    }


def historical_base(gap=34):
    origin = NOW - timedelta(days=44)
    state = Building(68, 68)
    rows = [
        {
            "time": origin.timestamp(),
            "air": state.air,
            "rh": None,
            "outdoor": 34,
            "source": SAMPLES,
            "valid": True,
            "small": 0,
            "large": 0,
            "cool": 0,
        }
    ]
    for index in range(220):
        stage = (0, 1, 0, 2, 0, 1, 2)[index % 7]
        outdoor = state.air - gap + 3 * sin(index * 0.43)
        end = advance(OLD, state, 0.25, outdoor, None, stage == 1, stage == 2)
        for step in (1, 2, 3):
            rows.append(
                {
                    "time": (origin + (15 * index + 5 * step) * MINUTE).timestamp(),
                    "air": state.air + (end.air - state.air) * step / 3,
                    "rh": None,
                    "outdoor": outdoor,
                    "source": SAMPLES,
                    "valid": True,
                    "small": float(stage == 1),
                    "large": float(stage == 2),
                    "cool": 0,
                }
            )
        state = end
    return rows


def training_fixture(gap=34):
    return [
        known_call(i, i % 2 + 1, short=i in (37, 45), gap=gap) for i in range(48)
    ], historical_base(gap)


@pytest.mark.parametrize("opening,main", [(1, 2), (2, 1)])
def test_warmup_only_stage_does_not_validate(opening, main):
    calls, observations = training_fixture()
    held = [known_call(i, main, opening=opening) for i in range(36, 48)]
    profile, report = calibrate(
        calls[:36] + held, observations, gap=34, as_of=NOW.timestamp(), source=SOURCE
    )
    print(
        "Warm-up-only stage",
        opening,
        "selected",
        profile.stages if profile else None,
        "stage results",
        report["validation"].get(profile.approach if profile else "verified"),
    )
    assert all(call["verified_fractions"][str(opening)] > 0 for call in held)
    assert profile is not None and profile.stages == (main,)
    assert profile.heat(opening, 69, 35, 20) is None
    assert report["stage_validation"][profile.approach][str(opening)]["calls"] == 0
    assert (
        report["stage_validation"][profile.approach][str(opening)]["reason"]
        == "no_eligible_exposure"
    )
    assert not report["future_automatic_sample_gate"][str(opening)]


def test_removing_a_stage_from_holdout_never_changes_training_terms():
    calls, observations = training_fixture()

    def fit(held):
        return calibrate(
            calls[:36] + held,
            observations,
            gap=34,
            as_of=NOW.timestamp(),
            source=SOURCE,
        )[1]

    both = fit(calls[36:])
    one = fit([known_call(i, 2) for i in range(36, 48)])
    assert one["candidate_terms"] == both["candidate_terms"]
    assert one["training_baseline"] == both["training_baseline"]


def test_stage_exposure_uses_one_call_vote_and_rejects_sparse_holdout():
    calls, observations = training_fixture()
    held = [
        known_call(i, 2, opening=1, switch=19 if i < 38 else 5, short=i == 47)
        for i in range(36, 48)
    ]
    profile, report = calibrate(
        calls[:36] + held, observations, gap=34, as_of=NOW.timestamp(), source=SOURCE
    )
    assert profile is not None and profile.stages == (2,)
    exposures = report["stage_validation"][profile.approach]
    assert (
        exposures["1"]["calls"] == 2
        and exposures["1"]["reason"] == "insufficient_holdout_exposure"
    )
    assert exposures["2"]["calls"] == 10
    assert report["validation"][profile.approach]["all"]["calls"] == 12


def test_harmful_stage_does_not_ride_the_other_stages_gain(monkeypatch):
    calls, observations = training_fixture()
    held = [known_call(i, 2, opening=1, switch=19) for i in range(36, 48)]
    monkeypatch.setattr(calibration, "residual_terms", lambda *_: None)
    fit = calibration.fitted_terms
    monkeypatch.setattr(
        calibration, "fitted_terms", lambda *args: {**fit(*args), "small": 0.6}
    )
    profile, report = calibrate(
        calls[:36] + held, observations, gap=34, as_of=NOW.timestamp(), source=SOURCE
    )
    assert profile is not None and profile.stages == (2,)
    evaluation = report["stage_validation"]["verified"]
    assert evaluation["1"]["calls"] == 12 and evaluation["2"]["calls"] == 10
    assert evaluation["1"]["reason"] == "stage_holdout_did_not_improve"
    assert evaluation["1"]["adjusted"]["mae"] > evaluation["1"]["ablated"]["mae"]
    assert evaluation["2"]["adjusted"]["mae"] < evaluation["2"]["ablated"]["mae"]


def test_verified_coefficients_and_simpler_calibration_chronological_holdout():
    calls, observations = training_fixture()
    counts = [windows(call) for call in calls[:36]]
    terms = fitted_terms(counts, (1, 2), lambda: False)
    for name in TRUE.thermal:
        assert terms[name] == pytest.approx(TRUE.thermal[name], abs=1e-8)
    profile, report = calibrate(
        calls, observations, gap=34, as_of=NOW.timestamp(), source=SOURCE
    )
    print("Calibration replay:", report)
    assert report["training_calls"] == {"1": 18, "2": 18}
    assert report["holdout_calls"] == 12
    assert profile is not None and set(report["validation"]) == {
        "baseline",
        "verified",
        "residual",
    }
    assert profile.heat(1, 69, 35, 6.99) is None
    assert profile.heat(1, 69, 24.99, 7) is None
    assert profile.heat(1, 69, 25, 7) is not None
    for stage in ("1", "2"):
        before, after = (
            report["validation"][scheme][stage]
            for scheme in ("baseline", profile.approach)
        )
        assert after["mae"] < before["mae"] * 0.9
        assert after["deadline_misses"] <= before["deadline_misses"]
        assert (
            after["calls"] == (6 if stage == "1" else 4) and 0 <= after["coverage"] <= 1
        )
        assert len(after["coverage_95"]) == 2
    assert not any(report["future_automatic_sample_gate"].values())


def test_holdout_changes_cannot_leak_into_base_or_stage_terms():
    calls, observations = training_fixture()
    before = calibrate(
        calls, observations, gap=34, as_of=NOW.timestamp(), source=SOURCE
    )[1]
    tampered = deepcopy(calls)
    for call in tampered[36:]:
        for point in call["points"][1:]:
            point["air"] += 0.6
    late_rows = [
        {
            **row,
            "time": before["holdout_start"] + i * 300,
            "air": row["air"] + 10,
            "outdoor": row["outdoor"] + 10,
        }
        for i, row in enumerate(observations)
    ]
    after = calibrate(
        tampered, observations + late_rows, gap=34, as_of=NOW.timestamp(), source=SOURCE
    )[1]
    assert before["training_baseline"] == after["training_baseline"]
    assert before["candidate_terms"] == after["candidate_terms"]
    assert before["validation"]["baseline"] != after["validation"]["baseline"]


def test_equal_validated_fit_prefers_one_residual_model(monkeypatch):
    calls, observations = training_fixture()
    old = {"model": None}
    fit = calibration.residual_terms

    def residual(grouped, baseline, stages, expired):
        old["model"] = baseline
        old["corrections"] = fit(grouped, baseline, stages, expired)
        return old["corrections"]

    def equivalent(_grouped, _stages, _expired):
        base = old["model"].thermal
        return {
            **base,
            "small": base["small"] + old["corrections"][1],
            "large": base["large"] + old["corrections"][2],
        }

    monkeypatch.setattr(calibration, "residual_terms", residual)
    monkeypatch.setattr(calibration, "fitted_terms", equivalent)
    profile, report = calibrate(
        calls, observations, gap=34, as_of=NOW.timestamp(), source=SOURCE
    )
    assert profile.approach == "residual"
    assert report["validation"]["residual"] == report["validation"]["verified"]


def test_sparse_stage_extrapolation_and_unverified_windows_remain_inactive():
    calls = [known_call(i, 2 if i in (1, 41) else 1) for i in range(48)]
    profile, report = calibrate(
        calls, historical_base(), gap=34, as_of=NOW.timestamp(), source=SOURCE
    )
    assert report["training_calls"]["2"] == 1
    assert profile is None or profile.heat(2, 69, 35, 30) is None
    profile, report = calibrate(
        calls, historical_base(), gap=60, as_of=NOW.timestamp(), source=SOURCE
    )
    assert profile is None and report["training_calls"] == {"1": 0, "2": 0}
    contaminated = known_call(0, 2)
    for point in contaminated["points"]:
        if point["action"] == "heating":
            point["stage_quality"] = "reconciled startup Stage 1"
    assert all(stage == 0 for stage, _ in windows(contaminated))
    assert all(stage == 0 for stage, _ in windows(known_call(4, 1, short=True)))


def test_multiple_windows_from_one_call_get_one_shrunken_residual_vote():
    call = known_call(0, 1)
    clean = [(stage, group[:10]) for stage, group in windows(call) if stage == 1]
    assert len(clean) == 1
    assert residual_terms([clean], OLD, (1,), lambda: False) == pytest.approx(
        residual_terms([clean * 4], OLD, (1,), lambda: False)
    )
    scarred = known_call(2, 1)
    scarred["points"][20]["valid"] = False
    assert all(
        left["valid"] and right["valid"]
        for stage, group in windows(scarred)
        if stage == 1
        for left, right in group
    )


def test_capture_keeps_one_call_through_stages_unknown_warmup_and_post_tail():
    history = {}
    ledger, summary = FullCalls(history), StageRecovery(history)
    snap = cold_return()
    for minute in range(0, 57):
        action = "heating" if 1 <= minute < 41 else "idle"
        stage = 1 if 4 <= minute < 21 else 2 if 21 <= minute < 41 else None
        quality = f"Ecobee stage {stage}" if stage else ECOBEE_STAGE_MISMATCH
        state = replace(
            snap,
            now=NOW + minute * MINUTE,
            outdoor=17,
            indoor=68 + minute * 0.03,
            quality={"indoor": "fresh", "Heating stage": quality},
            thermostat=Thermostat("heat", action, 70, heating_stage=stage),
        )
        ledger.observe(state, 67, SOURCE, SAMPLES)
        summary.observe(state)
    (call,) = history["stage_calls"]
    assert (
        call["complete"]
        and not call["short"]
        and call["start"] == (NOW + MINUTE).timestamp()
    )
    assert call["end"] == (NOW + 41 * MINUTE).timestamp()
    assert call["points"][-1]["at"] == (NOW + 56 * MINUTE).timestamp()
    assert call["points"][0]["stage"] is None and call["points"][0]["slow"] == 67
    assert call["transitions"] == [
        [(NOW + 4 * MINUTE).timestamp(), None, 1],
        [(NOW + 21 * MINUTE).timestamp(), 1, 2],
    ]
    assert sum(call["verified_fractions"].values()) < 1.0
    assert set(summary.summary(NOW + HOUR)) == {"2"}


def test_call_storage_retention_cap_and_gap_is_not_a_second_call(monkeypatch):
    history = {
        "stage_calls": [{"start": (NOW - timedelta(days=91)).timestamp()}]
        + [
            {"start": (NOW - timedelta(seconds=i)).timestamp()}
            for i in range(CALL_LIMIT + 9, 0, -1)
        ]
    }
    ledger = FullCalls(history)
    ledger.prune(NOW)
    assert len(history["stage_calls"]) == CALL_LIMIT
    snap = replace(cold_return(), outdoor=17)
    for minute, action in (
        (0, "idle"),
        (1, "heating"),
        (2, "heating"),
        (10, "heating"),
        (11, "idle"),
        (27, "idle"),
    ):
        ledger.observe(
            replace(
                snap,
                now=NOW + minute * MINUTE,
                thermostat=Thermostat("heat", action, 70),
            ),
            67,
            SOURCE,
            SAMPLES,
        )
    assert len(history["stage_calls"]) == CALL_LIMIT
    call = history["stage_calls"][-1]
    assert call["gap"] and not call["complete"]
    assert (
        call["start"] == (NOW + MINUTE).timestamp()
        and call["end"] == (NOW + 11 * MINUTE).timestamp()
    )


def test_verified_stage_threshold_replays_temperature_timer_reverse_and_delayed():
    native = {
        "staging_rule": "temperature",
        "heat_stage_2_temp_delta": 4,
        "reverse_staging": "off",
    }
    settings = {"ecobee_thresholds": native}
    assert [stage_label(delta, 0, settings)[1] for delta in (3.99, 4.00)] == [1, 2]
    timer = {
        "staging_rule": "runtime",
        "heat_stage_1_max_runtime": 120,
        "reverse_staging": "off",
    }
    assert [
        stage_label(1, elapsed, {"ecobee_thresholds": timer})[1]
        for elapsed in (119 + 59 / 60, 120)
    ] == [1, 2]
    assert opening_stage_transition(timer, 1, (1, 119 + 59 / 60), 1, 120) == 2
    assert opening_stage_transition(native, 2, (5, 14), 0.9, 14.2) == 2
    assert (
        opening_stage_transition(
            {**native, "reverse_staging": "on", "heat_differential": 1},
            2,
            (5, 14),
            1,
            14.2,
        )
        == 1
    )
    assert opening_stage_transition(native, None, (None, 0), 3.99, 1) is None
    assert opening_stage_transition(native, None, (3.99, 1), 4.0, 2) == 2
    assert (
        stage_label(
            3.99,
            120,
            {"ecobee_thresholds": {**native, "heat_stage_1_max_runtime": 120}},
        )[1]
        == 1
    )


def test_verified_timer_changes_stage_after_one_second_in_shadow():
    snap = replace(
        cold_return(),
        indoor=68,
        thermostat=Thermostat("heat", "heating", 72, heating_stage=1),
    )
    settings = {
        **SETTINGS,
        "action_minutes": 119 + 59 / 60,
        "ecobee_thresholds": {
            "staging_rule": "runtime",
            "heat_stage_1_max_runtime": 120,
            "reverse_staging": "off",
        },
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
    assert len(result.steps) == 2
    first, after = result.steps
    assert (
        first.stage == "small call · observed stage 1"
        and first.runtime == pytest.approx(1 / 60)
    )
    assert (
        after.stage == "large call · inferred stage 2"
        and after.runtime == pytest.approx(299 / 60)
    )


def test_legacy_plan_does_not_consume_shadow_calibration_or_thermal_residuals():
    snap = cold_return(1)

    class ShadowOnly:
        def heat(self, *_):
            raise AssertionError("The ordinary planner entered Shadow calibration")

    changed = {
        **SETTINGS,
        "_shadow_calibration": ShadowOnly(),
        "_shadow_thermal_residuals": {NOW: 80},
    }
    assert plan(snap, MODEL, changed, GAS, BOUNDS, deadline=0) == plan(
        snap, MODEL, SETTINGS, GAS, BOUNDS, deadline=0
    )


def test_shadow_simulator_splits_exactly_at_verified_warmup_boundary():
    calls, observations = training_fixture()
    profile, _ = calibrate(
        calls, observations, gap=34, as_of=NOW.timestamp(), source=SOURCE
    )
    assert profile is not None
    snap = cold_return()
    slots = tuple(replace(slot, temperature=34) for slot in snap.forecasts)
    snap = replace(
        snap,
        indoor=68,
        forecasts=slots,
        thermostat=Thermostat("heat", "heating", 71, heating_stage=1),
    )
    demand = replace(OCCUPIED, target=71)
    settings = {**SETTINGS, "action_minutes": 0, "slow_temperature": 68}
    original = simulate(
        snap,
        [NOW, NOW + 5 * MINUTE, NOW + 7 * MINUTE, NOW + 10 * MINUTE],
        [demand] * 3,
        MODEL,
        settings,
        GAS,
        BOUNDS,
        opening_stage_evidence=True,
        exact_timers=True,
    )
    calibrated = simulate(
        snap,
        [NOW, NOW + 10 * MINUTE],
        [demand],
        MODEL,
        {**settings, "_shadow_calibration": profile},
        GAS,
        BOUNDS,
        opening_stage_evidence=True,
        exact_timers=True,
    )
    assert [step.runtime for step in calibrated.steps] == [5, 2, 3]
    assert calibrated.steps[:2] == original.steps[:2]
    assert calibrated.steps[-1].temperature != original.steps[-1].temperature


def test_calibration_budget_returns_no_profile():
    calls, observations = training_fixture()
    profile, detail = calibrate(
        calls,
        observations,
        gap=34,
        as_of=NOW.timestamp(),
        source=SOURCE,
        expired=lambda: True,
    )
    assert profile is None and detail["reason"] == "calibration_budget"
