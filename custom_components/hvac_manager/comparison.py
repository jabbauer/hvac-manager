"""Shadow-only economic comparisons over one physical forecast and tariff horizon."""

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from math import isclose
from time import monotonic

from .inputs import HOUR, hour, weather_slot_usable
from .model import relative_humidity
from .planner import (
    QUARTER,
    baseline_schedule,
    readiness_deviation,
    schedule_grid,
    simulate,
)
from .supervisor import baseline


@dataclass(frozen=True)
class Candidate:
    name: str
    reasons: tuple
    feasibility: bool
    nominal_ready: bool
    conservative_ready: bool
    coverage: dict
    terminal_air: float | None
    terminal_slow: float | None
    conservative_terminal_air: float | None
    conservative_terminal_slow: float | None
    violations: tuple | None
    cost: float | None
    savings: float | None
    comfort_deviation: float | None
    transitions: int
    energy: dict | None = None
    stage_minutes: dict | None = None
    arrival_temperatures: tuple | None = None
    eta: tuple | None = None
    stage_cost_range: tuple | None = None


@dataclass(frozen=True)
class Comparison:
    horizon: datetime
    disposition: str
    chosen: str
    candidates: tuple[Candidate, ...]
    evaluated: int = 0
    eligible: int = 0
    partial: bool = False


def readiness(result, snap):
    if not snap.ready:
        return True
    deadline = snap.ready.time
    end = deadline + QUARTER
    if deadline < snap.now or not result.steps or result.steps[-1].end < end:
        return False
    samples = {step.end: step.temperature for step in result.steps}
    samples[snap.now] = snap.indoor
    return (
        deadline in samples
        and end in samples
        and all(
            readiness_deviation(snap.ready.target, air) == 0
            for stamp, air in samples.items()
            if deadline <= stamp <= end
        )
    )


def moisture_equivalent(candidate, reference):
    return (
        candidate.water is None
        or reference.water is None
        or (
            relative_humidity(reference.air, candidate.water)
            <= relative_humidity(reference.air, reference.water) + 2
        )
    )


def schedule_reasons(candidate, reference, grid, snap, occupied, bounds, cap):
    reasons = set()
    slots = dict(zip(grid[:-1], reference))
    for stamp, demand in candidate.items():
        if stamp not in slots:
            reasons.add("unaligned_schedule")
            continue
        old = slots[stamp]
        if demand == old:
            continue
        if (
            old.reason != "baseline"
            or stamp >= cap
            or (snap.ready and stamp >= snap.ready.time)
        ):
            reasons.add("immutable_schedule")
        if demand.mode != occupied.mode or demand.mode not in ("heat", "cool"):
            reasons.add("mode_dwell")
        if demand.target is None or not max(
            bounds[0], snap.thermostat.minimum
        ) <= demand.target <= min(bounds[1], snap.thermostat.maximum):
            reasons.add("target_bounds")
        if any(door is not False for door in snap.doors):
            reasons.add("door_constraint")
        if (
            snap.humid
            and demand.mode == "cool"
            and occupied.target is not None
            and demand.target is not None
            and demand.target > occupied.target
        ):
            reasons.add("humidity_constraint")
    return sorted(reasons)


