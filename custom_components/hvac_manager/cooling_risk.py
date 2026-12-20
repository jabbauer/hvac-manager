"""Bounded cooling experiment. No access to HA services or Automatic decisions."""

from dataclasses import dataclass, replace
from datetime import datetime
from math import isfinite
from random import Random
from statistics import mean
from time import monotonic

from .cooling_replay import breakdown, equivalent, replay, timing_ok, valid_path
from .inputs import HOUR, MINUTE, hour, number
from .planner import baseline_schedule, schedule_grid, simulate
from .scenario_risk import (
    RISK_WEIGHT,
    SCENARIO_COUNT,
    scenario,
    scenario_holdout_start,
    supported_blocks,
)
from .supervisor import peak_declarations
from .types import Demand


@dataclass(frozen=True)
class Event:
    start: datetime
    end: datetime
    reasons: tuple


def advisory(snap, sources, lead, released, *, hour_ending=(), report_times=None):
    """Read provider evidence without changing the supervisor's committed intervals."""
    # Read the live forecast independently of any earlier locked hour.
    # Validate provider freshness, risk flag, hour convention and daily cap
    # through the same decoder. Never pass this copy back to the supervisor.
    predictions = [
        (name, {**data, "prediction_time_locked": False}, fresh)
        for name, data, fresh in sources
        if data.get("predicted_peak_time")
    ]
    declared = peak_declarations(
        snap.now, predictions, lead, hour_ending=hour_ending, report_times=report_times
    )
    return tuple(
        p
        for p in declared
        if p.id not in released
        and p.start > snap.now
        and not any(peak.start <= p.start < peak.end for peak in snap.peaks)
        and all(label.endswith(": predicted") for label in p.sources)
    )


def events(snap, quotes, signals=()):
    """Quotes are (raw supply, combined retail, available at). Preserve signed rates."""
    spans = []
    prior = []
    stamp = hour(snap.now)
    slots = {s.start: s for s in snap.forecasts}
    if len(slots) != len(snap.forecasts):
        return ()
    while stamp + HOUR <= snap.now + 24 * HOUR:
        raw, price, known = quotes.get(stamp, (None, None, None))
        slot = slots.get(stamp)
        if (
            slot is None
            or number(raw) is None
            or number(price) is None
            or price != slot.price
            or not known
            or known > snap.now
        ):
            break
        if prior and price > min(prior[-4:]) and stamp > snap.now:
            spans.append(Event(stamp, stamp + HOUR, ("price",)))
        prior.append(price)
        stamp += HOUR
    for p in (*snap.peaks, *signals):
        if p.declared <= snap.now < p.start < p.end <= snap.now + 24 * HOUR:
            spans.append(
                Event(
                    p.start, p.end, ("protected" if p in snap.peaks else "predicted",)
                )
            )
    merged = []
    for event in sorted(spans, key=lambda e: e.start):
        if merged and event.start <= merged[-1].end:
            prev = merged.pop()
            event = Event(
                prev.start,
                max(prev.end, event.end),
                tuple(sorted(set(prev.reasons + event.reasons))),
            )
        merged.append(event)
    return tuple(merged)


def assess(path, snap, settings, bounds, end, max_rh):
    if not (
        path.equipment_ok
        and path.steps
        and path.steps[-1].end == end
        and path.cost is not None
        and isfinite(path.cost)
        and timing_ok(path.steps, snap, settings)
        and all(
            s.temperature is not None
            and isfinite(s.temperature)
            and s.humidity is not None
            and 0 <= s.humidity <= 100
            for s in path.steps
        )
    ):
        return None
    return bool(
        valid_path(path, end, max_rh)
        and all(bounds[0] <= s.temperature <= bounds[1] for s in path.steps)
    )


def displaced_energy(snap, grid, target, model, settings, bounds, max_rh):
    """Gross compressor energy in mandatory hours without curtailment, counted once."""
    if not any(p.start < grid[-1] and p.end > snap.now for p in snap.peaks):
        return None
    free = replace(snap, peaks=())
    path = simulate(
        free,
        grid,
        baseline_schedule(free, grid, settings, Demand("cool", target)),
        model,
        settings,
        {},
        bounds,
        exact_timers=True,
    )
    if not assess(path, free, settings, bounds, grid[-1], max_rh):
        return None
    return sum(
        s.kwh for s in path.steps if any(p.start <= s.start < p.end for p in snap.peaks)
    )


def summarize(costs, recovery, successes):
    average = mean(costs)
    downside = mean(sorted(costs, reverse=True)[:2]) - average
    return dict(
        mean_cost=average,
        downside=downside,
        score=average + RISK_WEIGHT * downside,
        recovery_cost=mean(recovery),
        successes=successes,
    )


