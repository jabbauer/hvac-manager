"""Common, correlated weather/response/price scenarios for shortlisted Shadow plans."""

from dataclasses import replace
from datetime import datetime, time
from math import ceil, sqrt
from random import Random
from statistics import mean
from time import monotonic
from types import SimpleNamespace

from .comparison import compare_schedules, economic_shortlist, economic_winner
from .const import CHICAGO
from .inputs import HOUR, hour, number
from .price_learning import HOUR_SECONDS, local_time, unambiguous

SCENARIO_COUNT = 20
BLOCK_HOURS = 4
SCENARIO_HOLDOUT_DAYS = 14
RISK_WEIGHT = 0.25


def joint_residuals(hourly, weather):
    prices = {row["hour"]: row for row in hourly}
    for row in weather:
        stamp = row["hour"]
        value = prices.get(stamp, {})
        issued, observed, thermal_at = (
            number(row.get(key)) for key in ("issued", "observed_at", "thermal_at")
        )
        finalized = number(value.get("final_at"))
        outdoor, thermal, estimate, actual = (
            number(item)
            for item in (
                row.get("weather"),
                row.get("thermal"),
                row.get("price_estimate"),
                value.get("final"),
            )
        )
        if (
            None
            in (
                issued,
                observed,
                thermal_at,
                finalized,
                outdoor,
                thermal,
                estimate,
                actual,
            )
            or not issued < stamp <= observed < stamp + HOUR_SECONDS
            or min(thermal_at, finalized) < stamp + HOUR_SECONDS
            or not unambiguous(stamp)
        ):
            continue
        yield {
            "hour": stamp,
            "weather": outdoor,
            "thermal": thermal,
            "price": actual - estimate,
            "known_at": max(finalized, observed, thermal_at),
        }


def available_samples(samples, as_of):
    return (
        row
        for row in samples
        if row["hour"] < row["known_at"] < as_of
        and all(
            number(row.get(field)) is not None
            for field in ("weather", "thermal", "price")
        )
    )


def scenario_holdout_start(samples, as_of):
    # Use available joint evidence to reserve the most recent local dates.
    # Historical simulated decisions are only required for learned prices.
    days = sorted(
        {local_time(row["hour"]).date() for row in available_samples(samples, as_of)}
    )
    if len(days) < SCENARIO_HOLDOUT_DAYS:
        return None
    return datetime.combine(
        days[-SCENARIO_HOLDOUT_DAYS], time.min, tzinfo=CHICAGO
    ).timestamp()


def supported_blocks(samples, *, as_of, holdout_start):
    if holdout_start is None:
        return ()
    unique = {
        row["hour"]: row
        for row in available_samples(samples, as_of)
        if holdout_start <= row["hour"]
    }
    if len({local_time(stamp).date() for stamp in unique}) < SCENARIO_HOLDOUT_DAYS:
        return ()
    chunks, current = [], []
    previous = None
    for stamp, row in sorted(unique.items()):
        if previous is not None and stamp - previous != HOUR_SECONDS:
            current.clear()
        previous = stamp
        current.append(tuple(row[field] for field in ("weather", "thermal", "price")))
        if len(current) == BLOCK_HOURS:
            chunks.append(tuple(current))
            current.clear()
    return tuple(chunks)


def scenario(snap, settings, horizon, blocks, rng):
    by_hour = {}
    stamp = hour(snap.now)
    while stamp < horizon:
        for residual in rng.choice(blocks):
            if stamp >= horizon:
                break
            by_hour[stamp] = residual
            stamp += HOUR
    forecast = []
    for slot in snap.forecasts:
        if slot.start in by_hour:
            weather, _, price = by_hour[slot.start]
            slot = replace(
                slot,
                temperature=slot.temperature + weather
                if slot.temperature is not None
                else None,
                price=slot.price + price if slot.price is not None else None,
            )
        forecast.append(slot)
    return replace(snap, forecasts=tuple(forecast)), {
        **settings,
        "_shadow_thermal_residuals": {
            stamp: offset[1] for stamp, offset in by_hour.items()
        },
    }


