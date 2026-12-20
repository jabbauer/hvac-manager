"""Offline cooling experiment. No HA registration, service calls or control output.

The caller supplies a frozen snapshot, one price/peak event and the time at
which each signed retail quote was available. Results are simulation estimates.
"""

from dataclasses import dataclass
from math import isfinite

from .inputs import HOUR, hour, weather_slot_usable
from .planner import QUARTER, baseline_schedule, schedule_grid, simulate, terminal
from .types import Demand


@dataclass(frozen=True)
class Alternative:
    lead_minutes: int
    offset_f: float
    nominal_cost: float
    conservative_cost: float
    runtime: float
    max_rh: float
    minimum_savings: float


@dataclass(frozen=True)
class Replay:
    status: str
    evaluated: int = 0
    reference: Alternative | None = None
    selected: Alternative | None = None
    rejected: tuple = ()


def valid_path(result, end, max_rh):
    return (
        result.equipment_ok
        and result.cost is not None
        and isfinite(result.cost)
        and result.steps
        and result.steps[-1].end == end
        and not any(result.violations)
        and all(
            step.humidity is not None
            and 0 <= step.humidity <= max_rh
            and step.temperature is not None
            and isfinite(step.temperature)
            and (step.demand.reason != "peak" or not step.runtime)
            for step in result.steps
        )
    )


def equivalent(a, b):
    # Compare room and building mass within 0.5 F in both directions.
    # Compare moisture at equal air temperature (two percentage points).
    return terminal(a, b, "cool") and terminal(b, a, "cool")


def replay(
    snap,
    model,
    settings,
    bounds,
    event_start,
    event_end,
    target,
    price_as_of,
    *,
    max_rh=60,
):
    """Try every 15-minute lead up to four hours, then recover for six hours."""
    if not (snap.now < event_start < event_end <= snap.now + 24 * HOUR):
        return Replay("event_outside_window")
    if any(
        p.declared > snap.now or not p.protect_from <= p.start < p.end
        for p in snap.peaks
    ):
        return Replay("invalid_peak_evidence")
    if (
        snap.thermostat.mode != "cool"
        or snap.thermostat.action not in ("idle", "cooling")
        or settings.get("manual_off")
        or snap.hold
        or snap.ready
        or any(door is not False for door in snap.doors)
        or snap.indoor is None
        or not isfinite(snap.indoor)
        or snap.humidity is None
        or not 0 <= snap.humidity <= max_rh <= 100
        or not bounds[0] <= target <= bounds[1]
    ):
        return Replay("ineligible_state")
    if (
        not model.supports("cool")
        or model.thermal["cool"] >= 0
        or model.moisture.get("removal", 0) >= 0
        or model.moisture.get("exchange", 0) < 0
        or settings.get("action_minutes") is None
        or settings["action_minutes"] < 0
        or not (settings.get("ac_kw") or 0) > 0
        or not (settings.get("cycle_minutes") or 0) > 0
        or not (settings.get("off_minutes") or 0) > 0
    ):
        return Replay("insufficient_model_or_equipment")
    end = event_end + 6 * HOUR
    forecasts = {s.start: s for s in snap.forecasts}
    if len(forecasts) != len(snap.forecasts):
        return Replay("duplicate_hours")
    stamp = hour(snap.now)
    peak_rate = 0.0
    while stamp < end:
        slot = forecasts.get(stamp)
        if (
            not weather_slot_usable(slot, snap.now)
            or slot.end != stamp + HOUR
            or not isfinite(slot.temperature)
            or slot.humidity is None
            or not 0 <= slot.humidity <= 100
            or slot.price is None
            or not isfinite(slot.price)
            or slot.weather_issue is not None
            and slot.weather_issue > snap.now
            or not price_as_of.get(stamp)
            or price_as_of[stamp] > snap.now
            or (
                slot.weather_retrieved is not None and slot.weather_retrieved > snap.now
            )
        ):
            return Replay("incomplete_as_of_inputs")
        peak_rate = max(peak_rate, abs(slot.price))
        stamp += HOUR
    # A five-minute simulation can end either side of a compressor boundary.
    # Reject apparent gains no larger than one such interval at the highest rate.
    resolution_cost = settings["ac_kw"] * peak_rate / 12
    leads = [i for i in range(1, 17) if event_start - i * QUARTER >= snap.now]
    grid = sorted(
        set(schedule_grid(snap, end))
        | {event_start, event_end}
        | {event_start - i * QUARTER for i in leads}
    )
    reference = baseline_schedule(snap, grid, settings, Demand("cool", target))

    def evaluate(schedule):
        return tuple(
            simulate(
                snap,
                grid,
                schedule,
                model,
                settings,
                {},
                bounds,
                conservative=c,
                exact_timers=True,
            )
            for c in (False, True)
        )

    baseline = evaluate(reference)
    if not all(valid_path(path, end, max_rh) for path in baseline):
        return Replay("reference_not_comparable", 1)

    def summary(lead, offset, paths):
        return Alternative(
            lead * 15,
            offset,
            paths[0].cost,
            paths[1].cost,
            sum(s.runtime for s in paths[0].steps),
            max(s.humidity for p in paths for s in p.steps),
            min(b.cost - p.cost for b, p in zip(baseline, paths, strict=True)),
        )

    base = summary(0, 0, baseline)
    winner = base
    rejected = []
    evaluated = 1
    for lead in leads:
        for offset in (1, 2):
            if target - offset < bounds[0]:
                continue
            demands = [
                Demand("cool", target - offset, reason="preparation")
                if event_start - lead * QUARTER <= t < event_start
                and original.mode == "cool"
                else original
                for t, original in zip(grid[:-1], reference, strict=True)
            ]
            if demands == reference:
                continue
            paths = evaluate(demands)
            evaluated += 1
            if not all(valid_path(path, end, max_rh) for path in paths):
                rejected.append((lead * 15, offset, "constraints"))
                continue
            if not all(
                equivalent(p.end, b.end) for p, b in zip(paths, baseline, strict=True)
            ):
                rejected.append((lead * 15, offset, "terminal_state"))
                continue
            trial = summary(lead, offset, paths)
            if (
                trial.minimum_savings >= 0.01
                and trial.minimum_savings > resolution_cost + 1e-9
                and trial.minimum_savings > winner.minimum_savings
            ):
                winner = trial
    return Replay(
        "reference" if winner is base else "precool",
        evaluated,
        base,
        winner,
        tuple(rejected),
    )
