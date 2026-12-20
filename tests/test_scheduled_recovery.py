from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from itertools import count, permutations
from threading import Event
from types import SimpleNamespace

from custom_components.hvac_manager import comparison
from custom_components.hvac_manager.comparison import compare_schedules
from custom_components.hvac_manager.const import CHICAGO, POLICY
from custom_components.hvac_manager.inputs import HOUR, MINUTE
from custom_components.hvac_manager.model import Model
from custom_components.hvac_manager.recovery import (
    RecoverySchedule,
    recovery_candidates,
    search_recovery,
    thermostat_target,
)
from custom_components.hvac_manager.types import (
    Demand,
    ForecastSlot,
    Hold,
    Peak,
    Ready,
    Snapshot,
    Thermostat,
)

NOW = datetime(2032, 1, 6, 16, tzinfo=UTC)
OCCUPIED = Demand("heat", 72)
BOUNDS = (65, 80)
SETTINGS = {
    **POLICY,
    "slow_temperature": 72.0,
    "action_minutes": 0,
    "run_on_minutes": 1,
    "stage_source": "climate.synthetic",
    "heat1_kw": 0.36,
    "heat2_kw": 0.65,
    "heat1_btuh": 45000,
    "heat2_btuh": 60000,
    "ac_kw": 2,
    "ecobee_thresholds": {
        "staging_rule": "temperature",
        "heat_stage_2_temp_delta": 4,
        "heat_differential": 1,
        "cool_differential": 1,
        "reverse_staging": "off",
        "heat_min_on_time": 5,
        "compressor_min_on_time": 5,
        "compressor_min_cycle_off_time": 180,
    },
}
MODEL = Model(
    thermal={"outdoor": 0.03, "slow": 0.15, "small": 4, "large": 6},
    errors={"heat": 0.1},
)
GAS = {(NOW + i * HOUR).astimezone(CHICAGO).date(): 0.65 for i in range(36)}


def cold_return(hours=4):
    forecasts = tuple(
        ForecastSlot(
            NOW + i * HOUR,
            NOW + (i + 1) * HOUR,
            15,
            65,
            price=(0.16, 0.34, -0.05, 0.08)[i % 4],
            weather_issue=NOW,
        )
        for i in range(36)
    )
    return Snapshot(
        NOW,
        1,
        Thermostat("heat", "idle", 72, step=0.5),
        72,
        45,
        15,
        65,
        (False, False),
        forecasts,
        ready=Ready(72, NOW + hours * HOUR, "heat"),
        intended_mode="heat",
        quality={"weather": "available · synthetic"},
    )


def test_complete_search_agrees_with_independent_exhaustive_small_grid():
    snap = cold_return(3.5)
    away = 71
    result = search_recovery(snap, MODEL, SETTINGS, GAS, BOUNDS, OCCUPIED, away)
    # Enumerate quarter-hour positions and the arrival endpoint
    # independently. Extra identical candidates are allowed in the oracle.
    alternatives = {}
    for minute in range(0, 211, 15):
        for mode in ("direct", "gentle"):
            alternatives[f"{minute}/{mode}"] = RecoverySchedule(
                away,
                NOW + minute * MINUTE,
                mode,
                OCCUPIED,
                snap.ready.time,
                snap.thermostat,
                BOUNDS,
            )
    oracle = compare_schedules(
        snap,
        MODEL,
        SETTINGS,
        GAS,
        BOUNDS,
        alternatives,
        occupied=OCCUPIED,
        reuse_prefixes=False,
    )
    assert not result.comparison.partial
    assert result.comparison.evaluated == result.comparison.eligible == 29
    assert oracle.evaluated == 31 and oracle.horizon == result.comparison.horizon
    actual = next(
        row
        for row in result.comparison.candidates
        if row.name == result.comparison.chosen
    )
    comparable = [row for row in oracle.candidates if row.savings is not None]
    lowest = min(row.cost for row in comparable)
    expected = min(
        (row for row in comparable if row.cost - lowest < 0.01),
        key=lambda row: (row.comfort_deviation, row.transitions),
    )
    assert (actual.cost, actual.violations, actual.savings) == (
        expected.cost,
        expected.violations,
        expected.savings,
    )
    assert actual.savings > 0
    tied = [
        row.name
        for row in comparable
        if (row.cost, row.comfort_deviation, row.transitions)
        == (expected.cost, expected.comfort_deviation, expected.transitions)
    ]
    selected = f"{(result.selected.start - NOW) // MINUTE}/{result.selected.strategy}"
    assert selected in tied
    print(
        f"Exhaustive oracle: 29 deduplicated / 31 exhaustive; selected {selected}, tied optima {tied}, "
        f"cost ${actual.cost:.6f}, savings ${actual.savings:.6f}, "
        f"common horizon {oracle.horizon.isoformat()}"
    )


