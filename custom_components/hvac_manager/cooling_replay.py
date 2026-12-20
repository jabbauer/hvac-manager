"""Offline cooling experiment. No HA registration, service calls or control output.

The caller supplies a frozen snapshot, one price/peak event and the time at
which each signed retail quote was available. Results are simulation estimates.
"""

from dataclasses import dataclass
from math import isfinite

from .inputs import HOUR, MINUTE, hour, weather_slot_usable
from .planner import QUARTER, baseline_schedule, schedule_grid, simulate, terminal
from .types import Demand


@dataclass(frozen=True)
class Breakdown:
    before_cost: float
    event_cost: float
    recovery_cost: float
    recovery_kwh: float
    starts: int


def breakdown(path, event_start, event_end, running):
    before = event = recovery = energy = 0.0
    starts = 0
    for s in path.steps:
        starts += int(not running and s.runtime > 0)
        running = s.runtime > 0
        if s.start < event_start:
            before += s.cost
        elif s.start < event_end:
            event += s.cost
        else:
            recovery += s.cost
            energy += s.kwh
    return Breakdown(before, event, recovery, energy, starts)


def timing_ok(steps, snap, settings):
    # Audit actual transitions, independently of the simulator's timer state.
    native = settings.get("ecobee_thresholds") or {}
    on = native.get("compressor_min_on_time", settings["cycle_minutes"])
    off = native.get("compressor_min_cycle_off_time", settings["off_minutes"] * 60) / 60
    tail = max(settings["run_on_minutes"], native.get("cool_dissipation_time", 0) / 60)
    running = snap.thermostat.action == "cooling"
    since = snap.now - settings["action_minutes"] * MINUTE
    cursor = snap.now
    for s in steps:
        if s.start != cursor or s.end <= cursor:
            return False
        cursor = s.end
        active = s.runtime > 0
        if active != running:
            if s.start - since < (on if running else off) * MINUTE:
                return False
            running = active
            since = s.start
        for p in snap.peaks:
            if (
                s.start < p.end
                and s.end > p.protect_from
                and (active or s.demand.mode != "off")
            ):
                return False
            if active and s.start < p.end and s.end + tail * MINUTE > p.start:
                return False
    return True


@dataclass(frozen=True)
class Alternative:
    lead_minutes: int
    offset_f: float
    nominal_cost: float
    conservative_cost: float
    runtime: float
    max_rh: float
    minimum_savings: float
    nominal: Breakdown
    conservative: Breakdown


@dataclass(frozen=True)
class Replay:
    status: str
    evaluated: int = 0
    reference: Alternative | None = None
    selected: Alternative | None = None
    rejected: tuple = ()
    qualifying: tuple = ()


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
    step_minutes=5,
    expired=None,
):
    """Try every 15-minute lead up to four hours, then recover for six hours."""
    if step_minutes not in (1, 5):
        raise ValueError("step_minutes must be 1 or 5")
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
        or "exchange" not in model.moisture
        or not all(
            isfinite(n)
            for values in (model.thermal, model.moisture, model.errors)
            for n in values.values()
        )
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
    native = settings.get("ecobee_thresholds") or {}
    if not all(
        type(n) in (int, float) and isfinite(n) and n > 0
        for n in (
            settings["cycle_minutes"],
            settings["off_minutes"],
            settings["ac_kw"],
            native.get("compressor_min_on_time", settings["cycle_minutes"]),
            native.get("compressor_min_cycle_off_time", settings["off_minutes"] * 60),
        )
    ) or not isfinite(settings["action_minutes"]):
        return Replay("invalid_timer_or_power")
    if snap.peaks and not all(
        type(n) in (int, float) and isfinite(n) and n >= 0
        for n in (
            settings.get("run_on_minutes"),
            native.get("cool_dissipation_time", 0),
        )
    ):
        return Replay("unknown_run_on")
    settings = dict(settings)
    if not snap.peaks:
        settings["run_on_minutes"] = 0
    if snap.thermostat.action == "idle" and "compressor_min_cycle_off_time" in native:
        settings["last_cooling_end"] = snap.now - settings["action_minutes"] * MINUTE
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
            or slot.weather_issue is None
            or slot.weather_retrieved is None
            or slot.end != stamp + HOUR
            or not isfinite(slot.temperature)
            or slot.humidity is None
            or not 0 <= slot.humidity <= 100
            or slot.price is None
            or not isfinite(slot.price)
            or not slot.weather_issue <= slot.weather_retrieved <= snap.now
            or not price_as_of.get(stamp)
            or price_as_of[stamp] > snap.now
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
    if step_minutes == 1:
        grid = sorted(
            set(grid)
            | {
                snap.now + i * MINUTE
                for i in range(1, int((end - snap.now) / MINUTE) + 1)
            }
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

    if expired and expired():
        return Replay("budget")
    baseline = evaluate(reference)
    if not all(
        all(
            bounds[0] <= s.temperature <= bounds[1]
            for s in path.steps
            if s.temperature is not None
        )
        and valid_path(path, end, max_rh)
        and timing_ok(path.steps, snap, settings)
        for path in baseline
    ):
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
            *(
                breakdown(
                    p, event_start, event_end, snap.thermostat.action == "cooling"
                )
                for p in paths
            ),
        )

    base = summary(0, 0, baseline)
    winner = base
    rejected = []
    qualifying = []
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
            if expired and expired():
                return Replay("budget", evaluated)
            paths = evaluate(demands)
            evaluated += 1
            if not all(timing_ok(path.steps, snap, settings) for path in paths):
                rejected.append((lead * 15, offset, "timing_or_protection"))
                continue
            if not all(
                valid_path(path, end, max_rh)
                and all(bounds[0] <= s.temperature <= bounds[1] for s in path.steps)
                for path in paths
            ):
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
            ):
                qualifying.append(trial)
                if trial.minimum_savings > winner.minimum_savings + 1e-9:
                    winner = trial
            else:
                rejected.append((lead * 15, offset, "savings_floor"))
    if expired and expired():
        return Replay("budget", evaluated)
    return Replay(
        "reference" if winner is base else "precool",
        evaluated,
        base,
        winner,
        tuple(rejected),
        tuple(qualifying),
    )
