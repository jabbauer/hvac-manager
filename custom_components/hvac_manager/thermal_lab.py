"""Offline matched-interval study. Never writes a production model."""

import argparse
import json
from collections import defaultdict
from datetime import time, timedelta
from math import exp, isfinite
from pathlib import Path

import numpy as np

from .const import CHICAGO
from .cooling_lab import utc
from .model import (
    fit_columns,
    humidity_ratio,
    linear,
    relative_humidity,
    thermal_features,
)
from .stage_recovery import MIN_WINDOW, WARMUP

BASE = ("intercept", "outdoor", "slow", "wind_loss")
EXTRAS = {
    "clock": ("dinner", "late", "weekend"),
    "solar": ("lag_solar",),
    "air_quality": ("co2", "pm"),
    "carbon_dioxide": ("co2",),
    "particles": ("pm",),
}
ACTIONS = ("idle", "small", "large", "cool", "fan")


def finite(value):
    return type(value) in (float, int) and isfinite(value)


def prepare(records, cutoffs):
    """Purge calls crossing a holdout boundary, including their earlier rows."""
    boundaries = [utc(t) for t in cutoffs]
    if (
        len(boundaries) < 2
        or boundaries != sorted(set(boundaries))
        or any(t.astimezone(CHICAGO).time() != time.min for t in boundaries)
    ):
        raise ValueError("use two or more ordered Chicago midnights")
    result = []
    calls = {}
    last_call_end = None
    previous = None
    for raw in records:
        t, end = utc(raw["start"]), utc(raw["end"])
        if end <= t or (previous and t < previous):
            raise ValueError("intervals must be chronological and disjoint")
        previous = end
        mode = raw["mode"]
        duration = end - t
        if (
            mode not in ACTIONS
            or raw.get("closed") is not True
            or raw.get("continuous") is not True
            or not MIN_WINDOW <= duration <= timedelta(minutes=30)
        ):
            continue
        if any(t < b < end for b in boundaries):
            continue
        if (
            not all(finite(raw.get(k)) for k in ("air", "final", "outside", "wind"))
            or raw["wind"] < 0
        ):
            continue
        if not (
            35 <= raw["air"] <= 125
            and 35 <= raw["final"] <= 125
            and -100 <= raw["outside"] <= 150
        ):
            continue
        call_minutes = None
        if mode in ("small", "large", "cool"):
            start, stop = utc(raw["call_start"]), utc(raw["call_end"])
            if not start <= t < end <= stop or any(
                start < b < stop for b in boundaries
            ):
                continue
            if (
                start not in calls
                and last_call_end is not None
                and start < last_call_end
            ):
                raise ValueError("overlapping calls")
            last_call_end = stop
            row_start = start.isoformat()
            if calls.setdefault(start, stop) != stop:
                raise ValueError("inconsistent call boundaries")
            if mode != "cool":
                stage = 1 if mode == "small" else 2
                if raw.get("stage_quality") != f"Ecobee stage {stage}" or not raw.get(
                    "stage_since"
                ):
                    continue
                since = utc(raw["stage_since"])
                if not start <= since <= t - WARMUP:
                    continue
            call_minutes = (stop - start).total_seconds() / 60
        local = t.astimezone(CHICAGO)
        dt = duration.total_seconds() / 3600
        delta = raw["outside"] - raw["air"]
        row = dict(
            raw,
            t=t,
            stop=end,
            block=sum(t >= b for b in boundaries),
            dt=dt,
            call_minutes=call_minutes,
            intercept=1.0,
            outdoor=delta,
            wind_loss=raw["wind"] * delta,
            dinner=int(18 <= local.hour < 20),
            late=int(20 <= local.hour < 23),
            weekend=int(local.weekday() >= 5),
            rate=(raw["final"] - raw["air"]) / dt,
        )
        if call_minutes is not None:
            row["call_start"] = row_start
        for k in ("lag_solar", "co2", "pm"):
            value = raw.get(k)
            available = raw.get(k + "_available")
            if (
                not finite(value)
                or value < 0
                or not available
                or utc(available) > t
                or (k == "lag_solar" and raw.get("solar_source") != "weatherflow")
            ):
                row[k] = None
        result.append(row)
    return result


