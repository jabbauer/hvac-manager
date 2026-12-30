"""Observed action accounting with explicit coverage and estimated costs."""

from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from itertools import pairwise
from uuid import uuid4

from .const import CHICAGO
from .ecobee import heat_run_on
from .inputs import (
    ECOBEE_REPORTING,
    ECOBEE_STAGE_MISMATCH,
    HOUR,
    MINUTE,
    hour,
    timestamp,
)
from .model import equipment_energy, stage_label
from .rates import (
    CONFLICTING_SUPPLY,
    correction_price,
    electricity_cost,
    select_correction,
)
from .stage_recovery import FullCalls, StageRecovery
from .storage import (
    DETAILED_DAYS,
    HISTORY_DAYS,
    append_observation,
    keep_daily,
    local_cutoff,
    record_observed_span,
)

STAGE_REPORT_GRACE = 5 * MINUTE
RATINGS = ("heat1_kw", "heat1_btuh", "heat2_kw", "heat2_btuh", "ac_kw")
EVENT_MARGIN = 6 * HOUR


@dataclass(frozen=True)
class EventWindow:
    id: str
    start: datetime
    end: datetime
    protect_from: datetime
    sources: tuple

    def rank(self, at):
        if self.start <= at < self.end:
            return 0, 0.0, "peak"
        if self.protect_from <= at < self.start:
            return 1, 0.0, "preparation"
        if at < self.start:
            return 2, (self.start - at).total_seconds(), "preparation"
        return 2, (at - self.end).total_seconds(), "recovery"


def accounting_parts(start, end, events):
    if end <= start:
        return
    windows = {}
    for event in events:
        if event.start - EVENT_MARGIN >= end or event.end + EVENT_MARGIN <= start:
            continue
        key = event.start, event.end
        prior = windows.get(key)
        sources = set(getattr(event, "sources", ()))
        window = EventWindow(event.id, *key, event.protect_from, tuple(sorted(sources)))
        if prior is not None:
            window = EventWindow(
                min(window.id, prior.id),
                *key,
                min(window.protect_from, prior.protect_from),
                tuple(sorted(sources | set(prior.sources))),
            )
        windows[key] = window
    cuts = {start, end}
    for window in windows.values():
        cuts.update(
            cut
            for cut in (
                window.start - EVENT_MARGIN,
                window.protect_from,
                window.start,
                window.end,
                window.end + EVENT_MARGIN,
            )
            if start < cut < end
        )
        # Between a recovery and preparation window, nearest changes at the midpoint.
        for other in windows.values():
            if window.end < other.start:
                mid = window.end + (other.start - window.end) / 2
                if start < mid < end:
                    cuts.add(mid)
    stamp = hour(start) + HOUR
    while stamp < end:
        cuts.add(stamp)
        stamp += HOUR
    for left, right in pairwise(sorted(cuts)):
        probe = left + (right - left) / 2
        ranked = []
        for window in windows.values():
            if window.start - EVENT_MARGIN <= probe < window.end + EVENT_MARGIN:
                priority, distance, phase = window.rank(probe)
                ranked.append(
                    (priority, distance, window.start, window.id, phase, window.sources)
                )
        attribution = None
        if ranked:
            _, _, _, event_id, phase, sources = min(ranked)
            attribution = {"id": event_id, "phase": phase, "sources": sources}
        yield left, right, attribution


def event_bucket(summary, event, stamp):
    phase = summary["events"].setdefault(event["id"], {}).setdefault(event["phase"], {})
    phase["sources"] = sorted(
        set(phase.get("sources", ())) | set(event.get("sources", ()))
    )
    return phase.setdefault("hours", {}).setdefault(stamp, {})


