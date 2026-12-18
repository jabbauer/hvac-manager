"""Measure observed room warming during verified furnace stages."""

from datetime import timedelta
from statistics import median

from .inputs import HOUR, MINUTE

WARMUP = 7 * MINUTE
MIN_WINDOW = 10 * MINUTE
MAX_GAP = 2 * MINUTE
RETENTION = 30 * 24 * HOUR
CALL_RETENTION = 90 * 24 * HOUR
CALL_LIMIT = 2000
POST_CALL = 15 * MINUTE
MAX_CALL_POINTS = 900
POINT_FIELDS = ("action", "stage", "stage_quality", "target", "doors", "valid")


class FullCalls:
    """Keep heating calls separate from the displayed stage-window summary."""

    def __init__(self, history):
        self.history = history
        self.previous = None
        self.call = None
        self.pruned_day = None
        self.overflow = False

    def prune(self, now):
        if self.pruned_day == now.date():
            return
        self.pruned_day = now.date()
        if "stage_calls" in self.history:
            cutoff = (now - CALL_RETENTION).timestamp()
            self.history["stage_calls"] = [
                call for call in self.history["stage_calls"] if call["start"] >= cutoff
            ][-CALL_LIMIT:]

    def finish(self, complete=False):
        if (call := self.call) is None:
            return
        self.call = None
        call["complete"] = bool(
            complete
            and call["bounded_start"]
            and call["end"] is not None
            and not call.get("gap")
        )
        if call["end"] is None:
            call["end"] = call["points"][-1]["at"]
        minutes = max(0.0, (call["end"] - call["start"]) / 60)
        call["short"] = minutes < (WARMUP + MIN_WINDOW) / MINUTE
        stage_hours = {str(stage): 0.0 for stage in (1, 2)}
        transitions = []
        for left, right in zip(call["points"], call["points"][1:]):
            duration = min(call["end"], right["at"]) - left["at"]
            if duration <= 0 or duration > MAX_GAP.total_seconds():
                continue
            stage = verified_stage(left)
            if (
                stage is not None
                and stage == verified_stage(right)
                and left["valid"]
                and right["valid"]
            ):
                stage_hours[str(left["stage"])] += duration / 3600
            if left["stage"] != right["stage"] and right["at"] < call["end"]:
                transitions.append([right["at"], left["stage"], right["stage"]])
        call["verified_fractions"] = {
            stage: hours * 60 / minutes if minutes else 0.0
            for stage, hours in stage_hours.items()
        }
        call["transitions"] = transitions
        stored = self.history.setdefault("stage_calls", [])
        if not stored or call["start"] > stored[-1]["start"]:
            stored.append(call)
            del stored[:-CALL_LIMIT]

    def observe(self, snap, slow, source, sample_source, outdoor_fresh=True):
        self.prune(snap.now)
        heating = snap.thermostat.action == "heating"
        stage_quality = snap.quality.get("Heating stage")
        at = snap.now.timestamp()
        gap = at - self.previous[0] if self.previous is not None else 0.0
        previous_action = self.previous[1] if self.previous else None
        if gap < 0 or (self.call and self.call["source"] != source):
            self.finish()
        if self.call and gap > MAX_GAP.total_seconds():
            self.call["gap"] = True
        if (
            self.call
            and self.call["end"] is not None
            and (
                heating
                or snap.thermostat.action == "cooling"
                or at > self.call["end"] + POST_CALL.total_seconds()
            )
        ):
            self.finish(complete=True)
        if not heating:
            self.overflow = False
        if source and heating and self.call is None and not self.overflow:
            self.call = {
                "id": snap.now.isoformat(),
                "source": source,
                "sample_source": sample_source,
                "start": at,
                "end": None,
                "bounded_start": (
                    previous_action in ("idle", "off", "fan", "cooling")
                    and 0 <= gap <= MAX_GAP.total_seconds()
                ),
                "points": [],
            }
        self.previous = at, snap.thermostat.action
        if self.call is None:
            return
        point = {
            "at": at,
            "air": snap.indoor,
            "slow": slow if slow is not None else snap.indoor,
            "outdoor": snap.outdoor,
            "rh": snap.humidity,
            "outdoor_rh": snap.outdoor_rh,
            "doors": list(snap.doors),
            "indoor_quality": snap.quality.get("indoor"),
            "weather_quality": "fresh selected observation"
            if outdoor_fresh
            else "selected observation unavailable or stale",
            "stage_quality": stage_quality,
            "action": snap.thermostat.action,
            "stage": snap.thermostat.heating_stage,
            "target": snap.thermostat.low
            if snap.thermostat.mode in ("auto", "heat_cool")
            else snap.thermostat.target,
            "valid": snap.indoor is not None
            and snap.outdoor is not None
            and snap.quality.get("indoor", "fresh") == "fresh"
            and outdoor_fresh
            and all(door is False for door in snap.doors),
        }
        points = self.call["points"]
        if not heating and self.call["end"] is None:
            self.call["end"] = at
        if points and points[-1]["at"] == at:
            points[-1] = point
        elif (
            not points
            or at - points[-1]["at"] >= 55
            or any(point[field] != points[-1][field] for field in POINT_FIELDS)
            or self.call["end"] is not None
            and at >= self.call["end"] + POST_CALL.total_seconds()
        ):
            points.append(point)
        if len(points) >= MAX_CALL_POINTS:
            self.overflow = heating
            self.finish(complete=self.call["end"] is not None)
        elif (
            self.call["end"] is not None
            and at >= self.call["end"] + POST_CALL.total_seconds()
        ):
            self.finish(complete=True)