def result_at(name, runs, reference, snap, horizon, tolerance, reasons=()):
    if runs is None:
        return Candidate(
            name,
            tuple(reasons),
            False,
            False,
            False,
            {},
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            0,
        )
    nominal, conservative = runs
    base, base_conservative = reference
    coverage = {
        "nominal_complete": bool(nominal.steps and nominal.steps[-1].end == horizon),
        "conservative_complete": bool(
            conservative.steps and conservative.steps[-1].end == horizon
        ),
        "missing_electric_intervals": sum(
            s.electric_cost is None for s in nominal.steps
        ),
        "missing_gas_intervals": sum(s.gas_cost is None for s in nominal.steps),
        "unknown_electric_usage_intervals": sum(s.kwh is None for s in nominal.steps),
        "unknown_gas_usage_intervals": sum(s.therms is None for s in nominal.steps),
        "conservative_missing_cost_intervals": sum(
            s.cost is None for s in conservative.steps
        ),
    }
    notes = list(reasons)
    complete = coverage["nominal_complete"] and coverage["conservative_complete"]
    reference_complete = all(
        run.steps and run.steps[-1].end == horizon for run in reference
    )
    if not complete:
        notes.append("truncated_horizon")
    if not reference_complete:
        notes.append("reference_truncated_horizon")
    if not nominal.equipment_ok or not conservative.equipment_ok:
        notes.append("equipment_constraint")
    nominal_ready, conservative_ready = (
        readiness(nominal, snap),
        readiness(conservative, snap),
    )
    if not nominal_ready:
        notes.append("nominal_readiness")
    if not conservative_ready:
        notes.append("conservative_readiness")
    feasible = not notes and all(
        isclose(score, 0, abs_tol=1e-9)
        for run in runs
        for score in (run.violations[0], run.violations[2])
    )
    if not feasible and not notes:
        notes.append("comfort_bounds")
    cost = nominal.cost if complete else None
    if (
        cost is None
        or conservative.cost is None
        or base.cost is None
        or base_conservative.cost is None
    ):
        notes.append("incomplete_cost_inputs")
    deltas = ((None, None), (None, None))
    if complete and reference_complete:
        deltas = tuple(
            (run.end.air - ref.end.air, run.end.slow - ref.end.slow)
            for run, ref in zip(runs, reference, strict=True)
        )
        if any(abs(air) > tolerance for air, _ in deltas):
            notes.append("terminal_air")
        if any(abs(slow) > tolerance for _, slow in deltas):
            notes.append("terminal_mass")
        if not all(
            moisture_equivalent(run.end, ref.end)
            for run, ref in zip(runs, reference, strict=True)
        ):
            notes.append("terminal_moisture")
        if not all(
            isclose(a, b, abs_tol=1e-9)
            for run, ref in zip(runs, reference, strict=True)
            for a, b in zip(run.violations, ref.violations, strict=True)
        ):
            notes.append("incomparable_comfort")
    if not all(readiness(ref, snap) and ref.equipment_ok for ref in reference):
        notes.append("reference_readiness")
    worst = tuple(
        max(a, b)
        for a, b in zip(nominal.violations, conservative.violations, strict=True)
    )
    stages = {}
    uncertainty = []
    for step in nominal.steps:
        if step.stage is not None:
            stages[step.stage] = stages.get(step.stage, 0.0) + step.runtime
            if "unverified" in step.stage:
                uncertainty.append(step.stage_range)
    amounts = {}
    for key in ("kwh", "therms", "electric_cost", "gas_cost"):
        values = [getattr(step, key) for step in nominal.steps]
        amounts[key] = sum(values) if complete and None not in values else None
    return Candidate(
        name,
        tuple(notes),
        feasible,
        nominal_ready,
        conservative_ready,
        coverage,
        *deltas[0],
        *deltas[1],
        worst,
        cost,
        base.cost - cost if not notes else None,
        nominal.coast,
        nominal.changes,
        amounts,
        stages,
        tuple(
            snap.indoor
            if snap.ready.time == snap.now
            else next(
                (step.temperature for step in run.steps if step.end == snap.ready.time),
                None,
            )
            for run in runs
        )
        if snap.ready
        else None,
        tuple(run.ready for run in runs),
        tuple(map(sum, zip(*uncertainty, strict=True)))
        if uncertainty and None not in uncertainty
        else None,
    )