def accumulate(bucket, kwh, therms, gas_rate, minutes, unknown_electric_minutes):
    bucket["kwh"] = bucket.get("kwh", 0.0) + (kwh or 0.0)
    bucket["therms"] = bucket.get("therms", 0.0) + (therms or 0.0)
    bucket["unknown_electric_minutes"] = bucket.get("unknown_electric_minutes", 0.0) + (
        unknown_electric_minutes
    )
    bucket["unknown_gas_minutes"] = bucket.get("unknown_gas_minutes", 0.0) + (
        minutes if therms is None else 0.0
    )
    if therms is not None:
        key = "unpriced_therms" if gas_rate is None else "priced_therms"
        bucket[key] = bucket.get(key, 0.0) + therms
        charge = electricity_cost(therms, gas_rate)
        if charge is not None:
            bucket["gas"] = bucket.get("gas", 0.0) + charge


def coverage():
    return {
        "known_energy": 0.0,
        "priced_energy": 0.0,
        "unpriced_energy": 0.0,
        "known_cost": 0.0,
        "unknown_minutes": 0.0,
        "legacy_incomplete": False,
    }


def add_coverage(electric, gas, bucket, rate):
    kwh, therms = bucket.get("kwh", 0.0), bucket.get("therms", 0.0)
    electric["known_energy"] += kwh
    gas["known_energy"] += therms
    electric["unknown_minutes"] += bucket.get("unknown_electric_minutes", 0.0)
    gas["unknown_minutes"] += bucket.get("unknown_gas_minutes", 0.0)
    electric["legacy_incomplete"] |= bucket.get("unknown_electric", False)
    gas["legacy_incomplete"] |= bucket.get("unknown_gas", False)
    if rate is None:
        electric["unpriced_energy"] += kwh
    else:
        electric["priced_energy"] += kwh
        electric["known_cost"] += kwh * rate
    unpriced = bucket.get("unpriced_therms", 0.0)
    gas["unpriced_energy"] += unpriced
    gas["priced_energy"] += therms - unpriced
    gas["known_cost"] += bucket.get("gas", 0.0)


def energy_complete(row):
    return not (row["unknown_minutes"] or row["legacy_incomplete"])


def cost_complete(row):
    return energy_complete(row) and not row["unpriced_energy"]