def verified_stage(point):
    stage = point["stage"]
    return (
        stage
        if point["action"] == "heating"
        and stage in (1, 2)
        and point["stage_quality"] == f"Ecobee stage {stage}"
        else None
    )


class StageRecovery:
    def __init__(self, history):
        self.history = history
        self.stage_started = None
        self.first = None
        self.last = None
        self.outdoor_degree_minutes = 0.0
        self.samples = 0

    def observe(self, snap):
        stage = snap.thermostat.heating_stage
        if (
            stage not in (1, 2)
            or snap.thermostat.action != "heating"
            or snap.indoor is None
            or snap.outdoor is None
            or any(door is not False for door in snap.doors)
        ):
            self.finish()
            return

        if self.last is not None and (
            stage != self.last.thermostat.heating_stage
            or not timedelta() <= snap.now - self.last.now <= MAX_GAP
        ):
            self.finish()
        if self.last is None:
            self.stage_started = snap.now
        elif self.first is not None:
            minutes = (snap.now - self.last.now) / MINUTE
            self.outdoor_degree_minutes += (
                (self.last.outdoor + snap.outdoor) / 2 * minutes
            )
            self.samples += int(minutes > 0)
        elif snap.now - self.stage_started >= WARMUP:
            self.first = snap
            self.samples = 1
        self.last = snap

    def finish(self):
        if self.first is not None:
            duration = self.last.now - self.first.now
            if duration >= MIN_WINDOW:
                minutes = duration / MINUTE
                rise = self.last.indoor - self.first.indoor
                end = self.last.now.timestamp()
                records = self.history.setdefault("stage_recovery", [])
                records.append(
                    {
                        "stage": self.first.thermostat.heating_stage,
                        "start": self.first.now.timestamp(),
                        "end": end,
                        "runtime_minutes": minutes,
                        "indoor_start": self.first.indoor,
                        "indoor_end": self.last.indoor,
                        "outdoor_mean": self.outdoor_degree_minutes / minutes,
                        "rise_per_hour": rise / (duration / HOUR),
                        "observations": self.samples,
                    }
                )
                cutoff = end - RETENTION.total_seconds()
                records[:] = [row for row in records if row["end"] >= cutoff]
        self.stage_started = self.first = self.last = None
        self.outdoor_degree_minutes = 0.0
        self.samples = 0

    def summary(self, now):
        cutoff = (now - RETENTION).timestamp()
        records = self.history.get("stage_recovery", ())
        summaries = {}
        for stage in (1, 2):
            rows = [
                row for row in records if row["stage"] == stage and row["end"] >= cutoff
            ]
            if rows:
                summaries[str(stage)] = {
                    "windows": len(rows),
                    "runtime_minutes": sum(row["runtime_minutes"] for row in rows),
                    "median_rise_per_hour": median(
                        row["rise_per_hour"] for row in rows
                    ),
                    "outdoor_mean_range": [
                        min(row["outdoor_mean"] for row in rows),
                        max(row["outdoor_mean"] for row in rows),
                    ],
                }
        return summaries
