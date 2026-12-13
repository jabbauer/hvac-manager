"""Bounded schedule edits with a common physical and cost comparison."""

from dataclasses import dataclass, replace
from time import monotonic

from .const import CHICAGO
from .inputs import HOUR, MINUTE, hour, weather_slot_usable
from .model import (
    Building,
    advance,
    equipment_energy,
    humidity_ratio,
    relative_humidity,
    stage_label,
)
from .rates import electricity_cost
from .supervisor import baseline
from .types import Demand, Plan, PlanStep

QUARTER = 15 * MINUTE


@dataclass(frozen=True)
class Evaluation:
    steps: tuple
    end: Building
    violations: tuple
    coast: float
    changes: int
    cost: float | None
    equipment_ok: bool
    ready: object
    peak_ordinary: float


def minutes(delta):
    return delta.total_seconds() / 60


def action_for(demand, temp, prior, deadband):
    heat = (
        demand.low
        if demand.mode in ("auto", "heat_cool")
        else (demand.target if demand.mode == "heat" else None)
    )
    cool = (
        demand.high
        if demand.mode in ("auto", "heat_cool")
        else (demand.target if demand.mode == "cool" else None)
    )
    if heat is not None and temp < heat + (
        deadband if prior == "heating" else -deadband
    ):
        return "heating", heat - temp
    if cool is not None and temp > cool - (
        deadband if prior == "cooling" else -deadband
    ):
        return "cooling", temp - cool
    return "idle", 0.0


def readiness_deviation(target, temperature):
    return max(0.0, abs(temperature - target) - 1)


