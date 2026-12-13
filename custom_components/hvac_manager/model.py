"""Shared air, slow temperature, and humidity-ratio response."""

from dataclasses import dataclass, field, replace
from math import exp, sqrt

import numpy as np


@dataclass(frozen=True)
class Model:
    version: int = 0
    thermal: dict = field(default_factory=dict)
    moisture: dict = field(default_factory=dict)
    errors: dict = field(default_factory=dict)

    def supports(self, mode):
        if mode in ("auto", "heat_cool"):
            return self.supports("heat") and self.supports("cool")
        return (
            "outdoor" in self.thermal
            and {
                "heat": "small",
                "cool": "cool",
                "off": "outdoor",
            }.get(mode)
            in self.thermal
        )


@dataclass(frozen=True)
class Building:
    air: float
    slow: float
    water: float | None = None


def saturation(temp_f):
    celsius = (temp_f - 32) / 1.8
    return 0.61094 * exp(17.625 * celsius / (celsius + 243.04))


def humidity_ratio(temp_f, rh):
    if rh is None:
        return None
    vapor = saturation(temp_f) * rh / 100
    return 0.62198 * vapor / (101.325 - vapor)


def relative_humidity(temp_f, ratio):
    if ratio is None:
        return None
    vapor = 101.325 * ratio / (0.62198 + ratio)
    return min(100.0, max(0.0, 100 * vapor / saturation(temp_f)))


def thermal_features(air, slow, outdoor, small, large, cooling, solar=0.0):
    return {
        "outdoor": outdoor - air,
        "slow": slow - air,
        "small": small,
        "large": large,
        "cool": cooling,
        "hot": cooling * max(outdoor - 80, 0),
        "solar": solar,
    }


def linear(coefficients, features):
    return coefficients.get("intercept", 0.0) + sum(
        coefficients.get(key, 0.0) * value for key, value in features.items()
    )


def advance(
    model,
    state,
    hours,
    outdoor,
    outdoor_water,
    small=0.0,
    large=0.0,
    cooling=0.0,
    conservative=False,
    solar=0.0,
):
    features = thermal_features(
        state.air, state.slow, outdoor, small, large, cooling, solar
    )
    change = linear(model.thermal, features)
    if conservative:
        if small or large:
            change = (
                max(0.0, change - model.errors.get("heat", 0.15) * 4)
                if change > 0
                else change
            )
        elif cooling:
            change = (
                min(0.0, change + model.errors.get("cool", 0.15) * 4)
                if change < 0
                else change
            )
    water = state.water
    if water is not None and outdoor_water is not None and model.moisture:
        water = max(
            0.0,
            water
            + hours
            * linear(
                model.moisture,
                {
                    "exchange": outdoor_water - water,
                    "removal": cooling,
                },
            ),
        )
    return Building(
        state.air + hours * change,
        state.slow + hours / 3 * (state.air - state.slow),
        water,
    )


def fit_columns(rows, previous, signs):
    if len(rows) < 5:
        return previous, None
    count = int(len(rows) * 0.8)
    names = [key for key in rows[0][0] if all(key in row for row, _, _ in rows)]
    matrix = np.array([[row[key] for key in names] for row, _, _ in rows])
    y = np.array([value for _, value, _ in rows])
    center = matrix[:count].mean(axis=0)
    scales = matrix[:count].std(axis=0)
    varying = scales > 1e-8
    fit_names = [name for name, use in zip(names, varying, strict=True) if use]
    if not fit_names or count <= len(fit_names) + 1:
        return previous, None
    x = (matrix[:count, varying] - center[varying]) / scales[varying]
    if np.linalg.matrix_rank(x) < len(fit_names):
        return previous, None
    fixed = np.array(
        [
            sum(previous.get(k, 0.0) * v for k, v in row.items() if k not in fit_names)
            for row, _, _ in rows
        ]
    )
    adjusted = y[:count] - fixed[:count]
    normalized = np.linalg.solve(
        x.T @ x + np.eye(x.shape[1]), x.T @ (adjusted - adjusted.mean())
    )
    coefficients = normalized / scales[varying]
    if any(
        signs.get(key, 0) * val < 0
        for key, val in zip(fit_names, coefficients, strict=True)
    ):
        return previous, None
    proposed = {
        **previous,
        **dict(zip(fit_names, map(float, coefficients), strict=True)),
    }
    proposed["intercept"] = float(adjusted.mean() - center[varying] @ coefficients)
    residual = [abs(value - linear(proposed, row)) for row, value, _ in rows[count:]]
    old = [abs(value - linear(previous, row)) for row, value, _ in rows[count:]]
    if previous and sum(residual) > sum(old):
        return previous, None
    return proposed, [
        (label, val) for (_, _, label), val in zip(rows[count:], residual, strict=True)
    ]


