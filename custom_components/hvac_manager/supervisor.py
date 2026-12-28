"""Peak commitments, external ownership, and ordinary protection."""

from dataclasses import dataclass, replace

from .const import CHICAGO
from .inputs import (
    HOUR,
    MINUTE,
    PEAK_SUCCESS,
    PJM_BUDGET_VERSIONS,
    boolean,
    hour,
    is_pjm_v231,
    pjm_activation_budget,
    timestamp,
)
from .types import Demand, Hold, Peak


def peak_declarations(now, sources, lead, *, hour_ending=(), report_times=None):
    local = now.astimezone(CHICAGO)
    if not 6 <= local.month <= 9:
        return ()
    declarations = []
    for name, data, fresh in sources:
        if not fresh or not isinstance(data, dict):
            continue
        v231 = is_pjm_v231(data)
        if data.get("integration_version") in PJM_BUDGET_VERSIONS and not v231:
            continue
        if any(
            key in data and data[key] is not None and timestamp(data[key]) is None
            for key in (
                "active_interval_start",
                "actual_activation_time",
                "predicted_peak_time",
                "locked_peak_time",
            )
        ):
            continue
        start = hour(now)
        decision_report = next(
            (stamp for key in PEAK_SUCCESS if (stamp := timestamp(data.get(key)))), None
        )
        active_stamp = timestamp(data.get("active_interval_start")) or decision_report
        if v231:
            _, budget_issue = pjm_activation_budget(data, now)
            if budget_issue:
                # Applies to new predictions and active declarations. The
                # supervisor retains previously latched protection separately.
                continue
            active_stamp = active_stamp or (report_times or {}).get(name)
            activation = timestamp(data.get("actual_activation_time"))
            window = data.get("forecast_window") or {}
            if not isinstance(window, dict):
                continue
            begin, end = timestamp(window.get("start")), timestamp(window.get("end"))
            if window and (begin is None or end is None or begin >= end):
                continue
            lock = (
                data.get("locked_peak_time")
                if boolean(data.get("prediction_time_locked"))
                else None
            )
            decision_time = timestamp(lock or data.get("predicted_peak_time"))
            same_hour = activation and hour(activation) == start
            current_decision = decision_time and hour(decision_time) == start
            explicit_hour = timestamp(data.get("active_interval_start"))
            committed = begin and end and begin <= now < end
            new_decision = (
                explicit_hour is not None
                and hour(explicit_hour) == start
                or decision_report is not None
                and hour(decision_report) == start
                and (current_decision or committed)
            )
            # The provider can re-report cached state on error. A new hour needs
            # a decision attributable to that hour within the activation budget.
            if not activation or not (same_hour or new_decision):
                active_stamp = None
        if boolean(data.get("peak_hour_active")) and (
            (active_stamp is not None and hour(active_stamp) == start)
            or (active_stamp is None and not v231)
        ):
            declarations.append(
                Peak(
                    start.isoformat(),
                    start,
                    start + HOUR,
                    start - lead,
                    (f"{name}: active",),
                    now,
                )
            )
        if boolean(data.get("high_risk_day")):
            if (
                decision_report
                and decision_report.astimezone(CHICAGO).date() != local.date()
            ):
                continue
            locked = timestamp(data.get("locked_peak_time"))
            if boolean(data.get("prediction_time_locked")) is False:
                locked = None
            predicted = timestamp(data.get("predicted_peak_time"))
            stamp = (
                locked
                if locked and locked.astimezone(CHICAGO).date() == local.date()
                else predicted
            )
            if stamp is None:
                continue
            if v231 and not decision_report:
                report = (report_times or {}).get(name)
                if report is None or report.astimezone(CHICAGO).date() != local.date():
                    continue
                if stamp < now and active_stamp is None:
                    continue
            # PJM Sensor 2.3.1 uses local occurrence times and hour starts.
            ending = not v231 and (
                name in hour_ending or boolean(data.get("hour_ending"))
            )
            locked_used = stamp == locked
            if ending and stamp == hour(stamp):
                stamp -= MINUTE
            start = hour(stamp)
            if start.astimezone(CHICAGO).date() == local.date() and start + HOUR > now:
                declarations.append(
                    Peak(
                        start.isoformat(),
                        start,
                        start + HOUR,
                        start - lead,
                        (f"{name}: {'locked' if locked_used else 'predicted'}",),
                        now,
                    )
                )
    return tuple(declarations)


def merge_peaks(events):
    result = []
    for peak in sorted(events, key=lambda event: event.start):
        if result and result[-1].end >= peak.start:
            first = result.pop()
            peak = replace(
                first,
                end=max(first.end, peak.end),
                sources=tuple(sorted(set(first.sources + peak.sources))),
                declared=min(first.declared, peak.declared),
            )
        result.append(peak)
    return tuple(result)


