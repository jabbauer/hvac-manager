"""Bounded candidate enumeration for a scheduled Shadow recovery."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from math import ceil, floor
from time import monotonic

from .comparison import Comparison, compare_schedules
from .const import CHICAGO
from .inputs import HOUR, hour
from .planner import schedule_grid
from .shadow_experiments import complete, prepare, training_expired
from .types import Demand, Thermostat


def thermostat_target(value, thermostat, bounds, rounding=round):
    step = thermostat.step if thermostat.step > 0 else 1
    origin = thermostat.minimum
    lowest = max(bounds[0], origin)
    highest = min(bounds[1], thermostat.maximum)
    low_step = ceil((lowest - origin) / step - 1e-9)
    high_step = floor((highest - origin) / step + 1e-9)
    if low_step > high_step:
        return None
    index = min(high_step, max(low_step, rounding((value - origin) / step)))
    return round(origin + index * step, 5)


@dataclass(frozen=True)
class RecoverySchedule:
    setback: float
    start: datetime
    strategy: str
    occupied: Demand
    arrival: datetime
    thermostat: Thermostat
    bounds: tuple

    def policy(self):
        last_slot, gentle = None, None
        heating = self.occupied.mode == "heat"

        def demand(stamp, air, standard):
            nonlocal last_slot, gentle
            if standard.reason != "baseline" or stamp >= self.arrival:
                return standard
            if stamp < self.start:
                target = self.setback
            elif self.strategy == "direct":
                return standard
            else:
                slot = stamp.replace(
                    minute=stamp.minute // 15 * 15, second=0, microsecond=0
                )
                if slot != last_slot:
                    limit = (
                        min(self.occupied.target, air + 1)
                        if heating
                        else max(self.occupied.target, air - 1)
                    )
                    gentle = thermostat_target(
                        limit,
                        self.thermostat,
                        self.bounds,
                        (lambda n: floor(n + 1e-9))
                        if heating
                        else (lambda n: ceil(n - 1e-9)),
                    )
                    last_slot = slot
                target = gentle
            return (
                standard
                if target == standard.target or target is None
                else Demand(self.occupied.mode, target, reason="preparation")
            )

        return demand


@dataclass(frozen=True)
class RecoveryResult:
    comparison: Comparison
    selected: RecoverySchedule | None
    occupied: float
    away: float
    runtime_seconds: float
    validation: dict | None = None
    replay: dict | None = None


def changed_recovery_coverage(previous, current, now, horizon):
    """Compare the remaining hours and local gas dates of a held comparison."""
    first_day = now.astimezone(CHICAGO).date()
    last_day = (horizon - timedelta(microseconds=1)).astimezone(CHICAGO).date()
    scope = (
        ("weather coverage", lambda stamp: hour(now) <= stamp < horizon),
        ("electricity prices", lambda stamp: hour(now) <= stamp < horizon),
        ("daily gas rates", lambda day: first_day <= day <= last_day),
    )
    return tuple(
        name
        for before, after, (name, within) in zip(previous, current, scope, strict=True)
        if tuple(item for item in before if within(item[0]))
        != tuple(item for item in after if within(item[0]))
    )


def without_recovery_costs(result):
    comparison = result.comparison
    rows = tuple(
        replace(
            row,
            cost=None,
            savings=None,
            stage_cost_range=None,
            energy={**row.energy, "electric_cost": None, "gas_cost": None}
            if row.energy is not None
            else None,
        )
        for row in comparison.candidates
        if row.name in ("reference", comparison.chosen)
    )
    return replace(
        result,
        comparison=replace(comparison, candidates=rows, disposition="cost_unverified"),
        validation={
            **result.validation,
            "risk": {"status": "unavailable", "reason": "frozen_inputs_changed"},
        }
        if result.validation is not None
        else None,
        replay=None,
    )


def setbacks(occupied, away, thermostat, bounds):
    direction = 1 if occupied > away else -1
    values = tuple(
        dict.fromkeys(
            thermostat_target(away + i * direction, thermostat, bounds)
            for i in range(ceil(abs(away - occupied)))
        )
    )
    if len(values) <= 2:
        return values
    middle = len(values) // 2
    return tuple(dict.fromkeys((values[0], values[middle], values[-1], *values[1:-1])))


def recovery_candidates(snap, occupied, away, bounds):
    arrival = snap.ready.time
    if not snap.now < arrival <= snap.now + 36 * HOUR:
        return {}
    grid = schedule_grid(snap, arrival)
    editable = tuple(
        stamp
        for stamp in grid[:-1]
        if (not snap.hold or snap.hold.end <= stamp)
        and not any(peak.protect_from <= stamp < peak.end for peak in snap.peaks)
    )
    starts = [
        snap.now,
        *(
            stamp
            for stamp in grid[1:-1]
            if stamp.minute % 15 == 0 and stamp.second == stamp.microsecond == 0
        ),
        arrival,
    ]
    zigzag = []
    for i in range(len(starts)):
        zigzag.append(starts[i // 2] if i % 2 == 0 else starts[-1 - i // 2])
    targets = setbacks(occupied.target, away, snap.thermostat, bounds)
    candidates, seen = {}, set()
    for index in range(len(zigzag)):
        for depth, target in enumerate(targets):
            start = zigzag[(index + depth) % len(zigzag)]
            split = sum(stamp < start for stamp in editable)
            for strategy in ("direct", "gentle"):
                effective = "direct" if split == len(editable) else strategy
                key = target if split else None, split, effective
                if key in seen or (split == 0 and effective == "direct"):
                    continue
                seen.add(key)
                candidates[f"recovery-{len(candidates) + 1}"] = RecoverySchedule(
                    target,
                    start,
                    effective,
                    occupied,
                    arrival,
                    snap.thermostat,
                    tuple(bounds),
                )
    return candidates


def search_recovery(
    snap, model, settings, gas, bounds, occupied, away, cancelled=None, *, budget=10
):
    started = monotonic()
    deadline = started + budget
    settings = dict(settings)
    evidence = settings.pop("_shadow_evidence", None)
    paths = settings.pop("_score_paths", None)
    snapshot, validation, episode = snap, None, None
    profiles = {} if evidence is not None else None
    if evidence is not None:
        snapshot, settings, validation = prepare(
            snap, settings, evidence, training_expired(deadline, cancelled)
        )
    alternatives = recovery_candidates(snap, occupied, away, bounds)
    comparison = compare_schedules(
        snapshot,
        model,
        settings,
        gas,
        bounds,
        alternatives,
        occupied=occupied,
        deadline=deadline,
        cancelled=cancelled,
        capture_profiles=profiles,
        capture_paths=paths,
    )
    if evidence is not None:
        comparison, validation, episode = complete(
            snap,
            snapshot,
            comparison,
            model,
            settings,
            gas,
            bounds,
            occupied,
            alternatives,
            evidence,
            validation,
            profiles,
            deadline,
            cancelled,
        )
    return RecoveryResult(
        comparison,
        alternatives.get(comparison.chosen),
        occupied.target,
        away,
        monotonic() - started,
        validation,
        episode,
    )