def simulate(snap, grid, demands, model, settings, gas, bounds, *, conservative=False):
    by_hour = {slot.start: slot for slot in snap.forecasts}
    state = Building(
        snap.indoor,
        settings.get("slow_temperature", snap.indoor),
        humidity_ratio(snap.indoor, snap.humidity),
    )
    action = snap.thermostat.action
    elapsed = settings.get("action_minutes", 0.0)
    previous_stage = None
    residual_run_on = 0.0
    low, high = bounds
    ordinary = ready_error = peak_error = peak_ordinary = coast = 0.0
    changes = 0
    steps = []
    equipment_ok = True
    want = snap.ready
    recovery = (
        snap.now if want and readiness_deviation(want.target, state.air) == 0 else None
    )
    ready = None
    for index, (start, end) in enumerate(zip(grid, grid[1:])):
        demand = demands[index]
        slot = by_hour.get(hour(start))
        if slot is None or slot.temperature is None:
            break
        outdoor, price = slot.temperature, slot.price
        outside_water = humidity_ratio(outdoor, slot.humidity)
        if index and demand != demands[index - 1]:
            changes += 1
        peak = next((p for p in snap.peaks if p.protect_from <= start < p.end), None)
        after = next((p for p in snap.peaks if p.protect_from > start), None)
        while start < end:
            stop = min(start + 5 * MINUTE, end)
            duration = minutes(stop - start)
            requested, delta = action_for(
                demand, state.air, action, settings.get("deadband", 0.5)
            )
            if demand.mode != "off" and requested != action:
                limit = (
                    settings.get("cycle_minutes", 0.0)
                    if action in ("heating", "cooling")
                    else (settings.get("off_minutes", 0.0))
                )
                if elapsed < limit:
                    requested = action if action in ("heating", "cooling") else "idle"
            if requested in ("heating", "cooling") and action != requested and after:
                cycle = settings.get("cycle_minutes", 0.0)
                run_on = settings.get("run_on_minutes", 8.0)
                if start + cycle * MINUTE > after.protect_from or (
                    start + (cycle + run_on) * MINUTE > after.start
                ):
                    if demand.reason == "preparation":
                        equipment_ok = False
                    requested = "idle"
            stage = label = None
            if action == "heating" and requested != "heating":
                residual_run_on = settings.get("run_on_minutes", 0.0)
            if requested != action:
                elapsed = 0.0
                changes += 1
            if requested == "heating":
                label, stage = stage_label(max(0.0, delta), elapsed, settings)
                previous_stage = stage
                residual_run_on = 0.0
            hours = duration / 60
            kwh, therms = equipment_energy(requested, hours, stage, settings)
            if residual_run_on:
                tail = min(duration, residual_run_on)
                residual_run_on -= tail
                tail_kwh, _ = equipment_energy(
                    "heating", 0.0, previous_stage, settings, tail / 60
                )
                kwh = kwh + tail_kwh if None not in (kwh, tail_kwh) else None
            state = advance(
                model,
                state,
                hours,
                outdoor,
                outside_water,
                float(
                    requested == "heating"
                    and (
                        (label or "").startswith("small")
                        or "large" not in model.thermal
                    )
                ),
                float(
                    requested == "heating"
                    and "large" in model.thermal
                    and (label or "").startswith("large")
                ),
                float(requested == "cooling"),
                conservative,
            )
            rh = relative_humidity(state.air, state.water)
            day = start.astimezone(CHICAGO).date()
            ec = electricity_cost(kwh, price)
            rate = gas.get(day)
            gc = (
                0.0
                if therms == 0
                else therms * rate
                if None not in (therms, rate)
                else None
            )
            cost = ec + gc if None not in (ec, gc) else None
            action, elapsed = requested, elapsed + duration
            outside = max(0.0, low - state.air, state.air - high) * duration
            coast += abs(state.air - (low + high) / 2) * duration
            if peak and start >= peak.start:
                peak_error += max(0.0, 65 - state.air, state.air - 86) * duration
                peak_ordinary += outside
            else:
                ordinary += outside
            if want:
                deviation = readiness_deviation(want.target, state.air)
                if deviation == 0:
                    recovery = recovery or stop
                    # An early run only counts if it is still in tolerance at the
                    # deadline and continuously through the following 15 minutes.
                    if ready is None and stop >= max(want.time, recovery) + QUARTER:
                        ready = recovery
                else:
                    recovery = None
                if stop > want.time and start < want.time + QUARTER:
                    overlap = min(stop, want.time + QUARTER) - max(start, want.time)
                    ready_error += deviation * minutes(overlap)
            stage_range = None
            if requested == "heating" and stage is None:
                estimates = [
                    equipment_energy("heating", hours, candidate, settings)
                    for candidate in (1, 2)
                ]
                if (
                    price is not None
                    and rate is not None
                    and all(None not in pair for pair in estimates)
                ):
                    stage_range = tuple(
                        sorted(e * price + g * rate for e, g in estimates)
                    )
            steps.append(
                PlanStep(
                    start,
                    stop,
                    demand,
                    state.air,
                    rh,
                    duration if action in ("heating", "cooling") else 0.0,
                    label,
                    kwh,
                    therms,
                    cost,
                    ec,
                    gc,
                    stage_range,
                )
            )
            start = stop
    total = (
        sum(step.cost for step in steps)
        if steps and all(step.cost is not None for step in steps)
        else None
    )
    return Evaluation(
        tuple(steps),
        state,
        (ordinary, ready_error, peak_error),
        coast,
        changes,
        total,
        equipment_ok,
        ready,
        peak_ordinary,
    )


def terminal(candidate, base, mode):
    if (
        mode != "cool"
        and min(candidate.air - base.air, candidate.slow - base.slow) < -0.5
    ):
        return False
    if (
        mode != "heat"
        and max(candidate.air - base.air, candidate.slow - base.slow) > 0.5
    ):
        return False
    if (
        candidate.water is not None
        and base.water is not None
        and (
            relative_humidity(base.air, candidate.water)
            > relative_humidity(base.air, base.water) + 2
        )
    ):
        return False
    return True


def better(candidate, best, base, mode):
    if not candidate.equipment_ok or len(candidate.steps) != len(base.steps):
        return False
    if candidate.violations != best.violations:
        return candidate.violations < best.violations
    if None in (candidate.cost, best.cost) or not terminal(
        candidate.end, base.end, mode
    ):
        return False
    if abs(candidate.cost - best.cost) >= 0.01:
        return candidate.cost < best.cost
    return (candidate.coast, candidate.changes) < (best.coast, best.changes)


def schedule_grid(snap, end):
    boundaries = {snap.now, end}
    stamp = hour(snap.now)
    while stamp < end:
        if stamp > snap.now:
            boundaries.add(stamp)
        stamp += QUARTER
    for peak in snap.peaks:
        boundaries.update(
            t for t in (peak.protect_from, peak.start, peak.end) if snap.now < t < end
        )
    if snap.hold and snap.now < snap.hold.end < end:
        boundaries.add(snap.hold.end)
    if snap.ready:
        boundaries.update(
            t
            for t in (snap.ready.time, snap.ready.time + QUARTER)
            if snap.now < t < end
        )
    return sorted(boundaries)


