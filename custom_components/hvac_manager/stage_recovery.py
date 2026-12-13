"""Measure observed room warming during verified furnace stages."""

from datetime import timedelta
from statistics import median

from .inputs import HOUR, MINUTE

WARMUP = 7 * MINUTE
MIN_WINDOW = 10 * MINUTE
MAX_GAP = 2 * MINUTE
RETENTION = 30 * 24 * HOUR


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