def test_five_hour_search_matches_global_one_cent_exhaustive_oracle():
    snap = cold_return(5)
    snap = replace(
        snap,
        forecasts=tuple(
            replace(slot, price=slot.price * 0.61) for slot in snap.forecasts
        ),
    )
    gas = {day: price * 0.61 for day, price in GAS.items()}
    result = search_recovery(snap, MODEL, SETTINGS, gas, BOUNDS, OCCUPIED, 67)
    alternatives = {
        (f"{target}/{minute}/{strategy}"): RecoverySchedule(
            target,
            NOW + minute * MINUTE,
            strategy,
            OCCUPIED,
            snap.ready.time,
            snap.thermostat,
            BOUNDS,
        )
        for target in range(67, 72)
        for minute in range(0, 301, 15)
        for strategy in ("direct", "gentle")
    }
    oracle = compare_schedules(
        snap,
        MODEL,
        SETTINGS,
        gas,
        BOUNDS,
        alternatives,
        occupied=OCCUPIED,
        reuse_prefixes=False,
    )
    assert not result.comparison.partial and not oracle.partial
    assert oracle.horizon == result.comparison.horizon
    assert result.comparison.evaluated == result.comparison.eligible == 197
    assert oracle.evaluated == oracle.eligible == 211
    comparable = [row for row in oracle.candidates if row.savings is not None]
    minimum = min(Decimal(str(row.cost)) for row in comparable)
    expected = min(
        (
            row
            for row in comparable
            if Decimal(str(row.cost)) - minimum < Decimal("0.01")
        ),
        key=lambda row: (row.comfort_deviation, row.transitions),
    )
    actual = next(
        row
        for row in result.comparison.candidates
        if row.name == result.comparison.chosen
    )
    selected = result.selected
    print(
        f"Five-hour oracle: selected {selected.setback:g}/{(selected.start - NOW) // MINUTE}/{selected.strategy}, "
        f"cost {actual.cost:.8f}, deviation {actual.comfort_deviation:.3f}, transitions {actual.transitions}; "
        f"oracle {expected.name}, cost {expected.cost:.8f}, deviation {expected.comfort_deviation:.3f}, "
        f"transitions {expected.transitions}, cheapest {minimum:.8f}, horizon {oracle.horizon.isoformat()}"
    )
    assert expected.name == "67/90/direct"
    assert replace(actual, name=expected.name) == expected


def test_global_band_is_strict_order_independent_and_accepts_negative_costs():
    def row(name, cost, comfort, transitions, *, comparable=True):
        return SimpleNamespace(
            name=name,
            cost=cost,
            comfort_deviation=comfort,
            transitions=transitions,
            savings=0 if comparable else None,
        )

    for minimum in (Decimal("-4.00"), Decimal("1.00")):
        contenders = (
            row("reference", float(minimum), 30, 4),
            row("exactly_one_cent_above", float(minimum + Decimal("0.01")), 1, 1),
            row(
                "best_comfort_fewer_transitions",
                float(minimum + Decimal("0.009999")),
                5,
                3,
            ),
            row(
                "same_comfort_more_transitions", float(minimum + Decimal("0.005")), 5, 4
            ),
            row("outside_global_band", float(minimum + Decimal("0.016")), 0, 1),
            row("unpriced", None, 0, 0, comparable=False),
        )
        for order in permutations(contenders):
            assert comparison.economic_winner(order) is contenders[2]
        identical = row("stable_tie", contenders[2].cost, 5, 3)
        assert comparison.economic_winner((*contenders, identical)) is contenders[2]
        assert comparison.economic_winner((identical, *contenders)) is identical


def test_partial_economic_search_ranks_only_its_completed_common_horizon(monkeypatch):
    snap = cold_return(5)
    snap = replace(
        snap,
        forecasts=tuple(
            replace(slot, price=slot.price * 0.61) for slot in snap.forecasts
        ),
    )
    gas = {day: rate * 0.61 for day, rate in GAS.items()}
    tick = count()
    monkeypatch.setattr(comparison, "monotonic", lambda: next(tick))
    result = compare_schedules(
        snap,
        MODEL,
        SETTINGS,
        gas,
        BOUNDS,
        recovery_candidates(snap, OCCUPIED, 67, BOUNDS),
        occupied=OCCUPIED,
        deadline=170,
    )
    assert result.partial and 1 < result.evaluated < result.eligible
    eligible = [row for row in result.candidates if row.savings is not None]
    assert len(eligible) > 1
    limit = min(Decimal(str(row.cost)) for row in eligible) + Decimal("0.01")
    best = min(
        (row for row in eligible if Decimal(str(row.cost)) < limit),
        key=lambda row: (row.comfort_deviation, row.transitions),
    )
    assert result.chosen == best.name
    assert all(
        row.coverage["nominal_complete"] and row.coverage["conservative_complete"]
        for row in result.candidates
    )