def plan(snap, model, settings, gas, bounds, deadline=None):
    deadline = monotonic() + 10 if deadline is None else deadline
    now = snap.now
    valid_until = now + 5 * MINUTE
    ordinary = baseline(
        snap,
        settings,
        bounds,
        1 + model.errors.get(snap.intended_mode, 0.0),
        mode_since=settings.get("mode_since"),
    )
    mode = ordinary.mode
    if snap.indoor is None or not model.supports(mode):
        return Plan(
            snap.revision,
            now,
            valid_until,
            quality=(
                "Measured indoor temperature unavailable"
                if snap.indoor is None
                else "Thermal model not trained for the current HVAC mode"
                if mode != "off"
                else "HVAC mode is Off"
            ),
            readiness="unverified" if snap.ready else None,
        )
    end = now + 24 * HOUR
    for peak in snap.peaks:
        end = max(end, min(now + 36 * HOUR, peak.end + 6 * HOUR))
    if snap.ready:
        end = max(end, min(now + 36 * HOUR, snap.ready.time + QUARTER))
    forecast = {slot.start: slot for slot in snap.forecasts}
    if "weather" in snap.quality and not snap.quality["weather"].startswith(
        "available"
    ):
        end = now
    for stamp in schedule_grid(snap, end)[:-1]:
        if not weather_slot_usable(forecast.get(hour(stamp)), now):
            end = stamp
            break
    if end == now:
        return Plan(
            snap.revision,
            now,
            valid_until,
            quality="Weather forecast unavailable or freshness uncertain",
            readiness="unverified" if snap.ready else None,
        )
    grid = schedule_grid(snap, end)
    baseline_policy = replace(ordinary, reason="baseline")
    schedule = []
    for stamp in grid[:-1]:
        if settings.get("manual_off"):
            demand = Demand("off", reason="manual off")
        elif any(p.protect_from <= stamp < p.end for p in snap.peaks):
            demand = Demand("off", reason="peak")
        elif snap.hold and stamp < snap.hold.end:
            demand = Demand(
                snap.hold.mode,
                snap.hold.target,
                snap.hold.low,
                snap.hold.high,
                reason="hold",
            )
        else:
            demand = baseline_policy
        schedule.append(demand)

    def run(candidate, conservative=False):
        return simulate(
            snap,
            grid,
            candidate,
            model,
            settings,
            gas,
            bounds,
            conservative=conservative,
        )

    nominal = slower = None
    ready = snap.ready
    if ready and ready.mode == mode and not settings.get("manual_off"):
        earliest = None
        for i in reversed(range(len(schedule))):
            if monotonic() >= deadline:
                break
            if grid[i] >= ready.time:
                continue
            candidate = list(schedule)
            for j in range(i, len(schedule)):
                if grid[j] >= ready.time + QUARTER:
                    break
                if candidate[j].reason == "baseline":
                    target = min(bounds[1], max(bounds[0], ready.target))
                    candidate[j] = Demand(ready.mode, target, reason="ready by")
            conservative_result = run(candidate, True)
            earliest = candidate
            if (
                conservative_result.ready is not None
                and conservative_result.ready <= ready.time
            ):
                break
        if earliest is not None:
            schedule = earliest

    base = best = run(schedule)
    chosen = list(schedule)

    # Add a common recovery tail where more valid forecast is available.
    recovery_end = min(now + 36 * HOUR, end + 6 * HOUR)
    while recovery_end > end:
        tail_grid = schedule_grid(snap, recovery_end)
        if any(
            not weather_slot_usable(forecast.get(hour(stamp)), now)
            for stamp in tail_grid[:-1]
            if stamp >= end
        ):
            recovery_end -= QUARTER
        else:
            break
    if recovery_end > end:
        recovery_grid = sorted(set(grid) | set(schedule_grid(snap, recovery_end)))

    def recover(candidate, conservative=False):
        if recovery_end <= end:
            return None
        return simulate(
            snap,
            recovery_grid,
            candidate + [baseline_policy] * (len(recovery_grid) - 1 - len(candidate)),
            model,
            settings,
            gas,
            bounds,
            conservative=conservative,
        )

    base_tail = None
    winning_comparison = base
    if (
        mode in ("heat", "cool")
        and all(door is False for door in snap.doors)
        and not (
            mode == "heat"
            and (
                base.cost is None
                or any(
                    settings.get(key) is None
                    for key in (
                        "heat1_kw",
                        "heat2_kw",
                        "heat1_btuh",
                        "heat2_btuh",
                        "stage_delta",
                        "stage_minutes",
                    )
                )
            )
        )
    ):
        for order in (range(len(schedule) - 1, -1, -1), range(len(schedule))):
            for i in order:
                if monotonic() >= deadline:
                    break
                current = chosen[i]
                if (
                    current.reason in ("peak", "hold", "manual off")
                    or current.mode != mode
                ):
                    continue
                slot = forecast.get(hour(grid[i]))
                preparing = any(
                    grid[i] < p.start <= grid[i] + 6 * HOUR for p in snap.peaks
                )
                if (
                    slot.price is None
                    and not preparing
                    and not any(best.violations[:2])
                ):
                    continue
                base_target = baseline_policy.target
                direction = 1 if mode == "heat" else -1
                targets = [
                    base_target,
                    base_target + direction,
                    base_target + 2 * direction,
                ]
                if mode == "heat" and i and current.target is not None:
                    previous = next(
                        (
                            s.temperature
                            for s in reversed(best.steps)
                            if s.end <= grid[i]
                        ),
                        snap.indoor,
                    )
                    if current.target > previous + 1:
                        targets.append(previous + 1)
                targets = {
                    min(bounds[1], max(bounds[0], value)): None for value in targets
                }
                for target in targets:
                    if current.target == target:
                        continue
                    for span in (15, 30, 60):
                        if monotonic() >= deadline:
                            break
                        candidate = list(chosen)
                        for j in range(i, len(schedule)):
                            if (
                                grid[j] >= grid[i] + span * MINUTE
                                or schedule[j].reason
                                in (
                                    "peak",
                                    "hold",
                                    "manual off",
                                    "ready by",
                                )
                                or (
                                    forecast[hour(grid[j])].price is None
                                    and not preparing
                                    and not any(best.violations[:2])
                                )
                            ):
                                break
                            candidate[j] = Demand(mode, target, reason="preparation")
                        if candidate == chosen:
                            continue
                        result = run(candidate)
                        compared = result
                        comparison_base = base
                        comparison_best = winning_comparison
                        if (
                            result.violations == best.violations
                            and (
                                not terminal(result.end, base.end, mode)
                                or comparison_best is not best
                            )
                            and recovery_end > end
                            and monotonic() < deadline
                        ):
                            base_tail = base_tail or recover(schedule)
                            compared = recover(candidate)
                            comparison_base = base_tail
                            comparison_best = (
                                recover(chosen)
                                if comparison_best is best
                                else comparison_best
                            )
                        if better(compared, comparison_best, comparison_base, mode):
                            chosen, best, winning_comparison = (
                                candidate,
                                result,
                                compared,
                            )

    if ready:
        nominal = winning_comparison.ready
        slower = (
            run(chosen, True) if winning_comparison is best else recover(chosen, True)
        ).ready
    steps = winning_comparison.steps
    deadline_covered = bool(
        ready and now <= ready.time and steps and steps[-1].end >= ready.time + QUARTER
    )
    reached = bool(
        deadline_covered and nominal and slower and max(nominal, slower) <= ready.time
    )
    comparable = terminal(
        winning_comparison.end,
        (base_tail if winning_comparison is not best else base).end,
        mode,
    )
    complete = end >= now + 24 * HOUR
    return Plan(
        snap.revision,
        now,
        valid_until,
        steps,
        nominal,
        slower,
        winning_comparison.violations,
        winning_comparison.cost if complete else None,
        (base_tail if winning_comparison is not best else base).cost
        if (complete and comparable and best.violations == base.violations)
        else None,
        "Lowest-cost evaluated schedule · model estimate"
        if complete and winning_comparison.cost is not None
        else "Incomplete forecast, stage or cost inputs · estimated",
        (
            "unverified"
            if not deadline_covered
            else "ready by requested time"
            if reached
            else "late"
            if slower
            else "unreachable_within_horizon"
        )
        if ready
        else None,
        reached,
        winning_comparison.peak_ordinary,
        winning_comparison.violations[1] if ready and deadline_covered else None,
    )
