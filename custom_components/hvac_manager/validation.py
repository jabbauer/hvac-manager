"""Prospective daily Shadow diagnostics. Never dispatch a demand."""

from statistics import median
from time import monotonic

from .calibration import calibrate
from .comparison import compare_schedules
from .inputs import HOUR, hour, number, timestamp
from .planner import schedule_grid
from .price_learning import local_time, preview_prices, validate_prices
from .supervisor import baseline
from .types import Demand


def last_average(state, now):
    """Return a combined $/kWh label only for a genuine final five-minute report."""
    if state is None:
        return None
    attrs = state.attributes
    unit = attrs.get("unit_of_measurement")
    price = number(state.state)
    seen = state.last_updated
    reported = (
        timestamp(attrs.get("interval_updated_at"))
        if "interval_updated_at" in attrs
        else seen
    )
    if (
        unit not in ("¢/kWh", "c/kWh", "$/kWh")
        or price is None
        or reported is None
        or not reported <= seen <= now
        or hour(reported) != hour(seen)
        or reported.minute < 55
        or attrs.get("restored")
    ):
        return None
    return (
        hour(reported).timestamp(),
        reported.timestamp(),
        seen.timestamp(),
        price if unit == "$/kWh" else price / 100,
    )


def recorder_closes(hass, entity, start, now):
    from homeassistant.components.recorder.history import get_significant_states

    states = get_significant_states(
        hass,
        start,
        now,
        [entity],
        significant_changes_only=False,
        include_start_time_state=False,
    )
    return [
        row for state in states.get(entity, ()) if (row := last_average(state, now))
    ]


def collect_closes(archive, now, samples):
    """Keep the last observation, withhold it until the hour has ended."""
    end = now.timestamp()
    rows = archive["hours"]
    for start, reported, seen, value in samples:
        key = str(int(start))
        # A missing day-ahead quote can still have a real observed outcome.
        # Such an hour may price a replay but never forms a forecast pair.
        row = rows.get(key, {"hour": start, "da": None, "da_at": start + 3600})
        if not start + 3300 <= reported <= seen < start + 3600 or seen > end:
            continue
        if (reported, seen) > tuple(row.get("close_stamp", ())):
            rows[key] = {**row, "close_stamp": [reported, seen], "close_average": value}
    changed = False
    if archive.get("closing_hour") != hour(now).timestamp() or samples:
        archive["closing_hour"] = hour(now).timestamp()
        for key, row in tuple(rows.items()):
            if (
                "close_average" not in row
                or row["hour"] + 3600 > end
                or row.get("blocked")
            ):
                continue
            if "final" in row and row.get("label_source") != "last_average":
                continue
            if row.get("final") != row["close_average"]:
                rows[key] = {
                    **row,
                    "final": row["close_average"],
                    "final_at": row["hour"] + 3600,
                    "label_source": "last_average",
                }
                changed = True
    return changed


def replay(snap, model, settings, gas, bounds, origin, deadline):
    """Create comparable as-issued load profiles even on continuously occupied days."""
    if (
        not origin
        or snap.hold
        or snap.ready
        or settings.get("manual_off")
        or snap.intended_mode not in ("heat", "cool")
        or any(d is not False for d in snap.doors)
        or origin["hour"] != hour(snap.now).timestamp()
        or origin["decision_at"] > snap.now.timestamp()
    ):
        return None
    demand = baseline(snap, settings, bounds)
    if demand.mode != snap.intended_mode or demand.target is None:
        return None
    direction = 1 if demand.mode == "heat" else -1
    step = max(snap.thermostat.step, 1)
    grid = schedule_grid(snap, hour(snap.now) + 5 * HOUR)
    alternatives = {}
    for i in range(5):
        start = hour(snap.now) + i * HOUR
        for sign in (1, -1):
            target = demand.target + sign * direction * step
            if sign < 0 and (settings.get("presence") or {}).get("recovery_enabled"):
                continue
            changes = {
                t: Demand(demand.mode, target, reason="preparation")
                for t in grid[:-1]
                if start <= t < start + HOUR
            }
            if changes:
                alternatives[f"shift-{i}-{sign}"] = changes
    profiles = {}
    result = compare_schedules(
        snap,
        model,
        settings,
        gas,
        bounds,
        alternatives,
        occupied=demand,
        deadline=deadline,
        capture_profiles=profiles,
    )
    if result.partial or "reference" not in profiles or len(profiles) < 2:
        return None
    return {
        "at": snap.now.timestamp(),
        "origin": origin,
        "profiles": list(profiles.values()),
        "kind": "daily_shadow",
        "prices": [
            (s.start.timestamp(), s.price, s.da, s.price_quality)
            for s in snap.forecasts
            if s.start < result.horizon
        ],
    }


def due(data, calls, now, origin):
    previous = data.get("diagnostics", {})
    last = previous.get("checked", 0)
    new = [c for c in reversed(calls) if c["complete"] and c["points"][-1]["at"] > last]
    fit = (
        not last
        or now.timestamp() - last >= 86400
        or len(new) >= 5
        or any(c["verified_fractions"].get("2", 0) > 0 for c in new)
    )
    local = local_time(now.timestamp())
    daily = bool(
        origin
        and local.date().isoformat() not in data["episodes"]
        and now.timestamp() - data.get("replay_attempt", 0) >= 3600
    )
    return fit, daily


def run_checks(snap, model, settings, gas, bounds, evidence, fit, daily):
    start = monotonic()
    now = snap.now.timestamp()
    report = None
    if fit:

        def expired():
            return monotonic() >= start + 6

        calibration = {"status": "inactive", "reason": "unsupported_conditions"}
        if snap.intended_mode == "heat" and None not in (snap.indoor, snap.outdoor):
            _, calibration = calibrate(
                evidence["calls"],
                evidence["observations"],
                gap=snap.indoor - snap.outdoor,
                as_of=now,
                source=settings.get("stage_source"),
                expired=expired,
            )
        _, prices = validate_prices(
            evidence["hourly"], evidence["episodes"], now, expired
        )
        prices.update(preview_prices(evidence["hourly"], now, expired))
        # Retain a cold-weather diagnostic even during mild weeks. Refit from
        # the archive at a representative high-fire temperature difference.
        rare = [
            c
            for c in evidence["calls"]
            if c["complete"]
            and c["source"] == settings.get("stage_source")
            and c["points"][-1]["at"] < now
            and c["verified_fractions"].get("2", 0) > 0
            and None not in (c["points"][0]["air"], c["points"][0]["outdoor"])
        ]
        if rare and not expired():
            gap = median(
                c["points"][0]["air"] - c["points"][0]["outdoor"] for c in rare
            )
            _, cold = calibrate(
                evidence["calls"],
                evidence["observations"],
                gap=gap,
                as_of=now,
                source=settings.get("stage_source"),
                expired=expired,
            )
            calibration["cold_stage_2"] = {
                "gap": gap,
                "training": cold["training_calls"]["2"],
                "holdout": cold.get("holdout_stage_calls", {}).get("2"),
                "reason": cold.get("stage_status", {}).get("2") or cold.get("reason"),
            }
        report = {"checked": now, "calibration": calibration, "prices": prices}
    episode = (
        replay(snap, model, settings, gas, bounds, evidence["origin"], start + 9)
        if daily and monotonic() < start + 8
        else None
    )
    return report, episode
