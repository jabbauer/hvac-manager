"""Shadow diagnostics. No access to controls, fitting data or future measurements."""

from collections import Counter
from dataclasses import dataclass, field, replace
from math import isfinite, sqrt

from .adaptive import PHASES
from .model import Building, Model, advance, humidity_ratio

# Mismatch minutes, cumulative contact seconds. Absolute mismatch never scales past 10 min.
LIMITS = {30: (3, 60), 60: (5, 90), 180: (10, 180)}
DEFAULT_WIDTH = 12.0
DEFAULT_HEIGHT = 80.0
DEFAULT_EFFICIENCY = 95.0
TRACKS = ("practical", "replay")
REASONS = (
    "restart",
    "mode",
    "sampling",
    "temperature",
    "contact",
    "action",
    "weather",
    "extended",
    "stage",
    "model",
    "capacity",
    "impact",
    "timing",
    "energy",
)


def exchange(
    inside, outside, rh, outdoor_rh, seconds, width=DEFAULT_WIDTH, height=DEFAULT_HEIGHT
):
    """One-way buoyancy exchange. Signed sensible and latent BTU into the home."""
    delta = (outside - inside) / 1.8
    mean_k = 273.15 + ((inside + outside) / 2 - 32) / 1.8
    h = height * 0.0254
    volume = (
        0.65 / 3 * width * 0.0254 * h * sqrt(9.81 * h * abs(delta) / mean_k) * seconds
    )
    mass = volume * 1.2
    latent = None
    if (
        rh is not None
        and outdoor_rh is not None
        and 0 <= rh <= 100
        and 0 <= outdoor_rh <= 100
    ):
        latent = (
            mass
            * 2500
            * (humidity_ratio(outside, outdoor_rh) - humidity_ratio(inside, rh))
            / 1.05506
        )
    return mass * 1.006 * delta / 1.05506, latent


def valid(value, lo, hi):
    return type(value) in (float, int) and isfinite(value) and lo <= value <= hi