def compare_schedules(
    snapshot,
    model,
    settings,
    gas,
    bounds,
    alternatives,
    *,
    occupied=None,
    terminal_tolerance=0.25,
    deadline=None,
    cancelled=None,
    reuse_prefixes=True,
    fixed_horizon=None,
    capture_profiles=None,
    capture_paths=None,
):
    """Evaluate per-grid Demand overrides. This function has no control side effects."""
    snap, model, settings, gas, bounds, alternatives = deepcopy(
        (snapshot, model, settings, gas, tuple(bounds), alternatives)
    )
    now = snap.now

    def expired():
        return (
            cancelled is not None
            and cancelled.is_set()
            or deadline is not None
            and monotonic() >= deadline
        )

    cap = now + 36 * HOUR
    required = required_horizon(snap)
    end = fixed_horizon if fixed_horizon is not None else min(cap, required)
    default = baseline(
        snap,
        settings,
        bounds,
        1 + model.errors.get(snap.intended_mode, 0),
        mode_since=settings.get("mode_since"),
    )
    occupied = replace(occupied or default, reason="baseline")
    if "reference" in alternatives:
        raise ValueError("candidate name reserved for occupied reference")
    candidates = {"reference": {}, **alternatives}
    weather = {slot.start: slot for slot in snap.forecasts}

    def weather_complete(grid):
        return snap.quality.get("weather", "available").startswith("available") and all(
            weather_slot_usable(weather.get(hour(stamp)), now) for stamp in grid[:-1]
        )

    grid = schedule_grid(snap, end)
    unavailable = (
        "horizon_cap"
        if not required <= end <= cap
        else "mode_dwell"
        if occupied.mode != default.mode
        else "unsupported_model"
        if snap.indoor is None or not model.supports(occupied.mode)
        else "incomplete_weather"
        if not weather_complete(grid)
        else None
    )
    if unavailable:
        return Comparison(
            end,
            "unverified",
            "reference",
            tuple(
                result_at(
                    name, None, None, snap, end, terminal_tolerance, (unavailable,)
                )
                for name in candidates
            ),
        )

    def evaluate(grid, horizon):
        standard = baseline_schedule(snap, grid, settings, occupied)
        runs, rejected = {}, {}
        prefixes = {}
        for name, overrides in candidates.items():
            if expired():
                break
            dynamic = hasattr(overrides, "policy")
            if dynamic:
                if any(door is not False for door in snap.doors):
                    rejected[name] = ("door_constraint",)
                    continue
                if (
                    snap.humid
                    and occupied.mode == "cool"
                    and overrides.setback > occupied.target
                ):
                    rejected[name] = ("humidity_constraint",)
                    continue
                schedule = {}
            else:
                schedule = overrides
            reasons = schedule_reasons(
                schedule, standard, grid, snap, occupied, bounds, end
            )
            if reasons:
                rejected[name] = reasons
                continue
            demands = [
                schedule.get(stamp, demand)
                for stamp, demand in zip(grid[:-1], standard, strict=True)
            ]
            result = []
            for conservative in (False, True):
                if expired():
                    break
                result.append(
                    simulate(
                        snap,
                        grid,
                        demands,
                        model,
                        settings,
                        gas,
                        bounds,
                        conservative=conservative,
                        exact_timers=True,
                        opening_stage_evidence=True,
                        recovery_policy=overrides.policy() if dynamic else None,
                        prefix_cache=prefixes.setdefault(
                            (overrides.setback, conservative), {}
                        )
                        if dynamic and reuse_prefixes
                        else None,
                        prefix_end=overrides.start if dynamic else None,
                    )
                )
            if len(result) != 2 or expired():
                break
            runs[name] = tuple(result)
        if "reference" not in runs:
            return (), runs, len(rejected)
        results = tuple(
            result_at(
                name,
                runs.get(name),
                runs["reference"],
                snap,
                horizon,
                terminal_tolerance,
                rejected.get(name, ()),
            )
            for name in candidates
            if name in runs or name in rejected
        )
        return results, runs, len(rejected)

    horizon = end
    results, initial_runs, rejected = evaluate(grid, end)
    final_runs = initial_runs
    evaluated = len(initial_runs)
    eligible = len(candidates) - rejected
    partial = len(results) != len(candidates)
    if not results:
        return Comparison(end, "unverified", "reference", (), 0, eligible, True)
    terminal_only = {
        row.name
        for row in results[1:]
        if (
            row.reasons
            and set(row.reasons)
            <= {"terminal_air", "terminal_mass", "terminal_moisture"}
        )
    }
    if terminal_only and not partial and fixed_horizon is None:
        # Consider the entire original economic field, including contenders
        # whose only obstacle was terminal equivalence.
        contenders = terminal_only | {
            row.name for row in results if row.savings is not None
        }
        trial_horizon = min(cap, end + 6 * HOUR)
        while trial_horizon > end and not expired():
            extended = sorted(set(grid) | set(schedule_grid(snap, trial_horizon)))
            if not weather_complete(extended):
                trial_horizon -= QUARTER
                continue
            trial, trajectories, _ = evaluate(extended, trial_horizon)
            if len(trial) != len(candidates):
                partial = True
                break
            unpriced_at = min(
                (
                    step.start
                    for name in contenders
                    for run in trajectories[name]
                    for step in run.steps
                    if step.cost is None
                ),
                default=trial_horizon,
            )
            if unpriced_at < trial_horizon:
                trial_horizon = unpriced_at
                continue
            if any(
                row.name in terminal_only and row.savings is not None for row in trial
            ):
                horizon, results = trial_horizon, trial
                final_runs = trajectories
            break
        partial |= expired()

    reference = results[0]
    winner = reference
    if reference.savings is not None:
        winner = economic_winner(results)
        kind = "economic_comparison"
    else:
        usable = [
            row
            for row in results
            if row.violations is not None
            and not {"equipment_constraint", "truncated_horizon"}.intersection(
                row.reasons
            )
        ]
        if usable:
            winner = min(usable, key=lambda row: (not row.feasibility, row.violations))
        kind = (
            "comfort_recovery"
            if winner.feasibility and not reference.feasibility
            else "best_effort"
        )
    if partial and winner.savings is None:
        winner = reference
    if capture_paths is not None and not partial and snap.ready:
        names = {
            winner.name,
            "reference",
            *(row.name for row in economic_shortlist(results, winner.name)),
        }
        for name in names:
            if name in final_runs:
                capture_paths[name] = tuple(
                    step
                    for step in final_runs[name][0].steps
                    if step.end <= snap.ready.time + QUARTER
                )
    if capture_profiles is not None and not partial and reference.savings is not None:
        for row in economic_shortlist(results, winner.name):
            capture_profiles[row.name] = usage_profile(row, final_runs[row.name][0])
    return Comparison(horizon, kind, winner.name, results, evaluated, eligible, partial)