def rank(
    snap,
    model,
    settings,
    bounds,
    target,
    quotes,
    event,
    samples,
    *,
    training_end,
    deadline,
    cancelled=None,
    max_rh=60,
    seed=7301,
    power_kw=None,
):
    """Evaluate one frozen event. No partial winner survives cancellation."""

    def expired():
        return monotonic() >= deadline or bool(cancelled and cancelled.is_set())

    def stop(reason):
        return {"status": reason, "selected": None}

    if expired():
        return stop("budget")
    if power_kw is not None and (
        len(power_kw) != SCENARIO_COUNT
        or any(number(x) is None or x <= 0 for x in power_kw)
    ):
        return stop("invalid_power_scenarios")
    horizon = event.end + 6 * HOUR
    if not snap.now < event.start < event.end <= snap.now + 24 * HOUR:
        return stop("event_outside_window")
    slots = {s.start: s for s in snap.forecasts}
    stamp = hour(snap.now)
    as_of = {}
    while stamp < horizon:
        raw, price, known = quotes.get(stamp, (None, None, None))
        slot = slots.get(stamp)
        if (
            slot is None
            or number(raw) is None
            or number(price) is None
            or price != slot.price
            or not known
            or known > snap.now
        ):
            return stop("missing_quote")
        as_of[stamp] = known
        stamp += HOUR
    asof = snap.now.timestamp()
    samples = tuple(samples)
    cutoff = scenario_holdout_start(samples, asof)
    if cutoff is None or number(training_end) is None:
        return stop("insufficient_scenarios")
    blocks = supported_blocks(
        samples, as_of=asof, holdout_start=max(cutoff, training_end)
    )
    if len(blocks) < SCENARIO_COUNT:
        return stop("insufficient_scenarios")
    passes = []
    for step in (5, 1):
        result = replay(
            snap,
            model,
            settings,
            bounds,
            event.start,
            event.end,
            target,
            as_of,
            step_minutes=step,
            max_rh=max_rh,
            expired=expired,
        )
        if not result.reference:
            return stop(result.status)
        passes.append(
            {
                (q.lead_minutes, q.offset_f): q
                for q in (result.reference, *result.qualifying)
            }
        )
    keys = sorted(
        passes[0].keys() & passes[1].keys(),
        key=lambda key: (-min(p[key].minimum_savings for p in passes), key),
    )
    ref = (0, 0)
    keys = [ref] + [k for k in keys if k != ref][:3]
    grid = sorted(
        set(schedule_grid(snap, horizon))
        | {event.start, event.end}
        | {
            event.start - i * 15 * MINUTE
            for i in range(1, 17)
            if event.start - i * 15 * MINUTE >= snap.now
        }
    )
    default = baseline_schedule(snap, grid, settings, Demand("cool", target))
    schedules = {
        key: [
            Demand("cool", target - key[1], reason="preparation")
            if event.start - key[0] * MINUTE <= t < event.start and d.mode == "cool"
            else d
            for t, d in zip(grid[:-1], default, strict=True)
        ]
        for key in keys
    }
    settings = dict(settings)
    if not snap.peaks:
        settings["run_on_minutes"] = 0
    if snap.thermostat.action == "idle" and "compressor_min_cycle_off_time" in (
        settings.get("ecobee_thresholds") or {}
    ):
        settings["last_cooling_end"] = snap.now - settings["action_minutes"] * MINUTE
    avoided = displaced_energy(snap, grid, target, model, settings, bounds, max_rh)
    if expired():
        return stop("budget")
    if len(keys) == 1:
        return {**stop("no_common_saving"), "peak_kwh": avoided}
    rng = Random(seed)
    costs = {k: [] for k in keys}
    recovery = {k: [] for k in keys}
    successes = dict.fromkeys(keys, 0)
    invalid = set()
    for index in range(SCENARIO_COUNT):
        if expired():
            return stop("budget")
        draw, config = scenario(snap, settings, horizon, blocks, rng)
        if power_kw is not None:
            config["ac_kw"] = power_kw[index]
        for key in keys:
            if key in invalid:
                continue
            if expired():
                return stop("budget")
            paths = [
                simulate(
                    draw,
                    grid,
                    schedules[key],
                    model,
                    config,
                    {},
                    bounds,
                    exact_timers=True,
                    conservative=c,
                    opening_stage_evidence=True,
                )
                for c in (False, True)
            ]
            good = [assess(p, draw, config, bounds, horizon, max_rh) for p in paths]
            if key == ref:
                reference = paths
                if None in good:
                    return stop("incomplete_reference")
            if None in good or any(
                not equivalent(p.end, b.end) or p.cost > b.cost + 1e-9
                for p, b in zip(paths, reference, strict=True)
            ):
                invalid.add(key)
                continue
            successes[key] += int(all(good))
            costly = max(paths, key=lambda p: p.cost)
            costs[key].append(costly.cost)
            recovery[key].append(
                breakdown(
                    costly, event.start, event.end, draw.thermostat.action == "cooling"
                ).recovery_cost
            )
    if expired():
        return stop("budget")
    results = {
        k: summarize(costs[k], recovery[k], successes[k])
        for k in keys
        if k not in invalid
    }
    for k, stats in results.items():
        stats.update(
            lead_minutes=k[0],
            offset_f=k[1],
            nominal_cost=passes[0][k].nominal_cost,
            runtime_minutes=passes[0][k].runtime,
            effective_start=(event.start - k[0] * MINUTE).isoformat()
            if k != ref
            else None,
            minimum_savings=min(p[k].minimum_savings for p in passes),
        )
    baseline = results[ref]
    choices = [
        s
        for s in results.values()
        if s["successes"] >= 0.9 * SCENARIO_COUNT
        and s["mean_cost"] < baseline["mean_cost"]
        and s["score"] < baseline["score"]
    ]
    if baseline["successes"] < 0.9 * SCENARIO_COUNT:
        return stop("reference_comfort")
    winner = min(choices, key=lambda s: s["score"], default=None)
    return {
        "status": "precool" if winner else "reference",
        "selected": winner,
        "reference": baseline,
        "candidates": list(results.values()),
        "incomparable": len(invalid),
        "draws": SCENARIO_COUNT,
        "blocks": len(blocks),
        "reasons": event.reasons,
        "event_start": event.start.isoformat(),
        "event_end": event.end.isoformat(),
        "recovery_end": horizon.isoformat(),
        "power_basis": "scenario" if power_kw is not None else "fixed",
        "protection_credit": None,
        "peak_kwh": avoided,
    }