@dataclass
class Trial:
    model: Model
    state: Building
    ratings: dict
    width: float
    height: float
    capacity: float | None
    corrected: Building = field(init=False)
    forecasts: tuple = ()
    reason: str = ""
    replay_reason: str = ""
    opened: float = 0
    streak: float = 0
    longest: float = 0
    sensible: float = 0
    impact: float = 0
    active: bool = False
    estimated: bool = False
    inferred: bool = False
    mismatch: float = 0
    actual: Counter = field(default_factory=Counter)
    planned: Counter = field(default_factory=Counter)

    @classmethod
    def freeze(cls, snap, model, slow, settings):
        frozen = replace(
            model,
            thermal=dict(model.thermal),
            moisture=dict(model.moisture),
            errors=dict(model.errors),
        )
        state = Building(
            snap.indoor,
            slow if valid(slow, 20, 120) else snap.indoor,
            humidity_ratio(snap.indoor, snap.humidity),
        )
        ratings = {}
        for i in (1, 2):
            rating = settings.get(f"heat{i}_btuh")
            if valid(rating, 1000, 1000000):
                ratings[f"heat{i}"] = rating
        gain = frozen.thermal.get("small")
        cap = None
        if "heat1" in ratings and valid(gain, 0.1, 50):
            cap = (
                ratings["heat1"]
                * settings.get("door_efficiency", DEFAULT_EFFICIENCY)
                / 100
                / gain
            )
        trial = cls(
            frozen,
            state,
            ratings,
            settings.get("door_width", DEFAULT_WIDTH),
            settings.get("door_height", DEFAULT_HEIGHT),
            cap,
        )
        trial.forecasts = tuple(snap.forecasts[:4])
        trial.corrected = state
        if "outdoor" not in frozen.thermal:
            trial.replay_reason = "model"
        return trial

    phase_age: float | None = None
    phase_heat: bool | None = None
    phase_previous: tuple | None = None
    phase_seconds: Counter = field(default_factory=Counter)
    phase_bias: Counter = field(default_factory=Counter)
    phase_valid: bool = True

    def seed(self, snap, response, boundary):
        self.phase_heat = snap.thermostat.action == "heating"
        self.phase_age = snap.now.timestamp() - boundary if boundary else None
        if (
            response.get("kind")
            and snap.thermostat.mode == "heat"
            and snap.thermostat.heating_stage != 2
        ):
            self.state = replace(
                self.state,
                response=(response["kind"], response["memory"], response["coeff"]),
            )
            self.corrected = self.state

    def settle(self, temp):
        if self.phase_previous:
            label, x, pred = self.phase_previous
            if temp is None or x is None:
                self.phase_valid = False
            else:
                self.phase_bias[label] += (self.state.air - pred) - (temp - x)
            self.phase_previous = None

    def record(self, action, expected, seconds):
        if self.estimated:
            action = "heat1"
        if action != expected:
            self.mismatch += seconds
        self.actual[action] += seconds
        self.planned[expected] += seconds

    def step(self, sample, action, seconds, fresh):
        if self.reason or seconds <= 0:
            return
        if action == "missing":
            self.reason = "action"
            return
        if any(x is None for x in sample.doors):
            self.reason = "contact"
            return
        if action == "unverified":
            self.reason = "stage"
            return
        outside = sample.outdoor
        good = fresh and valid(outside, -120, 160)
        if not good:
            self.replay_reason = "weather"
        n = sum(d is True for d in sample.doors)
        self.streak = self.streak + seconds if n else 0
        self.longest = max(self.longest, self.streak)
        correction = 0.0
        if n:
            self.opened += n * seconds
            if self.longest > 30:
                self.reason = "extended"
                return
            if not good:
                self.reason = "weather"
                return
            sensible, _ = exchange(
                self.corrected.air,
                outside,
                None,
                None,
                n * seconds,
                self.width,
                self.height,
            )
            self.sensible += sensible
            if not self.capacity:
                self.reason = "capacity"
                return
            correction = sensible / self.capacity
            self.impact += abs(correction)
        self.active |= action in ("heat1", "heat2", "cooling")
        feature = {"heat1": "small", "heat2": "large", "cooling": "cool"}.get(action)
        if feature and feature not in self.model.thermal:
            self.replay_reason = "model"
        if self.replay_reason:
            return
        self.settle(sample.indoor)
        heat = action in ("heat1", "heat2")
        if self.phase_heat != heat:
            self.phase_age = 0
        self.phase_heat = heat
        age = self.phase_age
        if age is None or action == "cooling":
            label = "other"
        elif heat:
            label = "startup" if age < 300 else "heating"
        else:
            label = (
                "residual" if age < 300 else "transition" if age < 600 else "passive"
            )
        if age is not None:
            self.phase_age += seconds
        self.phase_previous = (label, sample.indoor, self.state.air)
        self.phase_seconds[label] += seconds
        water = humidity_ratio(outside, sample.outdoor_rh)

        def evolve(state):
            return advance(
                self.model,
                state,
                seconds / 3600,
                outside,
                water,
                float(action == "heat1"),
                float(action == "heat2"),
                float(action == "cooling"),
            )

        self.state = evolve(self.state)
        result = evolve(self.corrected)
        self.corrected = replace(result, air=result.air + correction)
        if not valid(self.corrected.air, 0, 150) or not valid(self.state.air, 0, 150):
            self.replay_reason = "model"

    def practical_reason(self, window):
        if self.planned["missing"]:
            return "action"
        if self.planned["unverified"]:
            return "stage"
        if self.mismatch > LIMITS[window.horizon][0] * 60:
            return "timing"
        heating = {
            key for key in ("heat1", "heat2") if self.actual[key] or self.planned[key]
        }
        if heating.difference(self.ratings):
            return "capacity"
        actual, expected = (
            sum(row[k] * self.ratings[k] for k in heating)
            for row in (self.actual, self.planned)
        )
        # One minute of Stage 1 as an absolute floor near zero runtime.
        if abs(actual - expected) > max(
            0.10 * expected, 60 * self.ratings.get("heat1", 0)
        ):
            return "energy"
        return ""

    def finish(self, row, window, now, temp, shadow):
        reason = self.reason
        if not shadow:
            reason = "mode"
        elif not reason:
            if now - window.due > 60 or not valid(temp, 35, 125):
                reason = "temperature"
            elif self.opened > LIMITS[window.horizon][1]:
                reason = "extended"
            elif self.impact >= 0.50:
                reason = "impact"
        for track in TRACKS:
            prefix = track + "_"
            row[prefix + "pending"] -= 1
            failure = reason or (
                self.practical_reason(window)
                if track == "practical"
                else self.replay_reason
            )
            if failure:
                add(row, prefix + failure)
                continue
            prediction = window.predicted if track == "practical" else self.state.air
            error = prediction - temp
            if track == "replay":
                self.settle(temp)
                if (
                    self.phase_valid
                    and abs(sum(self.phase_bias.values()) - error) < 0.0001
                ):
                    add(row, "phase_count")
                    for label, seconds in self.phase_seconds.items():
                        add(row, label + "_seconds", seconds)
                        add(row, label + "_bias", self.phase_bias[label])
                        add(row, label + "_abs", abs(self.phase_bias[label]))
                        add(row, label + "_windows")
            for key, value in (
                ("matched", 1),
                ("active", int(self.active)),
                ("absolute", abs(error)),
                ("signed", error),
                ("persistence", abs(window.initial - temp)),
            ):
                add(row, prefix + key, value)
            if self.inferred:
                add(row, prefix + "inferred")
            if self.opened:
                add(row, prefix + "door")
                if track == "replay":
                    add(row, "replay_raw", abs(self.state.air - temp))
                    add(row, "replay_adjusted", abs(self.corrected.air - temp))
                    add(row, "replay_delta", self.impact)
                    add(row, "replay_moderate", int(self.impact >= 0.05))
                    add(row, "replay_large", int(self.impact >= 0.18))


def add(row, key, value=1):
    row[key] = row.get(key, 0) + value


def report(totals, track, minutes):
    def count(k):
        return totals[track + "_" + k]

    n = count("matched")
    result = {
        "minutes": minutes,
        "matched": n,
        "active": count("active"),
        "inferred": count("inferred"),
        "pending": count("pending"),
        "door": count("door"),
        "excluded": {k: count(k) for k in REASONS if count(k)},
    }
    for k in ("absolute", "signed", "persistence"):
        result[k] = round(count(k) / n, 3) if n else None
    if track == "replay":
        for k in ("raw", "adjusted", "impact"):
            result[k] = (
                round(count("delta" if k == "impact" else k) / count("door"), 4)
                if count("door")
                else None
            )
        result["phase_count"] = totals["phase_count"]
        result["phases"] = {
            key: dict(
                minutes=round(totals[key + "_seconds"] / 60, 1),
                windows=totals[key + "_windows"],
                bias=round(totals[key + "_bias"] / totals["phase_count"], 3),
                absolute=round(totals[key + "_abs"] / totals["phase_count"], 3),
            )
            for key in PHASES
            if totals[key + "_windows"] and totals["phase_count"]
        }
        result["moderate"] = count("moderate")
        result["large"] = count("large")
    return result