def train(model, observations):
    thermal, moisture = [], []
    slow = None
    for i in range(0, len(observations) - 3, 3):
        group = observations[i : i + 4]
        if any(not row.get("valid") for row in group) or (
            len({row.get("source") for row in group}) != 1
        ):
            slow = None
            continue
        if any(
            not 240 <= b["time"] - a["time"] <= 360 for a, b in zip(group, group[1:])
        ):
            slow = None
            continue
        air, end = group[0]["air"], group[-1]["air"]
        dt = (group[-1]["time"] - group[0]["time"]) / 3600
        if any(abs(a["air"] - b["air"]) > 2 for a, b in zip(group, group[1:])):
            slow = None
            continue
        slow = air if slow is None else slow
        duty = [
            sum(
                row.get(key, 0.0) * (row["time"] - prev["time"])
                for prev, row in zip(group, group[1:])
            )
            / (dt * 3600)
            for key in ("small", "large", "cool")
        ]
        outdoor = sum(row["outdoor"] for row in group[:3]) / 3
        label = "cool" if duty[2] else "heat" if duty[0] or duty[1] else "idle"
        thermal.append(
            (thermal_features(air, slow, outdoor, *duty), (end - air) / dt, label)
        )
        slow += dt / 3 * (air - slow)
        start_rh, end_rh = group[0].get("rh"), group[-1].get("rh")
        outside = group[0].get("outdoor_rh")
        if None not in (start_rh, end_rh, outside) and all(
            a.get("rh") is not None
            and b.get("rh") is not None
            and abs(a["rh"] - b["rh"]) <= 10
            for a, b in zip(group, group[1:])
        ):
            w = humidity_ratio(air, start_rh)
            moisture.append(
                (
                    {
                        "exchange": humidity_ratio(outdoor, outside) - w,
                        "removal": duty[2],
                    },
                    (humidity_ratio(end, end_rh) - w) / dt,
                    label,
                )
            )
    coefficients, residual = fit_columns(
        thermal,
        model.thermal,
        {"outdoor": 1, "slow": 1, "small": 1, "large": 1, "cool": -1, "hot": 1},
    )
    water, water_error = fit_columns(
        moisture, model.moisture, {"exchange": 1, "removal": -1}
    )
    if residual is None and water_error is None:
        return model
    errors = dict(model.errors)
    for mode in ("idle", "heat", "cool"):
        values = [value for label, value in residual or () if label == mode]
        if values:
            errors[mode] = (
                sqrt(sum(value * value for value in values) / len(values)) / 4
            )
    return replace(
        model,
        version=model.version + 1,
        thermal=coefficients,
        moisture=water,
        errors=errors,
    )


def stage_label(delta, elapsed, settings):
    threshold = settings.get("stage_delta")
    timer = settings.get("stage_minutes")
    if (
        threshold is not None
        and delta >= threshold
        or timer is not None
        and elapsed >= timer
    ):
        return "large call · inferred stage 2", 2
    if threshold is not None and timer is not None:
        return "small call · inferred stage 1", 1
    return (
        "large" if delta >= (threshold or 2.0) else "small"
    ) + " call · stage unverified", None


def equipment_energy(action, hours, stage, settings, run_on=0.0):
    if action == "cooling":
        power = settings.get("ac_kw")
        return (power * hours if power is not None else None), 0.0
    if action != "heating":
        return 0.0, 0.0
    # A stage-unknown interval cannot select an economic winner.
    if stage is None:
        return None, None
    power = settings.get(f"heat{stage}_kw")
    fuel = settings.get(f"heat{stage}_btuh")
    return (
        power * (hours + run_on) if power is not None else None,
        fuel * hours / 100000 if fuel is not None else None,
    )