def refresh_peaks(now, prior, proposed, fresh_sources):
    # Persist billing hours individually so release and freshness are scoped to
    # the source interval even when the display merges adjacent hours.
    result = {}
    for event in prior:
        if event.end > now and (
            now >= event.protect_from
            or any(label.split(":")[0] not in fresh_sources for label in event.sources)
        ):
            result[event.id] = event
    for event in proposed:
        if event.end <= now:
            continue
        key = event.id
        old = result.get(key) or next((item for item in prior if item.id == key), None)
        if old:
            labels = old.sources if key in result else ()
            event = replace(
                event,
                declared=min(old.declared, event.declared),
                sources=tuple(sorted(set(labels + event.sources))),
            )
        if old := result.get(key):
            event = replace(
                old, sources=tuple(sorted(set(old.sources + event.sources)))
            )
        result[key] = event
    return tuple(sorted(result.values(), key=lambda event: event.start))


def usable_peaks(control, now):
    return merge_peaks(
        event
        for event in control.peaks
        if event.end > now and event.id not in control.released
    )


@dataclass
class Conditions:
    open_since: object = None
    closed_since: object = None
    paused: bool = False
    humid_since: object = None
    dry_since: object = None
    humid: bool = False
    mode_since: object = None

    def update(self, snap):
        now = snap.now
        if True in snap.doors:
            self.open_since = self.open_since or now
            self.closed_since = None
            self.paused |= now - self.open_since >= 2 * MINUTE
        elif snap.doors and all(door is False for door in snap.doors):
            self.open_since = None
            self.closed_since = self.closed_since or now
            if now - self.closed_since >= 2 * MINUTE:
                self.paused = False
        else:
            self.open_since = self.closed_since = None
            self.paused = False

        if snap.humidity is not None and snap.humidity > 60:
            self.humid_since = self.humid_since or now
            self.humid |= now - self.humid_since >= 30 * MINUTE
        else:
            self.humid_since = None
        if snap.humidity is not None and snap.humidity < 57:
            self.dry_since = self.dry_since or now
            if now - self.dry_since >= 15 * MINUTE:
                self.humid = False
        else:
            self.dry_since = None


def window(snap, settings, learned=None):
    tier = "extreme" if snap.tier == "extreme" else "normal"
    low, high = settings[f"{tier}_low"], settings[f"{tier}_high"]
    if learned is not None:
        if snap.intended_mode == "heat":
            low = min(high - settings["separation"] - 2, max(low, learned))
        elif snap.intended_mode == "cool":
            high = max(low + settings["separation"] + 2, min(high, learned))
    return low, high


def baseline(snap, settings, bounds, margin=1.0, mode_since=None):
    low, high = bounds
    margin = min(margin, (high - low - settings["separation"]) / 2)
    mode = snap.intended_mode
    actual = snap.thermostat.mode
    dwelling = mode_since is not None and snap.now - mode_since < HOUR
    if mode in ("heat", "cool") and snap.indoor is not None:
        if dwelling and actual in ("heat", "cool"):
            mode = actual
        other = (
            "heat"
            if mode == "cool" and snap.indoor <= low + margin
            else ("cool" if mode == "heat" and snap.indoor >= high - margin else None)
        )
        if other in snap.thermostat.modes and (
            not dwelling or not low < snap.indoor < high
        ):
            mode = other
    if mode == "heat":
        presence = settings.get("presence") or {}
        if presence.get("recovery_enabled") and snap.tier == "normal":
            targets = presence.get("targets", {})
            key = "heat_away" if settings.get("_confirmed_away") else "heat_occupied"
            if (preferred := targets.get(key)) is not None:
                return Demand(mode, min(high, max(low, preferred)))
        return Demand(mode, low + margin)
    if mode == "cool":
        return Demand(mode, high - margin)
    if mode in ("auto", "heat_cool"):
        return Demand(mode, low=low + margin, high=high - margin)
    return Demand("off")


