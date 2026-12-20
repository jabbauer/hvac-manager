"""Cooling evidence worker. Never submits demands or changes the active plan."""

import logging
from dataclasses import replace
from datetime import UTC, datetime
from threading import Event
from time import monotonic

from .cooling_risk import events, rank
from .inputs import HOUR, MINUTE, PEAK_HEARTBEAT, hour, timestamp, weather_slot_usable
from .model import Model, train
from .rates import dollars
from .scenario_risk import joint_residuals, scenario_holdout_start
from .supervisor import window

_LOGGER = logging.getLogger(__name__)


def study(snap, settings, bounds, target, quotes, event, evidence, cancel, deadline):
    """Fit a separate model strictly before the joint residual window."""
    if cancel.is_set() or monotonic() >= deadline:
        return {"status": "budget"}
    samples = tuple(joint_residuals(evidence["hourly"], evidence["weather"]))
    cutoff = scenario_holdout_start(samples, snap.now.timestamp())
    if cutoff is None:
        return {"status": "insufficient_scenarios"}
    rows = [
        r
        for r in evidence["observations"]
        if r["time"] < cutoff and r.get("source") == settings["source"]
    ]
    model = train(Model(), rows)
    return rank(
        snap,
        model,
        settings,
        bounds,
        target,
        quotes,
        event,
        samples,
        training_end=cutoff,
        deadline=deadline,
        cancelled=cancel,
    )


def frame(manager, snap, da, signals):
    """Use explicitly confirmed retail and supply pairs. No estimated prices."""

    def skip(status):
        return status, None

    if (
        manager.control.mode != "shadow"
        or snap.thermostat.mode != "cool"
        or snap.intended_mode != "cool"
    ):
        return skip("inactive")
    if (
        manager.control.manual_off
        or manager.control.fault
        or manager.conditions.paused
        or snap.hold
        or snap.ready
        or manager.shadow.get("deadline")
        or any(d is not False for d in snap.doors)
    ):
        return skip("comfort_or_protection")
    target = manager.returns.config.get("targets", {}).get("cool_occupied")
    if target is None:
        return skip("missing_cooling_target")
    if (
        snap.indoor is None
        or snap.humidity is None
        or manager.metrics.action_since is None
        or snap.thermostat.action not in ("idle", "cooling")
    ):
        return skip("ineligible_state")
    if not snap.quality.get("weather", "").startswith("available"):
        return skip("weather_unavailable")
    if any(
        manager.settings.get(k) and snap.quality.get(k) not in ("fresh", PEAK_HEARTBEAT)
        for k in ("pjm", "comed")
    ):
        return skip("peak_source_unavailable")
    retrieved = timestamp((manager.coverage or {}).get("retrieved"))
    if not retrieved or retrieved > snap.now:
        return skip("missing_quote")
    pairs = manager.coverage_wait.get("confirmed", {})
    quotes = {}
    slots = []
    for slot in snap.forecasts:
        stamp = slot.start
        raw, combined = pairs.get(stamp, (None, None))
        if stamp in da and da[stamp] == dollars(combined) and raw is not None:
            quotes[stamp] = (raw, da[stamp], snap.now)
        if (
            stamp == hour(snap.now)
            and slot.weather_observed
            and not slot.weather_issue
            and weather_slot_usable(slot, snap.now)
        ):
            slot = replace(
                slot, weather_issue=slot.weather_observed, weather_retrieved=snap.now
            )
        slots.append(replace(slot, price=da.get(stamp)))
    frozen = replace(snap, forecasts=tuple(slots))
    candidates = events(frozen, quotes, signals)
    if not candidates:
        return skip("missing_quote" if hour(snap.now) not in quotes else "no_event")
    event = min(candidates, key=lambda e: ("protected" not in e.reasons, e.start))
    by_hour = {s.start: s for s in slots}
    stamp = hour(snap.now)
    while stamp < event.end + 6 * HOUR:
        slot = by_hour.get(stamp)
        if stamp not in quotes:
            return skip("missing_quote")
        if (
            not weather_slot_usable(slot, snap.now)
            or not slot.weather_issue
            or not slot.weather_retrieved
        ):
            return skip("missing_weather_history")
        stamp += HOUR
    bounds = tuple(window(snap, manager.settings, manager.learning.boundary(snap)))
    settings = {
        **manager.settings,
        "action_minutes": (snap.now - manager.metrics.action_since) / MINUTE,
        "source": "/".join(
            manager.settings.get(k) or "" for k in ("thermostat", "indoor", "humidity")
        ),
    }
    if manager.metrics.slow is not None:
        settings["slow_temperature"] = manager.metrics.slow
    return "evaluating", (frozen, settings, bounds, target, quotes, event)


class CoolingShadow:
    """One executor job at a time. Obsolete results cannot repopulate the panel."""

    def __init__(self):
        self.view = {"status": "inactive"}
        self.task = self.cancel = self.key = self.next_job = None

    def clear(self, status="inactive"):
        if self.cancel:
            self.cancel.set()
        self.key = self.next_job = None
        self.view = {"status": status}

    def refresh(self, manager, snap, da, signals):
        status, job = frame(manager, snap, da, signals)
        if not job:
            self.clear(status)
            return
        frozen, settings, bounds, target, quotes, event = job
        key = (
            int(snap.now.timestamp() // 300),
            snap.indoor,
            snap.humidity,
            snap.thermostat,
            snap.peaks,
            bounds,
            target,
            event,
            manager.metrics.action_since,
            settings.get("ecobee_thresholds"),
            tuple((t, raw, price) for t, (raw, price, _) in quotes.items()),
            tuple(
                (
                    s.start,
                    s.temperature,
                    s.humidity,
                    s.weather_issue,
                    s.weather_observed,
                    s.weather_retrieved if not s.weather_observed else None,
                )
                for s in frozen.forecasts
            ),
        )
        if key == self.key:
            return
        self.clear(status)
        self.key = key
        self.cancel = Event()
        self.next_job = (
            *job,
            manager.experiments.capture(),
            self.cancel,
            monotonic() + 5,
        )
        if self.task is None:
            self.task = manager.entry.async_create_background_task(
                manager.hass,
                self.run(manager),
                "HVAC cooling evidence",
                eager_start=False,
            )

    async def run(self, manager):
        try:
            while self.next_job and not manager.closed:
                job, self.next_job = self.next_job, None
                cancel = job[-2]
                try:
                    result = await manager.hass.async_add_executor_job(study, *job)
                except Exception:
                    _LOGGER.exception("Cooling comparison failed")
                    result = {"status": "unavailable"}
                if (
                    manager.closed
                    or cancel.is_set()
                    or manager.control.mode != "shadow"
                ):
                    continue
                if monotonic() >= job[-1]:
                    result = {"status": "budget"}
                if datetime.now(UTC) >= job[5].start:
                    result = {"status": "event_started"}
                self.view = result
                manager.publish()
        finally:
            self.task = None
