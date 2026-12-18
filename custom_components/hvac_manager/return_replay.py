"""Offline paired replay. Never put realized prices into a planning snapshot."""

from dataclasses import dataclass, replace
from datetime import datetime
from math import isfinite
from time import monotonic

from .comparison import required_horizon, result_at
from .inputs import HOUR, MINUTE, hour, weather_slot_usable
from .planner import (
    QUARTER,
    baseline_schedule,
    readiness_deviation,
    schedule_grid,
    simulate,
)
from .recovery import search_recovery
from .shadow_experiments import prepare
from .types import Ready


@dataclass(frozen=True)
class Trial:
    snapshot: object
    model: object
    settings: dict
    gas: dict
    bounds: tuple
    occupied: object
    away: float
    captured: datetime


def paired_thermal(
    trial, scheduled, learned, arrival, settled, cancelled=None, *, budget=10
):
    """Re-optimize from one captured vintage, then reprice fixed decisions.

    settled maps UTC billing hours to signed $/kWh. None means incomplete.
    An absent deadline simulates the occupied policy. No live control calls.
    """
    end = monotonic() + budget

    def expired():
        return (cancelled is not None and cancelled.is_set()) or monotonic() >= end

    if expired():
        return {"reason": "timeout"}
    snap = trial.snapshot
    settings = dict(trial.settings)
    occupied = replace(trial.occupied, reason="baseline")
    if (
        trial.captured > snap.now
        or arrival <= snap.now
        or any(
            stamp and stamp > snap.now
            for slot in snap.forecasts
            for stamp in (
                slot.weather_issue,
                slot.weather_retrieved,
                slot.weather_observed,
            )
        )
    ):
        return {"reason": "invalid_vintage"}
    if (
        snap.hold
        or settings.get("manual_off")
        or any(d is not False for d in snap.doors)
    ):
        return {"reason": "protected"}
    plans = {None: None}
    horizon = max(arrival + QUARTER, required_horizon(replace(snap, ready=None)))
    for due in (scheduled, learned):
        if due in plans:
            continue
        if not snap.now < due <= snap.now + 36 * HOUR or any(
            p.protect_from < due + QUARTER and due < p.end for p in snap.peaks
        ):
            return {"reason": "invalid_deadline"}
        decision = replace(snap, ready=Ready(occupied.target, due, occupied.mode))
        result = search_recovery(
            decision,
            trial.model,
            settings,
            trial.gas,
            trial.bounds,
            occupied,
            trial.away,
            cancelled=cancelled,
            budget=max(0, end - monotonic()),
        )
        comparison = result.comparison
        if comparison.partial or expired():
            return {"reason": "timeout"}
        if comparison.disposition != "economic_comparison" or not any(
            row.name == comparison.chosen and row.savings is not None
            for row in comparison.candidates
        ):
            return {"reason": "unsupported_comparison"}
        plans[due] = result.selected
        horizon = max(horizon, comparison.horizon)
    if horizon > snap.now + 36 * HOUR:
        return {"reason": "horizon"}
    evidence = settings.pop("_shadow_evidence", None)
    if evidence is not None:
        snap, settings, _ = prepare(snap, settings, evidence, expired)
    # Actual arrival ends any remaining setback. Both policies use identical
    # boundaries including the observed arrival and its comfort window.
    snap = replace(snap, ready=None)
    grid = sorted(
        set(schedule_grid(snap, horizon))
        | {arrival, arrival + QUARTER}
        | {d for d in plans if d}
    )
    slots = {s.start: s for s in snap.forecasts}
    if any(not weather_slot_usable(slots.get(hour(t)), snap.now) for t in grid[:-1]):
        return {"reason": "weather_gap"}
    standard = baseline_schedule(snap, grid, settings, occupied)
    trajectories = {}
    details = {}
    costs_supported = True
    for label, due in (("occupied", None), ("fixed", scheduled), ("policy", learned)):
        plan = plans[due]
        if plan:
            plan = replace(plan, arrival=min(arrival, plan.arrival))
        if due not in trajectories:
            trajectories[due] = tuple(
                simulate(
                    snap,
                    grid,
                    standard,
                    trial.model,
                    settings,
                    trial.gas,
                    trial.bounds,
                    conservative=stress,
                    exact_timers=True,
                    opening_stage_evidence=True,
                    recovery_policy=plan.policy() if plan else None,
                )
                for stress in (False, True)
            )
        if expired():
            return {"reason": "timeout"}
        runs = trajectories[due]
        check = result_at(label, runs, trajectories[None], snap, horizon, 0.25)
        if check.savings is None or check.stage_cost_range is not None:
            return {"reason": "incomparable_thermal", "details": list(check.reasons)}
        discomfort = []
        temperatures = []
        for run in runs:
            samples = {step.end: step.temperature for step in run.steps}
            temperatures.append([samples[arrival], samples[arrival + QUARTER]])
            discomfort.append(
                sum(
                    (step.end - step.start) / MINUTE
                    for step in run.steps
                    if arrival <= step.start < arrival + QUARTER
                    and max(
                        readiness_deviation(occupied.target, t)
                        for t in (samples[step.start], step.temperature)
                    )
                    > 0
                )
            )
        cost = 0.0
        for step in runs[0].steps:
            rate = settled.get(hour(step.start))
            if (
                rate is None
                or not isfinite(rate)
                or step.kwh is None
                or step.gas_cost is None
            ):
                costs_supported = False
                break
            cost += step.kwh * rate + step.gas_cost
        details[label] = {
            "cost": cost,
            "minutes": max(discomfort),
            "temperatures": temperatures,
            "stages": check.stage_minutes,
            "terminal": [
                check.terminal_air,
                check.terminal_slow,
                check.conservative_terminal_air,
                check.conservative_terminal_slow,
            ],
            "start": plan.start.isoformat() if plan else None,
        }
    if not costs_supported:
        for item in details.values():
            item["cost"] = None
    return {
        "reason": None if costs_supported else "missing_settlement",
        "horizon": horizon.isoformat(),
        **details,
    }