def with_mass(rows, tau, *, existing=False):
    """Causal slow state. Reset across missing intervals and never backfill."""
    result = []
    prior = None
    for row in rows:
        if prior != row["t"]:
            mass = row["air"]
        result.append(dict(row, slow=mass - row["air"]))
        weight = row["dt"] / tau if existing else 1 - exp(-row["dt"] / tau)
        mass += weight * (row["air"] - mass)
        prior = row["stop"]
    return result


def robust(x, y, positive=(), negative=()):
    """Training-only Huber reweighting with sign-constrained coordinate updates."""
    a = np.asarray(x, float)
    y = np.asarray(y, float)
    if len(y) < max(8, 2 * a.shape[-1]) or np.linalg.matrix_rank(a) < a.shape[1]:
        return None
    scale = np.sqrt(np.mean(a * a, axis=0))
    a = a / scale
    coef = np.linalg.lstsq(a, y, rcond=None)[0]
    for _ in range(6):
        residual = y - a @ coef
        mad = np.median(np.abs(residual - np.median(residual)))
        w = np.minimum(
            1, max(1e-9, 2.5 * 1.4826 * mad) / np.maximum(abs(residual), 1e-12)
        )
        gram = a.T @ (w[:, None] * a)
        rhs = a.T @ (w * y)
        for _ in range(80):
            old = coef.copy()
            for j in range(len(coef)):
                val = coef[j] + (rhs[j] - gram[j] @ coef) / gram[j, j]
                coef[j] = (
                    max(0, val)
                    if j in positive
                    else min(0, val)
                    if j in negative
                    else val
                )
            if np.max(abs(coef - old)) < 1e-9:
                break
    return (coef / scale).tolist()


def envelope(rows, extra=()):
    names = BASE + extra
    idle = [
        r for r in rows if r["mode"] == "idle" and all(r[k] is not None for k in extra)
    ]
    values = robust(
        [[r[k] for k in names] for r in idle], [r["rate"] for r in idle], (1, 2, 3)
    )
    if values is None:
        return None
    return dict(zip(names, values, strict=True))


def rate(row, coef):
    return sum(row[k] * v for k, v in coef.items())


def fit_mass(rows):
    fits = []
    for tau in (1.5, 3.0, 6.0, 12.0):
        data = with_mass(rows, tau)
        coef = envelope(data)
        if coef:
            error = np.mean(
                [
                    abs(rate(r, coef) - r["rate"]) * r["dt"]
                    for r in data
                    if r["mode"] == "idle"
                ]
            )
            fits.append((error, tau, coef))
    return min(fits)[1:] if fits else (None, None)


def hot(r):
    return min(25.0, max(0.0, r["outside"] - 80))


def equipment(rows, coef, mode):
    samples = [r for r in rows if r["mode"] == mode]
    if len({r["call_start"] for r in samples}) < 3:
        return None
    offsets = [r["rate"] - rate(r, coef) for r in samples]
    fixed = robust([[1]] * len(samples), offsets)
    if not fixed or fixed[0] * (-1 if mode == "cool" else 1) <= 0:
        return None
    result = {"fixed": fixed[0]}
    if mode == "cool":
        pair = robust([[1, hot(r)] for r in samples], offsets, (1,), (0,))
        if pair and pair[0] < 0:
            result["bounded"] = [pair[0], min(pair[1], -pair[0] / 50)]
    return result


def metrics(errors):
    if not errors:
        return None
    return dict(
        count=len(errors),
        mae=float(np.mean(np.abs(errors))),
        bias=float(np.mean(errors)),
        p95=float(np.percentile(np.abs(errors), 95)),
    )