def rank_scenarios(
    snap,
    deterministic,
    model,
    settings,
    gas,
    bounds,
    occupied,
    schedules,
    samples,
    holdout_start,
    deadline,
    cancelled,
    *,
    count=SCENARIO_COUNT,
    seed=7301,
    price_training_cutoff=None,
):
    if not 20 <= count <= 50:
        raise ValueError("Shadow scenarios must use 20–50 common draws")
    as_of = snap.now.timestamp()
    if holdout_start is None:
        holdout_start = scenario_holdout_start(samples, as_of)
    if price_training_cutoff is not None and (
        holdout_start is None or price_training_cutoff > holdout_start
    ):
        holdout_start = price_training_cutoff
    blocks = supported_blocks(samples, as_of=as_of, holdout_start=holdout_start)
    shortlist = economic_shortlist(deterministic.candidates, deterministic.chosen)
    detail = {
        "status": "unavailable",
        "reason": "insufficient_aligned_held_out_blocks",
        "blocks": len(blocks),
        "completed": 0,
        "requested": count,
        "seed": seed,
        "holdout_start": holdout_start,
        "price_training_cutoff": price_training_cutoff,
        "candidates": {},
    }
    if deterministic.partial or len(shortlist) < 2:
        return deterministic, {
            **detail,
            "reason": "incomplete_or_incomparable_shortlist",
        }
    if len(blocks) < count:
        return deterministic, detail
    names = {row.name: row for row in shortlist}
    alternatives = {name: schedules[name] for name in names if name != "reference"}
    costs = {name: [] for name in names}
    successes = dict.fromkeys(names, 0)
    rng = Random(seed)
    for _ in range(count):
        if (cancelled is not None and cancelled.is_set()) or monotonic() >= deadline:
            return deterministic, {**detail, "reason": "scenario_budget"}
        snapshot, adjusted = scenario(
            snap, settings, deterministic.horizon, blocks, rng
        )
        result = compare_schedules(
            snapshot,
            model,
            adjusted,
            gas,
            bounds,
            alternatives,
            occupied=occupied,
            fixed_horizon=deterministic.horizon,
            deadline=deadline,
            cancelled=cancelled,
        )
        results = {row.name: row for row in result.candidates}
        if result.partial or set(results) != set(names):
            return deterministic, {**detail, "reason": "scenario_budget"}
        if any(
            row.cost is None
            or not row.coverage.get("nominal_complete")
            or not row.coverage.get("conservative_complete")
            for row in results.values()
        ):
            return deterministic, {
                **detail,
                "reason": "incomplete_scenario_cost_or_thermal_coverage",
            }
        for name, row in results.items():
            costs[name].append(row.cost)
            successes[name] += int(
                row.nominal_ready and row.conservative_ready and row.savings is not None
            )
        detail["completed"] += 1
    ranking = []
    for name, row in names.items():
        average = mean(costs[name])
        worst = mean(sorted(costs[name], reverse=True)[: ceil(count / 10)])
        downside = worst - average
        score = average + RISK_WEIGHT * downside
        success = successes[name] / count
        z2 = 1.96**2
        center = (success + z2 / (2 * count)) / (1 + z2 / count)
        width = (
            1.96
            * sqrt(success * (1 - success) / count + z2 / (4 * count**2))
            / (1 + z2 / count)
        )
        detail["candidates"][name] = {
            "nominal_cost": row.cost,
            "mean_cost": average,
            "worst_decile_cost": worst,
            "downside": downside,
            "risk_score": score,
            "successes": successes[name],
            "success": success,
            "success_95": (max(0, center - width), min(1, center + width)),
        }
        if success >= 0.9:
            ranking.append(
                SimpleNamespace(
                    name=name,
                    cost=score,
                    savings=0.0,
                    comfort_deviation=row.comfort_deviation,
                    transitions=row.transitions,
                )
            )
    if not ranking:
        rows = tuple(
            replace(
                row,
                savings=None,
                reasons=(*row.reasons, "scenario_success_below_90_percent"),
            )
            for row in deterministic.candidates
        )
        return replace(
            deterministic,
            chosen="reference",
            candidates=rows,
            disposition="risk_unqualified",
        ), {
            **detail,
            "reason": "no_schedule_meets_scenario_success",
        }
    selected = economic_winner(ranking).name
    return replace(deterministic, chosen=selected), {
        **detail,
        "status": "active",
        "reason": None,
        "selected": selected,
    }