def supervise(snap, control, conditions, settings, bounds, plan):
    if control.mode != "automatic" or not settings.get("ownership_verified"):
        return "Shadow" if control.mode != "disabled" else "Disabled", None
    if control.manual_off:
        return "Manual Off", None
    active = next(
        (peak for peak in snap.peaks if peak.protect_from <= snap.now < peak.end), None
    )
    if active:
        if not settings.get("peak_verified"):
            return "Peak declared · commissioning required", None
        return "Mandatory peak · temperature protection suspended", Demand(
            "off",
            fan="auto",
            reason="peak",
        )
    if snap.indoor is None or snap.thermostat.mode == "unavailable":
        return "Degraded · indoor temperature or thermostat unavailable", None
    upcoming = next((peak for peak in snap.peaks if snap.now < peak.protect_from), None)
    if (
        settings.get("peak_verified")
        and upcoming
        and snap.thermostat.action not in ("heating", "cooling")
    ):
        cycle = settings.get("cycle_minutes", 0)
        if cycle and snap.now + cycle * MINUTE >= upcoming.protect_from:
            return "Peak stop lead · preventing a new HVAC cycle", Demand(
                "off",
                fan="auto",
                reason="peak cycle guard",
            )
    fallback = baseline(snap, settings, bounds, mode_since=conditions.mode_since)
    if conditions.paused and bounds[0] + 1 < snap.indoor < bounds[1] - 1:
        return "Door pause", Demand("off", fan="auto", reason="door")
    if conditions.paused:
        mode = "heat" if snap.indoor <= bounds[0] + 1 else "cool"
        if mode in snap.thermostat.modes:
            target = bounds[0] + 1 if mode == "heat" else bounds[1] - 1
            return "Door open · protective conditioning", Demand(
                mode, target, reason="protection"
            )
        return "Door open · protection unavailable", None
    if snap.hold and snap.now < snap.hold.end:
        return "Manual hold", Demand(
            snap.hold.mode,
            snap.hold.target,
            snap.hold.low,
            snap.hold.high,
            reason="hold",
        )
    actual_mode = snap.thermostat.mode
    if (
        actual_mode in ("heat", "cool")
        and fallback.mode != actual_mode
        and not bounds[0] < snap.indoor < bounds[1]
    ):
        return "Temperature limit · protective mode", replace(
            fallback, reason="protection"
        )
    dwelling = (
        actual_mode in ("heat", "cool")
        and conditions.mode_since is not None
        and snap.now - conditions.mode_since < HOUR
    )
    if (
        plan
        and plan.revision == snap.revision
        and snap.now < plan.valid_until
        and (
            step := next(
                (step for step in plan.steps if step.start <= snap.now < step.end), None
            )
        )
    ):
        first = step.demand
        if (
            first.reason not in ("peak", "manual off")
            and (not dwelling or first.mode == actual_mode)
            and (
                first.reason != "preparation"
                or all(door is False for door in snap.doors)
            )
            and not (
                conditions.humid
                and first.mode == "cool"
                and first.target is not None
                and first.target > bounds[1] - 1
            )
        ):
            return "Current plan", first
    if (
        snap.ready
        and snap.ready.time <= snap.now + 15 * MINUTE
        and snap.ready.mode in snap.thermostat.modes
        and (not dwelling or snap.ready.mode == actual_mode)
    ):
        return "Readiness · bounded thermostat", Demand(
            snap.ready.mode,
            min(bounds[1], max(bounds[0], snap.ready.target)),
            reason="ready by",
        )
    if (
        snap.humid
        and fallback.mode == "cool"
        and snap.indoor > bounds[0] + 2
        and snap.thermostat.target is not None
    ):
        target = max(bounds[0] + 1, min(fallback.target, snap.thermostat.target))
        return "Measured high humidity · limiting cooling coast", replace(
            fallback, target=target
        )
    return "Bounded thermostat protection", fallback


def reconcile_start(control, thermostat):
    if thermostat.mode == "off":
        acknowledged = control.acknowledged
        pending = control.pending
        proven_pending = (
            pending
            and pending.demand.mode == "off"
            and (pending.id in (thermostat.context, thermostat.parent))
        )
        owned = (
            control.owned_pause
            and acknowledged
            and acknowledged.demand.mode == "off"
            and acknowledged.id in (thermostat.context, thermostat.parent)
        ) or proven_pending
        if proven_pending:
            control.owned_pause = pending.demand.reason
        if not owned:
            control.manual_off = True
            control.owned_pause = None
            control.pending = None
    elif thermostat.mode not in ("unavailable", "unknown"):
        if not (
            any(
                cmd
                and cmd.demand.mode == thermostat.mode
                and cmd.id in (thermostat.context, thermostat.parent)
                for cmd in (control.pending, control.acknowledged)
            )
        ):
            control.intended_mode = thermostat.mode
        control.owned_pause = None


def external_change(
    control, old, new, now, settings, *, during_peak=False, during_door=False
):
    if new.mode == "unavailable" or old.mode == "unavailable":
        if new.mode != "unavailable":
            reconcile_start(control, new)
        return
    if new.mode == "off" and (
        new.mode != old.mode
        or new.user
        and new.context != old.context
        and (new.target, new.low, new.high) == (old.target, old.low, old.high)
    ):
        control.manual_off = True
        control.owned_pause = None
        control.hold = None
        return
    if new.mode != "off" and new.mode != old.mode:
        control.intended_mode = new.mode
        control.owned_pause = None
    changed_single = (
        new.target is not None
        and new.target != old.target
        and control.intended_mode in ("heat", "cool")
    )
    changed_range = (
        None not in (new.low, new.high)
        and (new.low, new.high) != (old.low, old.high)
        and control.intended_mode in ("heat_cool", "auto")
    )
    if changed_single or changed_range:
        tag = "peak" if during_peak else "door" if during_door else "learn"
        start = (
            control.hold.started
            if control.hold
            and control.hold.end > now
            and (control.hold.mode == control.intended_mode and control.hold.tag == tag)
            else now
        )
        control.hold = Hold(
            new.target if changed_single else None,
            now + settings["hold_hours"] * HOUR,
            control.intended_mode,
            tag,
            start,
            new.low if changed_range else None,
            new.high if changed_range else None,
        )
