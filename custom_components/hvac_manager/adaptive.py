"""Local, bounded commissioning for Shadow heating simulations."""

from math import exp
from statistics import mean, median

import numpy as np

PHASES = ("startup", "heating", "residual", "transition", "passive", "other")


def deliver(kind, memory, duty, seconds):
    """Return interval mean and end state. Conserve heat across irregular steps."""
    kind = kind.removeprefix("passive-")
    if kind == "delay":
        queue = memory or ((300.0, 0.0),)
        remaining = seconds
        energy = 0.0
        tail = []
        for duration, level in (*queue, (seconds, duty)):
            used = min(duration, remaining)
            remaining -= used
            energy += used * level
            if duration > used:
                if tail and tail[-1][1] == level:
                    duration += tail.pop()[0]
                tail.append((duration - used, level))
        return energy / seconds, tuple(tail)
    if kind.startswith("tau"):
        tau = int(kind[3:]) * 60
        initial = memory or 0.0
        end = duty + (initial - duty) * exp(-seconds / tau)
        return duty + (initial - end) * tau / seconds, end
    return duty, None


def observe(history, snap, settings):
    """Record transitions locally. Do not infer a call start at restart."""
    scope = [
        settings.get(k) for k in ("thermostat", "indoor", "stage_source", "weather")
    ]
    if history.get("scope") != scope:
        history.clear()
        history["scope"] = scope
    t = snap.now.timestamp()
    a = snap.thermostat.action
    target = snap.thermostat.target
    prev = history.get("last")
    if (
        not prev
        or not 0 <= t - prev[0] <= 120
        or a not in ("heating", "idle", "fan")
        or snap.thermostat.mode != "heat"
        or target is None
        or snap.indoor is None
    ):
        history.pop("last", None)
        history["recent"] = []
        history.pop("boundary", None)
        if (
            a in ("heating", "idle", "fan")
            and snap.thermostat.mode == "heat"
            and target is not None
            and snap.indoor is not None
        ):
            history["last"] = [t, a, target, t, None]
        return
    stamp, old, goal, stable, since = prev
    recent = history.setdefault("recent", [])
    if t > stamp:
        recent.append([stamp, t, int(old == "heating")])
        while recent and recent[0][1] < t - 1800:
            recent.pop(0)
        del recent[:-600]
    if goal != target:
        stable = t
    if t - stable >= 900 and (
        not history.get("samples") or t - history["samples"][-1][0] >= 55
    ):
        samples = history.setdefault("samples", [])
        samples.append([t, round(target - snap.indoor, 3), int(a == "heating"), target])
        del samples[:-7200]
    if old != a:
        if (old == "heating") != (a == "heating"):
            history["boundary"] = t
        duration = t - since if since is not None else None
        if t - stable >= 900 and (old == "heating" or a == "heating" or old == "fan"):
            offset = round(target - snap.indoor, 3)
            if -0.6 <= offset <= 2.5:
                events = history.setdefault("events", [])
                events.append(
                    [
                        t,
                        "start"
                        if a == "heating"
                        else "stop"
                        if old == "heating"
                        else "fan",
                        offset,
                        duration,
                    ]
                )
                del events[:-900]
        since = t
    history["last"] = [t, a, target, stable, since]