class Metrics:
    def __init__(self, data):
        self.data = data
        self.stage_recovery = StageRecovery(data)
        self.full_calls = FullCalls(data)
        self.previous = None
        self.action_since = None
        self.last_cooling_end = None
        self.sample_at = None
        self.sample_window = None
        self.duty = {}
        self.invalid = False
        self.slow = None
        self.tail_until = None
        self.tail_power = None
        self.heating_start = None
        self.call_id = None
        self.call_source = None
        self.pending_heating = data.get("pending_heating", [])
        self.accounted_through = timestamp(data.get("accounted_through"))
        # Older snapshots recorded only the ends of unresolved intervals.
        for record in self.pending_heating:
            end = datetime.fromisoformat(record["end"])
            if self.accounted_through is None or end > self.accounted_through:
                self.advance_boundary(end)
        self.finish_heating_start()

    def advance_boundary(self, now):
        self.accounted_through = now
        self.data["accounted_through"] = now.isoformat()

    def finish_heating_start(self, stage=None):
        """Record buffered runtime once, using only eligible stage-one evidence."""
        for record in self.pending_heating:
            self.apply_interval(record, stage, estimated=stage == 1)
        self.pending_heating.clear()
        self.heating_start = None
        self.call_id = self.call_source = None

    def observe(
        self,
        snap,
        settings,
        prices,
        gas,
        plan,
        events,
        bounds,
        *,
        capture_shadow=False,
        outdoor_fresh=True,
    ):
        prev = self.previous
        now = snap.now.astimezone(UTC)
        previous_at = prev.now.astimezone(UTC) if prev is not None else None
        boundary = self.accounted_through
        if previous_at is not None and now < previous_at:
            self.finish_heating_start()
            self.full_calls.finish()
            self.tail_until = None
            self.invalid = True
            return
        self.previous = snap
        if boundary is None or now >= boundary:
            self.stage_recovery.observe(snap)
        if capture_shadow and (boundary is None or now >= boundary):
            gap = (now - previous_at) / MINUTE if previous_at is not None else 0.0
            slow = (
                self.slow + gap / 180 * (prev.indoor - self.slow)
                if prev is not None
                and self.slow is not None
                and prev.indoor is not None
                and 0 <= gap <= 2
                else snap.indoor
            )
            self.full_calls.observe(
                snap,
                slow,
                settings.get("stage_source"),
                "/".join(
                    str(settings.get(key, ""))
                    for key in ("thermostat", "indoor", "humidity")
                ),
                outdoor_fresh,
            )
        elif not capture_shadow:
            self.full_calls.finish()
            self.full_calls.previous = None
        if prev is None or self.action_since is None:
            if boundary is not None and now > boundary:
                self.mark_gap(boundary, now, events)
            if boundary is None or now > boundary:
                self.advance_boundary(now)
            self.action_since = now
            self.sample_at = now
            self.sample_window = now
            self.slow = snap.indoor
            return
        if boundary is not None and now <= boundary and previous_at < boundary:
            # A replayed sample can bound the next fresh interval, but cannot
            # start a call or contribute runtime on the covered side.
            self.action_since = self.sample_at = self.sample_window = now
            self.slow = snap.indoor
            return
        observed_minutes = (now - previous_at) / MINUTE
        if boundary is not None and previous_at < boundary:
            prev = replace(prev, now=boundary)
            self.action_since = self.sample_at = self.sample_window = boundary
        if prev.thermostat.action != snap.thermostat.action:
            action_since, self.action_since = self.action_since, now
        else:
            action_since = self.action_since
        action = prev.thermostat.action
        if action == "cooling" and snap.thermostat.action != "cooling":
            self.last_cooling_end = now
        target = prev.thermostat.target or prev.thermostat.low
        if action == "heating":
            delta = (
                max(0.0, target - prev.indoor)
                if target is not None and prev.indoor is not None
                else 0.0
            )
            label, stage = stage_label(
                delta, (prev.now.astimezone(UTC) - action_since) / MINUTE, settings
            )
            # Keep the thermal model's call-size buckets independent of reported stage.
            if settings.get("stage_source"):
                stage = prev.thermostat.heating_stage
        else:
            label = stage = None
        dt_minutes = (now - prev.now.astimezone(UTC)) / MINUTE
        if self.slow is not None and prev.indoor is not None and 0 <= dt_minutes <= 2:
            self.slow += dt_minutes / 180 * (prev.indoor - self.slow)
        else:
            self.slow = snap.indoor
        valid_interval = 0 <= observed_minutes <= 2 and action in (
            "idle",
            "off",
            "heating",
            "cooling",
            "fan",
        )
        heating = snap.thermostat.action == "heating"
        next_stage = snap.thermostat.heating_stage
        next_stage_quality = snap.quality.get("Heating stage")
        defer_heating = (
            self.heating_start is not None
            and settings.get("stage_source") == self.call_source
            and valid_interval
            and action == "heating"
            and heating
            and now - self.heating_start <= STAGE_REPORT_GRACE
            and (
                (next_stage == 1 and next_stage_quality == "Ecobee stage 1")
                or (next_stage is None and next_stage_quality == ECOBEE_STAGE_MISMATCH)
            )
        )
        if self.heating_start is not None and not defer_heating:
            self.finish_heating_start()
        if not valid_interval:
            self.invalid = True
            self.tail_until = None
            self.mark_gap(prev.now.astimezone(UTC), now, events)
        else:
            key = (
                "cool"
                if action == "cooling"
                else (
                    "large"
                    if label and label.startswith("large")
                    else "small"
                    if label
                    else action
                )
            )
            if stage == 2:
                self.duty["stage2_seen"] = 1
            self.duty[key] = self.duty.get(key, 0.0) + dt_minutes
            if defer_heating:
                self.tail_until = None
                self.data["pending_heating"] = self.pending_heating
                self.pending_heating.extend(
                    self.intervals(
                        prev, now, action, settings, prices, gas, events, bounds
                    )
                )
                if next_stage == 1:
                    self.finish_heating_start(stage=1)
            else:
                self.integrate(
                    prev, now, action, stage, settings, prices, gas, events, bounds
                )
            if action == "heating" and not heating:
                self.tail_until = now + heat_run_on(settings) * MINUTE
                self.tail_power = settings.get(f"heat{stage}_kw")
            if (
                settings.get("stage_source")
                and action in ("idle", "off", "fan")
                and heating
                and next_stage is None
                and prev.quality.get("Heating stage") == ECOBEE_REPORTING
                and next_stage_quality == ECOBEE_STAGE_MISMATCH
            ):
                self.heating_start = now
                self.call_id = uuid4().hex
                self.call_source = settings["stage_source"]
        if boundary is None or now > boundary:
            self.advance_boundary(now)
        self.invalid |= any(door is not False for door in prev.doors) or (
            prev.indoor is None or prev.outdoor is None
        )
        if now - self.sample_at >= 5 * MINUTE:
            self.sample_at = now
            dt = (now - self.sample_window) / MINUTE
            observation = {
                "time": now.timestamp(),
                "air": snap.indoor,
                "rh": snap.humidity,
                "outdoor": snap.outdoor,
                "outdoor_rh": snap.outdoor_rh,
                "action": snap.thermostat.action,
                "target": snap.thermostat.target,
                "mode": snap.thermostat.mode,
                "valid": not self.invalid
                and snap.indoor is not None
                and snap.outdoor is not None
                and dt <= 6,
                "source": f"{settings['thermostat']}/{settings['indoor']}/{settings['humidity']}",
                "stage2_seen": bool(self.duty.get("stage2_seen")),
                "small": self.duty.get("small", 0.0) / dt,
                "large": self.duty.get("large", 0.0) / dt,
                "cool": self.duty.get("cool", 0.0) / dt,
                "weather": snap.forecasts[0].condition if snap.forecasts else None,
            }
            if plan and (step := next((s for s in plan.steps if s.end >= now), None)):
                if step.temperature is not None and snap.indoor is not None:
                    observation["prediction_error"] = snap.indoor - step.temperature
            append_observation(self.data, observation)
            self.invalid, self.duty, self.sample_window = False, {}, now

    def intervals(self, prev, end, action, settings, prices, gas, events, bounds):
        ratings = {key: settings.get(key) for key in RATINGS}
        for start, stop, event in accounting_parts(
            prev.now.astimezone(UTC), end, events
        ):
            billing_hour = hour(start)
            day = start.astimezone(CHICAGO).date()
            yield {
                "call_id": self.call_id,
                "start": start.isoformat(),
                "end": stop.isoformat(),
                "action": action,
                "stage_quality": prev.quality.get("Heating stage"),
                "selected_stage_source": bool(settings.get("stage_source")),
                "ratings": ratings,
                "day": day.isoformat(),
                "hour": billing_hour.isoformat(),
                "supply_correction": prices.supply_components.get(billing_hour),
                "running": (
                    prices.realtime
                    if billing_hour == prices.running_hour
                    else historical[0]
                    if (historical := prices.history.get(billing_hour))
                    and "day-ahead" not in historical[1]
                    and not historical[1].startswith("finalized supply")
                    else None
                ),
                "gas_rate": float(rate) if (rate := gas(start)) is not None else None,
                "event": event,
                "indoor": prev.indoor,
                "humidity": prev.humidity,
                "bounds": list(bounds),
            }

    def mark_gap(self, start, end, events):
        start = max(start, end - 30 * 24 * HOUR)
        for start, stop, event in accounting_parts(start, end, events):
            day = start.astimezone(CHICAGO).date()
            key = day.isoformat()
            summary = self.data.get("summaries", {}).get(
                key, {"minutes": {}, "stages": {}, "hours": {}, "events": {}}
            )
            summary["unobserved_minutes"] = (
                summary.get("unobserved_minutes", 0.0) + (stop - start) / MINUTE
            )
            self.data.setdefault("summaries", {})[key] = summary
            if event:
                minutes = (stop - start) / MINUTE
                accumulate(
                    event_bucket(summary, event, hour(start).isoformat()),
                    None,
                    None,
                    None,
                    minutes,
                    minutes,
                )

    def integrate(
        self, prev, end, action, stage, settings, prices, gas, events, bounds
    ):
        if action == "heating":
            self.tail_until = None
        for record in self.intervals(
            prev, end, action, settings, prices, gas, events, bounds
        ):
            tail = 0.0
            if self.tail_until is not None:
                start = datetime.fromisoformat(record["start"])
                stop = datetime.fromisoformat(record["end"])
                tail = max(0.0, (min(stop, self.tail_until) - start) / MINUTE)
                if stop >= self.tail_until:
                    self.tail_until = None
            self.apply_interval(record, stage, tail=tail)

    def apply_interval(self, record, stage, *, estimated=False, tail=0.0):
        minutes = (
            datetime.fromisoformat(record["end"])
            - datetime.fromisoformat(record["start"])
        ) / MINUTE
        action = record["action"]
        day = record["day"]
        summary = self.data.get("summaries", {}).get(
            day, {"minutes": {}, "stages": {}, "hours": {}, "events": {}}
        )
        self.data.setdefault("summaries", {})[day] = summary
        record_observed_span(self.data, day, record["start"], record["end"])
        summary["minutes"][action] = summary["minutes"].get(action, 0.0) + minutes
        if action == "heating":
            label = str(stage) if stage is not None else "unknown"
            summary["stages"][label] = summary["stages"].get(label, 0.0) + minutes
            if estimated:
                summary["estimated_stage1_minutes"] = (
                    summary.get("estimated_stage1_minutes", 0.0) + minutes
                )
            elif stage is not None and not record.get("selected_stage_source"):
                inferred = summary.setdefault("inferred_stage_minutes", {})
                inferred[label] = inferred.get(label, 0.0) + minutes
        kwh, therms = equipment_energy(action, minutes / 60, stage, record["ratings"])
        unknown_electric = (
            minutes
            if kwh is None
            else (max(0.0, minutes - tail) if action == "fan" else 0.0)
        )
        if tail:
            if self.tail_power is None:
                unknown_electric = minutes if action == "fan" or kwh is None else tail
            else:
                summary["assumed_blower_power_minutes"] = (
                    summary.get("assumed_blower_power_minutes", 0.0) + tail
                )
                kwh = (kwh or 0.0) + self.tail_power * tail / 60
        when = record["hour"]
        bucket = summary["hours"].setdefault(when, {"running": None})
        if record["running"] is not None:
            bucket["running"] = record["running"]
        if (correction := record.get("supply_correction")) is not None:
            bucket.setdefault("supply_correction", dict(correction))
        accumulate(bucket, kwh, therms, record["gas_rate"], minutes, unknown_electric)

        low, high = record["bounds"]
        indoor, humidity = record["indoor"], record["humidity"]
        event = record["event"]
        if indoor is not None:
            exposure = max(0.0, low - indoor, indoor - high) * minutes
            summary["temperature_degree_minutes"] = (
                summary.get("temperature_degree_minutes", 0.0) + exposure
            )
            if event and event["phase"] == "peak":
                summary["peak_degree_minutes"] = (
                    summary.get("peak_degree_minutes", 0.0) + exposure
                )
        if humidity is not None:
            summary["humid_minutes"] = summary.get("humid_minutes", 0.0) + (
                minutes if humidity > 60 else 0.0
            )
        if event:
            event_hour = event_bucket(summary, event, when)
            accumulate(
                event_hour, kwh, therms, record["gas_rate"], minutes, unknown_electric
            )

    def preserve_supply_correction(self, start, components):
        day = start.astimezone(CHICAGO).date().isoformat()
        summary = self.data.get("summaries", {}).get(day, {})
        key = start.isoformat()
        if (bucket := summary.get("hours", {}).get(key)) is not None:
            bucket["supply_correction"] = select_correction(
                bucket.get("supply_correction"), components
            )
        for pending in self.pending_heating:
            if pending["hour"] == key:
                pending["supply_correction"] = select_correction(
                    pending.get("supply_correction"), components
                )

    def reconcile_supply_corrections(self, prices):
        for summary in self.data.get("summaries", {}).values():
            for key, bucket in summary.get("hours", {}).items():
                if (stamp := timestamp(key)) is None:
                    continue
                correction = select_correction(
                    prices.supply_components.get(stamp), bucket.get("supply_correction")
                )
                if correction is not None:
                    prices.set_correction(stamp, correction)
                    bucket["supply_correction"] = correction

    def totals(self, now, prices):
        day = now.astimezone(CHICAGO).date().isoformat()
        if day not in self.data.get("summaries", {}):
            compact = self.data.get("daily", {}).get(day)
            if compact is not None:
                return compact
        summary = self.data.get("summaries", {}).get(day, {})
        pending = 0.0
        pending_events = {"events": {}}
        for record in self.pending_heating:
            if record["day"] != day:
                continue
            minutes = (
                datetime.fromisoformat(record["end"])
                - datetime.fromisoformat(record["start"])
            ) / MINUTE
            pending += minutes
            if event := record["event"]:
                accumulate(
                    event_bucket(pending_events, event, record["hour"]),
                    None,
                    None,
                    None,
                    minutes,
                    minutes,
                )
        if not summary and not pending:
            return {"quality": "No observed action coverage yet"}

        hours = summary.get("hours", {})

        def rate(key):
            stamp = datetime.fromisoformat(key)
            observed = prices.history.get(stamp)
            bucket = hours.get(key, {})
            correction = select_correction(
                prices.supply_components.get(stamp), bucket.get("supply_correction")
            )
            if correction is not None:
                return correction_price(correction)
            if observed and observed[1].startswith("finalized supply"):
                return observed
            if observed and "day-ahead" not in observed[1]:
                return observed
            if stamp == prices.running_hour and prices.realtime is not None:
                return prices.realtime, "running provisional"
            value = bucket.get("running")
            if value is not None:
                return value, "observed provisional"
            return None, "missing"

        electric, gas = coverage(), coverage()
        rate_hours = {}
        for key, bucket in hours.items():
            value, source = rate(key)
            add_coverage(electric, gas, bucket, value)
            rate_hours[key] = {"rate": value, "source": source}
            if (
                original := select_correction(
                    prices.supply_components.get(datetime.fromisoformat(key)),
                    bucket.get("supply_correction"),
                )
            ) is not None:
                rate_hours[key]["supply_correction"] = dict(original)
        for row in (electric, gas):
            row["unknown_minutes"] += pending + summary.get("unobserved_minutes", 0.0)

        actual = {
            key: value
            for key, value in summary.items()
            if key not in ("hours", "events")
        }
        if pending:
            for section, key in (("minutes", "heating"), ("stages", "unknown")):
                actual[section] = dict(actual.get(section, {}))
                actual[section][key] = actual[section].get(key, 0.0) + pending

        events, event_coverage, event_sources = {}, {}, {}
        for event, phases in summary.get("events", {}).items():
            for phase, row in phases.items():
                e, g = coverage(), coverage()
                e["legacy_incomplete"] = row.get("unknown", False)
                g["known_cost"] = row.get("gas", 0.0)
                for key, value in row.get("kwh_hours", {}).items():
                    add_coverage(e, g, {"kwh": value}, rate(key)[0])
                for key, bucket in row.get("hours", {}).items():
                    add_coverage(e, g, bucket, rate(key)[0])
                event_coverage.setdefault(event, {})[phase] = {"electric": e, "gas": g}
                event_sources.setdefault(event, {})[phase] = row.get("sources", [])
        for event, phases in pending_events["events"].items():
            for phase, row in phases.items():
                fuels = event_coverage.setdefault(event, {}).setdefault(
                    phase, {"electric": coverage(), "gas": coverage()}
                )
                for bucket in row["hours"].values():
                    add_coverage(fuels["electric"], fuels["gas"], bucket, None)
                sources = event_sources.setdefault(event, {})
                sources[phase] = sorted(
                    set(sources.get(phase, ())) | set(row["sources"])
                )
        for event, phases in event_coverage.items():
            events[event] = {
                phase: sum(row["known_cost"] for row in fuels.values())
                if all(cost_complete(row) for row in fuels.values())
                else None
                for phase, fuels in phases.items()
            }

        incomplete = not (cost_complete(electric) and cost_complete(gas))
        billed_hours = [key for key, bucket in hours.items() if bucket.get("kwh")]
        finalized = bool(billed_hours) and all(
            rate_hours[key]["source"].startswith("finalized supply")
            for key in billed_hours
        )
        partial_cost = electric["known_cost"] + gas["known_cost"]
        known_electric = electric["known_cost"] if electric["priced_energy"] else None
        known_gas = gas["known_cost"] if gas["priced_energy"] else None
        return {
            **actual,
            "events": events,
            "event_coverage": event_coverage,
            "event_sources": event_sources,
            "coverage": {"electric": electric, "gas": gas},
            "electricity_hours": rate_hours,
            "electric": electric["known_cost"] if cost_complete(electric) else None,
            "gas": gas["known_cost"] if cost_complete(gas) else None,
            "kwh": electric["known_energy"] if energy_complete(electric) else None,
            "therms": gas["known_energy"] if energy_complete(gas) else None,
            "cost": None if incomplete else partial_cost,
            "known": {
                "kwh": electric["known_energy"] or None,
                "therms": gas["known_energy"] or None,
                "electric": known_electric,
                "gas": known_gas,
                "cost": partial_cost
                if known_electric is not None or known_gas is not None
                else None,
            },
            "status": "incomplete"
            if incomplete
            else "finalized-supply"
            if finalized
            else "provisional",
            "quality": "Waiting for ecobee to report the heating stage"
            if pending
            else "Incomplete estimates · conflicting electricity supply revisions"
            if incomplete
            and any(
                item["source"] == CONFLICTING_SUPPLY for item in rate_hours.values()
            )
            else "Incomplete estimates"
            if incomplete
            else "Estimated use at configured rates · finalized electricity supply"
            if finalized
            else "Estimated use at configured rates · provisional",
        }

    def compact_history(self, now, prices):
        self.full_calls.prune(now)
        detail_cutoff = local_cutoff(now, DETAILED_DAYS)
        history_cutoff = max(
            local_cutoff(now, HISTORY_DAYS), self.data.get("retained_from", "")
        )
        self.data["retained_from"] = history_cutoff
        daily = self.data.setdefault("daily", {})
        summaries = self.data.setdefault("summaries", {})
        for day in sorted(summaries):
            if day >= detail_cutoff:
                break
            if day >= history_cutoff:
                at = datetime.fromisoformat(day).replace(hour=12, tzinfo=CHICAGO)
                frozen = self.totals(at, prices)
                states, revisions = {}, {}
                for stamp, row in frozen.pop("electricity_hours", {}).items():
                    source = row["source"]
                    states[source] = states.get(source, 0) + 1
                    if "supply_correction" in row:
                        revisions[stamp] = row["supply_correction"]
                frozen["rate_status_hours"] = states
                frozen["rate_revisions"] = revisions
                frozen["compacted"] = True
                daily[day] = frozen
            del summaries[day]
        for section in (daily, self.data.get("observed_spans", {})):
            for day in tuple(section):
                if day < history_cutoff:
                    del section[day]

    def archive(self, now, forecasts, plan):
        day = now.astimezone(CHICAGO).date().isoformat()
        keep_daily(
            self.data,
            "snapshots",
            day,
            {
                "forecast": [asdict(slot) for slot in forecasts],
                "plan": asdict(plan),
            },
            7,
        )