def timing(due, actual):
    if due is None:
        return None
    delta = (due - actual) / MINUTE
    return {
        "error": abs(delta),
        "late": max(0, delta),
        "loss": 3 * max(0, delta) + max(0, -delta),
    }


def outcome(departure, decision, actual, fixed, prior, predicted, **metadata):
    """Score the first forecast, including the fallback on abstention."""
    fallback = fixed or prior
    policy = min(predicted, fixed) if predicted and fixed else predicted or fallback
    return {
        "departure": departure.isoformat(),
        "decision": decision.isoformat(),
        "actual": actual.isoformat(),
        "scheduled": fixed is not None,
        "prior": timing(prior, actual),
        "forecast": timing(predicted, actual),
        "baseline": timing(fallback, actual),
        "policy": timing(policy, actual),
        "thermal": None,
        **metadata,
    }


def summarize(rows):
    """One vote per prospective local departure date, including abstentions."""
    from .const import CHICAGO

    days = {}
    for row in sorted(rows, key=lambda r: r["departure"]):
        day = datetime.fromisoformat(row["departure"]).astimezone(CHICAGO).date()
        days.setdefault(day, row)
    paired = list(days.values())
    count = len(paired)
    coverage = (
        sum(row["forecast"] is not None for row in paired) / count if count else 0
    )
    result = {
        "samples": count,
        "coverage": coverage,
        "eligible": False,
        "economic": False,
        "reason": None,
        "loss": None,
        "baseline_loss": None,
        "late": None,
        "baseline_late": None,
    }
    if not count or any(not row["baseline"] for row in paired):
        return {**result, "reason": "insufficient_baseline"}
    for label, prefix in (("policy", ""), ("baseline", "baseline_")):
        result[prefix + "loss"] = sum(r[label]["loss"] for r in paired) / count
        result[prefix + "late"] = sum(r[label]["late"] > 0 for r in paired)
        result[prefix + "late_minutes"] = sum(r[label]["late"] for r in paired)
        result[prefix + "mae"] = sum(r[label]["error"] for r in paired) / count
    result["abstentions"] = sum(r["forecast"] is None for r in paired)
    result["updated_loss"] = (
        sum((r.get("updated_policy") or r["policy"])["loss"] for r in paired) / count
    )
    household = [r["household"] for r in paired if r.get("household")]
    result["household_samples"] = len(household)
    result["household_coverage"] = (
        sum(r.get("forecast") is not None for r in household) / len(household)
        if household
        else None
    )
    # Someone already home does not provide a thermal experiment. Keep
    # those arrivals in timing coverage, never count them as thermal wins.
    thermal = [
        r["thermal"] or {}
        for r in paired
        if (r["thermal"] or {}).get("reason")
        not in ("no_matched_vacancy", "unattributed_occupancy")
    ]
    result["thermal_samples"] = sum("policy" in t and "fixed" in t for t in thermal)
    result["prior_mae"] = (
        sum(r["prior"]["error"] for r in paired) / count
        if all(r.get("prior") for r in paired)
        else None
    )
    result["forecast_mae"] = (
        sum(r["forecast"]["error"] for r in paired if r["forecast"])
        / (count - result["abstentions"])
        if coverage
        else None
    )
    if count < 6:
        result["reason"] = "insufficient_returns"
    elif coverage < 0.7:
        result["reason"] = "low_coverage"
    elif result["baseline_loss"] <= 0 or result["loss"] > 0.9 * result["baseline_loss"]:
        result["reason"] = "insufficient_gain"
    elif result["updated_loss"] > result["baseline_loss"]:
        result["reason"] = "updates_worse_than_baseline"
    elif result["late"] > result["baseline_late"]:
        result["reason"] = "more_late_returns"
    elif len(thermal) < 6 or any(
        "policy" not in t or "fixed" not in t for t in thermal
    ):
        result["reason"] = "thermal_evidence_missing"
    elif any(t["policy"]["minutes"] > t["fixed"]["minutes"] for t in thermal):
        result["reason"] = "arrival_discomfort"
    else:
        result["eligible"] = True
        if all(
            t.get("reason") is None
            and t["policy"]["cost"] is not None
            and t["fixed"]["cost"] is not None
            for t in thermal
        ):
            result["economic"] = (
                sum(t["policy"]["cost"] - t["fixed"]["cost"] for t in thermal) <= 0
            )
    return result