def economic_winner(candidates):
    comparable = [
        (Decimal(str(row.cost)), row) for row in candidates if row.savings is not None
    ]
    limit = min(cost for cost, _ in comparable) + Decimal("0.01")
    return min(
        (row for cost, row in comparable if cost < limit),
        key=lambda row: (row.comfort_deviation, row.transitions),
    )


def required_horizon(snap):
    return max(
        snap.now + 24 * HOUR,
        snap.ready.time + QUARTER if snap.ready else snap.now,
        *(peak.end + 6 * HOUR for peak in snap.peaks if peak.end > snap.now),
    )


def economic_shortlist(rows, chosen):
    eligible = {row.name: row for row in rows if row.savings is not None}
    if "reference" not in eligible or chosen not in eligible:
        return ()
    remaining = [row for row in eligible.values() if row.name != "reference"]
    cheapest = sorted(remaining, key=lambda row: row.cost)
    comfort = sorted(
        remaining, key=lambda row: (row.comfort_deviation, row.transitions)
    )
    priority = (
        "reference",
        chosen,
        *(row.name for row in cheapest[:2]),
        *(row.name for row in comfort[:2]),
    )
    return tuple(eligible[key] for key in tuple(dict.fromkeys(priority))[:4])


def usage_profile(row, simulation):
    usage = {}
    for step in simulation.steps:
        start = hour(step.start).timestamp()
        electric, gas = usage.get(start, (0.0, 0.0))
        usage[start] = electric + step.kwh, gas + step.gas_cost
    return {
        "name": row.name,
        "usage": [(stamp, *amounts) for stamp, amounts in usage.items()],
        "comfort": row.comfort_deviation,
        "transitions": row.transitions,
        "ready": row.nominal_ready and row.conservative_ready,
    }