def test_pinned_cold_return_is_nonmonotonic_and_cached_prefixes_match_uncached():
    snap = cold_return()
    result = search_recovery(snap, MODEL, SETTINGS, GAS, BOUNDS, OCCUPIED, 67)
    options = recovery_candidates(snap, OCCUPIED, 67, BOUNDS)
    starts = {
        (options[row.name].start - NOW) / MINUTE: row
        for row in result.comparison.candidates
        if row.name in options
        and options[row.name].setback == 67
        and options[row.name].strategy == "direct"
    }
    assert not starts[75].conservative_ready
    assert starts[90].nominal_ready and starts[90].conservative_ready
    # Two identical setback prefixes with different end times exercise the
    # checkpoint's equipment state, weather, forecast and pricing continuity.
    sampled = {
        starts[75].name: options[starts[75].name],
        starts[90].name: options[starts[90].name],
    }
    cached = compare_schedules(
        snap, MODEL, SETTINGS, GAS, BOUNDS, sampled, occupied=OCCUPIED
    )
    direct = compare_schedules(
        snap,
        MODEL,
        SETTINGS,
        GAS,
        BOUNDS,
        sampled,
        occupied=OCCUPIED,
        reuse_prefixes=False,
    )
    assert cached == direct


def test_search_immutable_windows_and_cooling_quantization():
    snap = replace(
        cold_return(),
        hold=Hold(69, NOW + HOUR, "heat"),
        peaks=(
            Peak(
                "synthetic",
                NOW + 2 * HOUR,
                NOW + 3 * HOUR,
                NOW + 2 * HOUR,
                ("synthetic",),
                NOW,
            ),
        ),
    )
    found = recovery_candidates(snap, OCCUPIED, 67.5, BOUNDS)
    assert {p.setback for p in found.values()} == {67.5, 68.5, 69.5, 70.5, 71.5}
    for candidate in found.values():
        policy = candidate.policy()
        for stamp, locked in (
            (NOW, Demand("heat", 69, reason="hold")),
            (NOW + 2 * HOUR, Demand("off", reason="peak")),
        ):
            assert policy(stamp, 68, locked) == locked
        assert policy(snap.ready.time, 68, OCCUPIED) == OCCUPIED
    cool = Demand("cool", 75, reason="baseline")
    candidate = RecoverySchedule(
        79, NOW, "gentle", cool, snap.ready.time, snap.thermostat, BOUNDS
    )
    policy = candidate.policy()
    assert policy(NOW, 78.1, cool).target == 77.5
    assert policy(NOW + MINUTE, 77.5, cool).target == 77.5
    assert policy(NOW + 15 * MINUTE, 77.5, cool).target == 76.5
    assert thermostat_target(64, snap.thermostat, BOUNDS) == 65


def test_blocked_provider_missing_tariffs_cancellation_and_timeout():
    snap = cold_return()
    unavailable = replace(snap, quality={"weather": "stale"})
    checked = search_recovery(unavailable, MODEL, SETTINGS, GAS, BOUNDS, OCCUPIED, 67)
    assert checked.comparison.candidates[0].reasons == ("incomplete_weather",)
    no_tariffs = replace(
        snap, forecasts=tuple(replace(slot, price=None) for slot in snap.forecasts)
    )
    unpriced = search_recovery(no_tariffs, MODEL, SETTINGS, {}, BOUNDS, OCCUPIED, 67)
    assert all(row.savings is None for row in unpriced.comparison.candidates)
    cancelled = Event()
    cancelled.set()
    skipped = search_recovery(
        snap, MODEL, SETTINGS, GAS, BOUNDS, OCCUPIED, 67, cancelled
    )
    assert skipped.comparison.partial and skipped.comparison.evaluated == 0
    timeout = search_recovery(
        snap, MODEL, SETTINGS, GAS, BOUNDS, OCCUPIED, 67, budget=0
    )
    assert (
        timeout.comparison.partial
        and timeout.comparison.evaluated < timeout.comparison.eligible
    )
    assert timeout.selected is None