def cycle_fit(events, now):
    result = {}
    for label in ("start", "stop", "fan"):
        group = [e for e in events if e[1] == label and now - 30 * 86400 <= e[0] <= now]
        result[label + "_count"] = len(group)
        if (
            len(group) < 20
            or group[-1][0] - group[0][0] < 2 * 86400
            or now - group[-1][0] > 3 * 86400
        ):
            continue
        x = [e[2] for e in group]
        if label != "fan":
            cut = len(x) * 2 // 3
            m = median(x[:cut])
            if mean(abs(v - m) for v in x[cut:]) <= 0.2 and (
                0.35 <= m <= 2 if label == "start" else -0.3 <= m <= 0.3
            ):
                result[label] = round(m, 2)
        durations = [e[3] / 60 for e in group if e[3] is not None]
        if len(durations) >= 15:
            result[label + "_median_minutes"] = round(median(durations), 2)
            if label == "stop":
                result["shortest_call"] = round(min(durations), 2)
                floor = round(min(durations))
                if (
                    3 <= floor <= 10
                    and sum(abs(v - floor) < 0.2 for v in durations) >= 5
                    and sum(
                        abs(v - floor) < 0.2 for v in durations[-len(durations) // 3 :]
                    )
                    >= 2
                ):
                    result["observed_floor"] = floor
            if (
                label == "fan"
                and 0.5 <= median(durations) <= 5
                and mean(abs(v - median(durations)) for v in durations) <= 0.3
            ):
                result["fan_minutes"] = round(median(durations), 2)
    return result


def switches(cycles, samples, settings):
    if "start" not in cycles or "stop" not in cycles or len(samples) < 1800:
        return
    native = settings.get("ecobee_thresholds") or {}
    dead = settings.get("deadband", 0.5)
    pairs = [
        (
            native.get("heat_differential", dead),
            0 if "heat_differential" in native else -dead,
        )
    ]
    pairs.extend(
        (cycles["start"] + a, cycles["stop"] + b)
        for a in (-0.1, 0, 0.1)
        for b in (-0.1, 0, 0.1)
        if cycles["start"] + a > cycles["stop"] + b + 0.25
    )

    def error(pair, rows):
        prev = None
        wrong = count = 0
        for t, x, heat, goal in rows:
            if not prev or t - prev[0] > 120 or goal != prev[1]:
                on = heat
            else:
                on = x > pair[1] if on else x >= pair[0]
                wrong += int(on != heat)
                count += 1
            prev = t, goal
        return wrong / count if count else 1

    cut = len(samples) * 2 // 3
    test = samples[cut:]
    if sum(a[2] != b[2] and b[0] - a[0] <= 120 for a, b in zip(test, test[1:])) < 10:
        return
    pick = min(pairs, key=lambda p: error(p, samples[:cut]))
    ref, candidate = error(pairs[0], test), error(pick, test)
    cycles.update(reference=round(ref, 4), candidate=round(candidate, 4))
    if (
        candidate <= 0.2
        and candidate + 0.02 < ref
        and "heat_differential" not in native
    ):
        cycles["switch"] = pick


def profile(history, now):
    """Snapshot the approved model and recent burner state for a new forecast."""
    report = history.get("fit", {})
    if not 0 <= now - report.get("at", 0) < 2 * 86400:
        return {}
    result = {"cycles": report.get("cycles", {})}
    kind = report.get("winner")
    recent = history.get("recent", [])
    if (
        kind
        and recent
        and now - recent[0][0] >= 300
        and 0 <= now - recent[-1][1] <= 120
    ):
        memory = None
        for a, b, u in recent:
            _, memory = deliver(kind, memory, u, b - a)
        result.update(kind=kind, memory=memory, coeff=report["coeff"])
    return result


def calibrate(rows, events, now, samples=(), settings=None):
    """Train on earlier records only. Compare identical contiguous later windows."""
    from .model import Model, train

    rows = [r for r in rows if now - 30 * 86400 <= r["time"] <= now]
    result = {"at": now, "cycles": cycle_fit(events, now), "status": "collecting"}
    samples = [s for s in samples if now - 7 * 86400 <= s[0] <= now]
    if len(samples) >= 1800 and now - samples[-1][0] < 3600:
        boundary = samples[len(samples) * 2 // 3][0]
        earlier = cycle_fit([e for e in events if e[0] < boundary], boundary)
        switches(earlier, samples, settings or {})
        for key in ("switch", "candidate", "reference"):
            if (
                key in earlier
                and "start" in result["cycles"]
                and "stop" in result["cycles"]
            ):
                result["cycles"][key] = earlier[key]
    if len(rows) < 600 or now - rows[-1]["time"] > 3600:
        return result
    cut = int(len(rows) * 0.7)
    rows = [dict(r, valid=False) if r.get("stage2_seen") else r for r in rows]
    base = train(Model(), rows[:cut]).thermal
    if not base.get("small"):
        return result
    blocks = []
    slow = None
    for i, (a, b) in enumerate(zip(rows, rows[1:]), 1):
        dt = b["time"] - a["time"]
        if (
            i == cut
            or not 240 <= dt <= 360
            or not a.get("valid")
            or not b.get("valid")
            or a.get("source") != b.get("source")
            or b.get("large")
            or b.get("cool")
            or a.get("mode", "heat") != "heat"
            or b.get("mode", "heat") != "heat"
            or not 0 <= b.get("small", 0) <= 1.00001
            or abs(a["air"] - b["air"]) > 2
        ):
            slow = None
            continue
        if slow is None:
            blocks.append([])
            slow = a["air"]
        blocks[-1].append(
            (i, a["air"], slow, a["outdoor"], dt, b.get("small", 0), b["air"])
        )
        slow += (a["air"] - slow) * dt / 10800
    passive = []
    for block in blocks:
        idle = 0
        for i, x, y, o, d, u, z in block:
            if idle >= 600 and not u and i < cut:
                passive.append([o - x, y - x, 1, (z - x) * 3600 / d])
            idle = 0 if u else idle + d
    result["passive"] = len(passive)
    if len(passive) < 60:
        return result
    values = np.array(passive)
    if np.ptp(values[:, 0]) < 8:
        return result
    k, l, c = np.linalg.lstsq(values[:, :3], values[:, 3], rcond=None)[0].tolist()
    if l < 0:
        k, c = np.linalg.lstsq(values[:, [0, 2]], values[:, 3], rcond=None)[0].tolist()
        l = 0.0
    if not (0.005 < k < 0.4 and 0 <= l < 5 and abs(c) < 10):
        return dict(result, status="passive fit rejected")
    result["loss"] = round(k, 4)
    scores = {}
    params = {}
    indices = {r["time"]: i for i, r in enumerate(rows[:cut])}
    kinds = ("instant", "delay", "tau2", "tau5", "tau8")
    for kind in ("baseline", *kinds, *("passive-" + key for key in kinds)):
        shifted = []
        test = []
        num = den = 0
        for block in blocks:
            mem = None
            series = []
            for j, (i, x, y, o, d, u, z) in enumerate(block):
                q, mem = deliver(kind, mem, u, d)
                if i < cut:
                    shifted.append(dict(rows[i], small=q, valid=j >= 2))
                if j < 2:
                    continue
                if i < cut:
                    num += q * ((z - x) * 3600 / d - k * (o - x) - l * (y - x) - c)
                    den += q * q
                else:
                    series.append((x, y, o, d, q, z))
            if series:
                test.append(series)
        gain = num / den if den else 0
        if kind == "baseline":
            K, L, C, G = [
                base.get(key, 0) for key in ("outdoor", "slow", "intercept", "small")
            ]
        elif not kind.startswith("passive-"):
            if kind == "instant":
                continue
            shifted_rows = [dict(r, valid=False) for r in rows[:cut]]
            for r in shifted:
                shifted_rows[indices[r["time"]]] = r
            fit = train(Model(), shifted_rows).thermal
            K, L, C, G = [
                fit.get(key, 0) for key in ("outdoor", "slow", "intercept", "small")
            ]
            if not (0.005 < K < 0.4 and 0 <= L < 5 and abs(C) < 10 and 0.5 < G < 15):
                continue
        elif den < 40 or not 0.5 < gain < 15:
            continue
        else:
            K, L, C, G = k, l, c, gain
        params[kind] = [K, L, C, G]
        errors = {30: [], 60: [], 180: []}
        active = 0
        for series in test:
            for j in range(0, len(series) - 5, 3):
                x, y = series[j][:2]
                heat = 0
                for n, (_, _, o, d, q, z) in enumerate(series[j : j + 36], 1):
                    heat += q
                    x, y = (
                        x + (K * (o - x) + L * (y - x) + C + G * q) * d / 3600,
                        y + (x - y) * d / 10800,
                    )
                    if n in (6, 12, 36):
                        errors[n * 5].append(x - z)
                        if n == 12 and heat > 0.5:
                            active += 1
        result["counts"] = [len(v) for v in errors.values()]
        if min(result["counts"]) < 12 or active < 12:
            return result
        scores[kind] = [round(mean(map(abs, v)), 4) for v in errors.values()]
    result["scores"] = scores
    baseline = scores["baseline"]
    eligible = [
        key
        for key, s in scores.items()
        if key != "baseline"
        and sum(s) < 0.95 * sum(baseline)
        and all(v <= ref + 0.01 for v, ref in zip(s, baseline))
    ]
    if eligible:
        key = min(eligible, key=lambda key: sum(scores[key]))
        result.update(winner=key, coeff=params[key], status="validated")
    else:
        result["status"] = "baseline retained"
    return result