def grouped(points):
    groups = defaultdict(list)
    for r, error in points:
        band = int(r["outside"] // 10) * 10
        for label in ("all", f"block_{r['block']}", f"outdoor_{band}", r["mode"]):
            groups[label].append(error)
        if r["call_minutes"] is not None:
            minutes = r["call_minutes"]
            groups[
                "call_under_30"
                if minutes < 30
                else "call_30_to_60"
                if minutes <= 60
                else "call_over_60"
            ].append(error)
    return {name: metrics(values) for name, values in groups.items()}


def comparison(points):
    """Every comparator uses exactly the same rows and units."""
    if not points:
        return None
    scores = {
        key: grouped([(r, values[key]) for r, values in points])
        for key in points[0][1]
        if all(key in vals for _, vals in points)
    }
    blocks = [k for k in scores["candidate"] if k.startswith("block_")]
    wins = [
        k
        for k in blocks
        if scores["candidate"][k]["count"] >= 8
        and all(
            scores["candidate"][k]["mae"] + 1e-9 < s[k]["mae"]
            for name, s in scores.items()
            if name != "candidate"
        )
    ]
    return dict(
        scores=scores,
        winning_blocks=wins,
        repeat_improvement=len(wins) >= 2
        and ("existing" in scores or "persistence" not in scores),
    )


def current_features(r):
    return thermal_features(
        r["air"],
        r["air"] + r["slow"],
        r["outside"],
        *(int(r["mode"] == mode) for mode in ("small", "large", "cool")),
    )


def evaluate(rows, cutoffs, assumed_kw=None):
    rows = prepare(rows, cutoffs)
    train = [r for r in rows if not r["block"]]
    tau, base = fit_mass(train)
    if not base:
        return {"status": "insufficient_idle_evidence"}
    original = with_mass(rows, 3, existing=True)
    current, _ = fit_columns(
        [
            (current_features(r), r["rate"], r["mode"])
            for r in original
            if not r["block"] and r["mode"] != "fan"
        ],
        {},
        {"outdoor": 1, "slow": 1, "small": 1, "large": 1, "cool": -1, "hot": 1},
    )
    data = with_mass(rows, tau)
    train = [r for r in data if not r["block"]]
    hold = [r for r in data if r["block"]]
    offsets = {m: equipment(train, base, m) for m in ("small", "large", "cool")}
    models = {
        "base": base,
        **{name: envelope(train, keys) for name, keys in EXTRAS.items()},
    }
    points = defaultdict(list)
    for r, old in zip(data, original, strict=True):
        mode = r["mode"]
        if not r["block"] or mode == "fan" or mode != "idle" and not offsets[mode]:
            continue
        err = {"persistence": r["air"] - r["final"]}
        if current and (mode == "idle" or mode in current):
            err["existing"] = (linear(current, current_features(old)) - r["rate"]) * r[
                "dt"
            ]
        fixed = 0 if mode == "idle" else offsets[mode]["fixed"]
        err["candidate"] = (rate(r, base) + fixed - r["rate"]) * r["dt"]
        points["base"].append((r, err))
        if mode == "idle":
            for name, keys in EXTRAS.items():
                if models[name] and all(r[k] is not None for k in keys):
                    points[name].append(
                        (
                            r,
                            {
                                **err,
                                "simple": err["candidate"],
                                "candidate": (rate(r, models[name]) - r["rate"])
                                * r["dt"],
                            },
                        )
                    )
        elif mode == "cool" and "bounded" in offsets[mode]:
            intercept, slope = offsets[mode]["bounded"]
            points["capacity"].append(
                (
                    r,
                    {
                        **err,
                        "fixed": err["candidate"],
                        "candidate": (
                            rate(r, base) + intercept + slope * hot(r) - r["rate"]
                        )
                        * r["dt"],
                    },
                )
            )
    return {
        "status": "offline",
        "training_intervals": len(train),
        "held_intervals": len(hold),
        "mass_hours": tau,
        "envelopes": models,
        "offsets": offsets,
        "existing_fit": current or None,
        "comparisons": {key: comparison(group) for key, group in points.items()},
        "power": power(train, hold, assumed_kw),
        "moisture": moisture(train, hold),
    }


def power(train, hold, assumed):
    def measured(rows):
        return [
            r
            for r in rows
            if r["mode"] == "cool"
            and r.get("power_source") == "compressor_meter"
            and finite(r.get("kw"))
            and r["kw"] > 0
        ]

    samples = measured(train)
    if len({r["call_start"] for r in samples}) >= 3:
        y = [r["kw"] for r in samples]
        fixed = robust([[1]] * len(samples), y)
        pair = robust([[1, hot(r)] for r in samples], y, (0, 1))
        if fixed:
            result = {"source": "compressor_meter", "fixed_kw": fixed[0]}
            if pair and pair[0] > 0:
                pair[1] = min(pair[1], pair[0] / 50)
                result["bounded"] = pair
                result["comparison"] = comparison(
                    [
                        (
                            r,
                            {
                                "candidate": pair[0] + pair[1] * hot(r) - r["kw"],
                                "fixed": fixed[0] - r["kw"],
                            },
                        )
                        for r in measured(hold)
                    ]
                )
            return result
    return (
        {"source": "assumed", "fixed_kw": assumed}
        if finite(assumed) and assumed > 0
        else None
    )


def moisture(train, hold):
    def samples(rows):
        for r in rows:
            if not all(
                finite(r.get(k)) and 0 <= r[k] <= 100
                for k in ("rh", "outside_rh", "final_rh")
            ):
                continue
            water = humidity_ratio(r["air"], r["rh"])
            outdoor = humidity_ratio(r["outside"], r["outside_rh"])
            if r["mode"] not in ("idle", "cool", "fan"):
                continue
            x = [outdoor - water, int(r["mode"] == "cool"), int(r["mode"] == "fan")]
            yield (
                r,
                x,
                water,
                (humidity_ratio(r["final"], r["final_rh"]) - water) / r["dt"],
            )

    fit = list(samples(train))
    if any(sum(r["mode"] == m for r, *_ in fit) < 8 for m in ("idle", "cool", "fan")):
        return None
    coef = robust([x for _, x, _, _ in fit], [y for *_, y in fit], (0, 2), (1,))
    if not coef or coef[1] >= 0:
        return None
    baseline, _ = fit_columns(
        [({"exchange": x[0], "removal": x[1]}, y, r["mode"]) for r, x, _, y in fit],
        {},
        {"exchange": 1, "removal": -1},
    )
    points = []
    actual = predicted = 0
    for r, x, water, _ in samples(hold):
        # Condition the humidity comparison on the same observed end temperature.
        estimate = relative_humidity(
            r["final"], max(0, water + r["dt"] * np.dot(x, coef))
        )
        errors = {
            "candidate": estimate - r["final_rh"],
            "persistence": r["rh"] - r["final_rh"],
        }
        if baseline:
            change = linear(baseline, {"exchange": x[0], "removal": x[1]})
            errors["existing"] = (
                relative_humidity(r["final"], max(0, water + r["dt"] * change))
                - r["final_rh"]
            )
        points.append((r, errors))
        actual += r["dt"] * int(r["final_rh"] > 60)
        predicted += r["dt"] * int(estimate > 60)
    return dict(
        exchange=coef[0],
        removal=coef[1],
        fan=coef[2],
        comparison=comparison(points),
        actual_endpoint_hours_over_60=actual if points else None,
        estimated_endpoint_hours_over_60=predicted if points else None,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    args = parser.parse_args()
    data = json.loads(args.input.read_text(encoding="utf-8-sig"))
    print(
        json.dumps(
            evaluate(data["intervals"], data["cutoffs"], data.get("assumed_kw")),
            allow_nan=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