def test_signed_negative_hourly_prices_change_cost_without_changing_energy():
    snap = cold_return(1)
    zero_floor = replace(
        snap,
        forecasts=tuple(
            replace(slot, price=max(0, slot.price)) for slot in snap.forecasts
        ),
    )
    original = search_recovery(snap, MODEL, SETTINGS, GAS, BOUNDS, OCCUPIED, 71)
    floored = search_recovery(zero_floor, MODEL, SETTINGS, GAS, BOUNDS, OCCUPIED, 71)
    signed, zeroed = (result.comparison.candidates[0] for result in (original, floored))
    assert signed.energy["kwh"] == zeroed.energy["kwh"]
    assert signed.energy["therms"] == zeroed.energy["therms"]
    assert signed.energy["electric_cost"] < zeroed.energy["electric_cost"]
    assert signed.arrival_temperatures == zeroed.arrival_temperatures


def test_cooling_runs_occupied_direct_and_gentle_schedules():
    heat = cold_return(1)
    occupied = Demand("cool", 75)
    snap = replace(
        heat,
        indoor=75,
        outdoor=94,
        intended_mode="cool",
        thermostat=Thermostat("cool", "idle", 75, step=0.5),
        ready=Ready(75, heat.ready.time, "cool"),
        forecasts=tuple(replace(slot, temperature=94) for slot in heat.forecasts),
    )
    model = Model(
        thermal={"outdoor": 0.03, "slow": 0.15, "cool": -7}, errors={"cool": 0.1}
    )
    result = search_recovery(
        snap, model, {**SETTINGS, "slow_temperature": 75}, {}, BOUNDS, occupied, 77
    )
    options = recovery_candidates(snap, occupied, 77, BOUNDS)
    assert result.comparison.evaluated == result.comparison.eligible == len(options) + 1
    rows = {row.name: row for row in result.comparison.candidates}
    assert rows["reference"].nominal_ready
    for method in ("direct", "gentle"):
        assert any(
            rows[name].nominal_ready and rows[name].energy["kwh"] > 0
            for name, schedule in options.items()
            if schedule.strategy == method
        )


def test_timeout_keeps_only_finished_nominal_and_conservative_comparisons(monkeypatch):
    snap = cold_return(1)
    timer = count()
    monkeypatch.setattr(comparison, "monotonic", lambda: next(timer))
    alternatives = recovery_candidates(snap, OCCUPIED, 67, BOUNDS)
    result = compare_schedules(
        snap, MODEL, SETTINGS, GAS, BOUNDS, alternatives, occupied=OCCUPIED, deadline=10
    )
    assert result.partial and 1 < result.evaluated < result.eligible
    assert len(result.candidates) == result.evaluated
    assert all(
        row.coverage["nominal_complete"] and row.coverage["conservative_complete"]
        for row in result.candidates
    )
    if result.candidates[0].savings is None:
        assert result.chosen == "reference"


def test_immediate_scheduled_reference_applies_verified_opening_stage_crossing():
    snap = replace(
        cold_return(0.5),
        indoor=68,
        thermostat=Thermostat(
            "heat",
            "heating",
            69,
            heating_stage=1,
            step=0.5,
        ),
    )
    immediate = search_recovery(
        snap, MODEL, {**SETTINGS, "action_minutes": 10}, GAS, BOUNDS, OCCUPIED, 71
    )
    reference = immediate.comparison.candidates[0]
    assert reference.stage_minutes["large call · inferred stage 2"] > 0
    assert "small call · observed stage 1" not in reference.stage_minutes
    no_target = replace(
        snap, thermostat=replace(snap.thermostat, target=None, heating_stage=None)
    )
    uncertain = search_recovery(no_target, MODEL, SETTINGS, GAS, BOUNDS, OCCUPIED, 71)
    reference = uncertain.comparison.candidates[0]
    assert any("opening stage unverified" in label for label in reference.stage_minutes)
    assert reference.stage_cost_range[0] < reference.stage_cost_range[1]
    assert reference.savings is None and "incomplete_cost_inputs" in reference.reasons


def test_capture_actual_selected_recovery_without_changing_search():
    snap = cold_return()
    paths = {}
    result = search_recovery(
        snap, MODEL, dict(SETTINGS, _score_paths=paths), GAS, BOUNDS, OCCUPIED, 67
    )
    ordinary = search_recovery(snap, MODEL, SETTINGS, GAS, BOUNDS, OCCUPIED, 67)
    assert result.comparison == ordinary.comparison
    path = paths[result.comparison.chosen]
    assert path[0].start == snap.now
    assert path[-1].end == snap.ready.time + 15 * MINUTE
    assert any(s.end == snap.ready.time for s in path)
