"""Observed action accounting with explicit coverage and estimated costs."""

from dataclasses import asdict
from datetime import datetime

from .const import CHICAGO
from .inputs import HOUR, MINUTE, hour
from .model import equipment_energy, stage_label
from .rates import electricity_cost
from .stage_recovery import StageRecovery
from .storage import append_observation, keep_daily


class Metrics:
    def __init__(self, data):
        self.data = data
        self.stage_recovery = StageRecovery(data)
        self.previous = None
        self.action_since = None
        self.sample_at = None
        self.sample_window = None
        self.duty = {}
        self.invalid = False
        self.slow = None
        self.tail_minutes = 0.0
        self.tail_stage = None

    def observe(self, snap, settings, prices, gas, plan, events, bounds):
        self.stage_recovery.observe(snap)
        prev = self.previous
        self.previous = snap
        now = snap.now
        if prev is None or self.action_since is None:
            self.action_since = now
            self.sample_at = now
            self.sample_window = now
            self.slow = snap.indoor
            return
        if prev.thermostat.action != snap.thermostat.action:
            action_since, self.action_since = self.action_since, now
        else:
            action_since = self.action_since
        action = prev.thermostat.action
        target = prev.thermostat.target or prev.thermostat.low
        if action == "heating":
            delta = (
                max(0.0, target - prev.indoor)
                if target is not None and prev.indoor is not None
                else 0.0
            )
            label, stage = stage_label(
                delta, (prev.now - action_since) / MINUTE, settings
            )
            # Keep the thermal model's call-size buckets independent of reported stage.
            if settings.get("stage_source"):
                stage = prev.thermostat.heating_stage
        else:
            label = stage = None
        dt_minutes = (now - prev.now) / MINUTE
        if self.slow is not None and prev.indoor is not None and 0 <= dt_minutes <= 2:
            self.slow += dt_minutes / 180 * (prev.indoor - self.slow)
        else:
            self.slow = snap.indoor
        if not 0 <= dt_minutes <= 2 or action not in (
            "idle",
            "off",
            "heating",
            "cooling",
            "fan",
        ):
            self.invalid = True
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
            self.duty[key] = self.duty.get(key, 0.0) + dt_minutes
            self.integrate(
                prev, now, action, stage, settings, prices, gas, events, bounds
            )
            if action == "heating" and snap.thermostat.action != "heating":
                self.tail_minutes = settings.get("run_on_minutes", 0.0)
                self.tail_stage = stage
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

    def integrate(
        self, prev, end, action, stage, settings, prices, gas, events, bounds
    ):
        start = prev.now
        while start < end:
            stop = min(end, hour(start) + HOUR)
            minutes = (stop - start) / MINUTE
            day = start.astimezone(CHICAGO).date().isoformat()
            summaries = self.data.get("summaries", {})
            summary = summaries.get(
                day, {"minutes": {}, "stages": {}, "hours": {}, "events": {}}
            )
            keep_daily(self.data, "summaries", day, summary, 30)
            summary["minutes"][action] = summary["minutes"].get(action, 0.0) + minutes
            if action == "heating":
                label = str(stage) if stage is not None else "unknown"
                summary["stages"][label] = summary["stages"].get(label, 0.0) + minutes
            kwh, therms = equipment_energy(action, minutes / 60, stage, settings)
            covered_fan = False
            if action == "heating":
                self.tail_minutes = 0.0
            elif self.tail_minutes:
                tail = min(self.tail_minutes, minutes)
                self.tail_minutes -= tail
                fan_kwh, _ = equipment_energy(
                    "heating", 0.0, self.tail_stage, settings, tail / 60
                )
                kwh = kwh + fan_kwh if None not in (kwh, fan_kwh) else None
                covered_fan = tail >= minutes
            rate = gas(start)
            when = hour(start).isoformat()
            bucket = summary["hours"].setdefault(
                when,
                {
                    "kwh": 0.0,
                    "therms": 0.0,
                    "gas": 0.0,
                    "unknown_electric": False,
                    "unknown_gas": False,
                    "running": None,
                },
            )
            if kwh is None or action == "fan" and not covered_fan:
                bucket["unknown_electric"] = True
            else:
                bucket["kwh"] += kwh
            if therms is None or (therms and rate is None):
                bucket["unknown_gas"] = True
            else:
                bucket["therms"] += therms
                bucket["gas"] += therms * rate if therms else 0.0
            if hour(start) == prices.running_hour and prices.realtime is not None:
                bucket["running"] = prices.realtime
            low, high = bounds
            event = next(
                (p for p in events if p.start - 6 * HOUR <= start < p.end + 6 * HOUR),
                None,
            )
            if prev.indoor is not None:
                exposure = max(0.0, low - prev.indoor, prev.indoor - high) * minutes
                summary["temperature_degree_minutes"] = (
                    summary.get("temperature_degree_minutes", 0.0) + exposure
                )
                if event and event.start <= start < event.end:
                    summary["peak_degree_minutes"] = (
                        summary.get("peak_degree_minutes", 0.0) + exposure
                    )
            if prev.humidity is not None:
                summary.setdefault("humid_minutes", 0.0)
                if prev.humidity > 60:
                    summary["humid_minutes"] += minutes
            if event:
                phase = (
                    "preparation"
                    if start < event.start
                    else "peak"
                    if start < event.end
                    else "recovery"
                )
                total = (
                    summary["events"]
                    .setdefault(event.id, {})
                    .setdefault(
                        phase,
                        {
                            "gas": 0.0,
                            "kwh_hours": {},
                            "unknown": False,
                        },
                    )
                )
                total["unknown"] |= (
                    kwh is None or therms is None or bool(therms and rate is None)
                )
                if kwh is not None:
                    total["kwh_hours"][when] = total["kwh_hours"].get(when, 0.0) + kwh
                if therms and rate is not None:
                    total["gas"] += therms * rate
            start = stop

    def totals(self, now, prices):
        day = now.astimezone(CHICAGO).date().isoformat()
        summary = self.data.get("summaries", {}).get(day)
        if not summary:
            return {"quality": "No observed action coverage yet"}

        def rate(key):
            stamp = datetime.fromisoformat(key)
            observed = prices.history.get(stamp)
            return (
                observed[0]
                if observed and "day-ahead" not in observed[1]
                else (
                    prices.realtime
                    if stamp == prices.running_hour
                    else summary["hours"][key]["running"]
                )
            )

        electric = gas = kwh = therms = 0.0
        unknown_electric = unknown_gas = False
        electricity_priced = False
        for key, bucket in summary["hours"].items():
            gas += bucket["gas"]
            therms += bucket["therms"]
            kwh += bucket["kwh"]
            amount = electricity_cost(bucket["kwh"], rate(key))
            unknown_electric |= bucket["unknown_electric"] or amount is None
            electricity_priced |= bool(bucket["kwh"]) and amount is not None
            unknown_gas |= bucket["unknown_gas"]
            electric += amount or 0.0
        actual = {
            key: value
            for key, value in summary.items()
            if key not in ("hours", "events")
        }
        events = {}
        for event, phases in summary["events"].items():
            events[event] = {}
            for phase, row in phases.items():
                charges = [
                    electricity_cost(value, rate(key))
                    for key, value in row["kwh_hours"].items()
                ]
                events[event][phase] = (
                    None
                    if row["unknown"] or None in charges
                    else (row["gas"] + sum(charges))
                )
        return {
            **actual,
            "events": events,
            "electric": None if unknown_electric else electric,
            "gas": None if unknown_gas else gas,
            "kwh": None
            if any(row["unknown_electric"] for row in summary["hours"].values())
            else kwh,
            "therms": None if unknown_gas else therms,
            "cost": None if unknown_electric or unknown_gas else gas + electric,
            "known": {
                "kwh": kwh if kwh else None,
                "therms": therms if therms else None,
                "electric": electric if electricity_priced else None,
                "gas": gas if therms else None,
                "cost": electric + gas if electricity_priced or therms else None,
            },
            "quality": "Incomplete estimates"
            if unknown_electric or unknown_gas
            else "Estimated use · provisional combined electricity and estimated state gas tax",
        }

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
