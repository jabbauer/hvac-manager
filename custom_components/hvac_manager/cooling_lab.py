"""Local CLI for anonymous Recorder rollups and frozen cooling scenarios."""

import argparse
import json
from dataclasses import asdict
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path

from .const import POLICY
from .cooling_replay import replay
from .inputs import HOUR
from .model import Model
from .types import ForecastSlot, Peak, Snapshot, Thermostat


def utc(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("explicit UTC offset required")
    return stamp.astimezone(UTC)


def number(x):
    if type(x) not in (int, float) or not isfinite(x):
        raise ValueError("finite number required")
    return x


def rollups(data, temperature_id, humidity_id, unit):
    """Recorder statistics_during_period with hourly means, milliseconds UTC."""
    if unit not in ("F", "C") or temperature_id == humidity_id:
        raise ValueError("distinct sensors and a known temperature unit required")
    rows = {}
    for key, entity in (("indoor_f", temperature_id), ("indoor_rh", humidity_id)):
        for item in data[entity]:
            stamp = datetime.fromtimestamp(number(item["start"]) / 1000, UTC)
            if (
                stamp.minute
                or stamp.second
                or stamp.microsecond
                or number(item["end"]) - item["start"] != 3600000
            ):
                raise ValueError("expected hourly data")
            row = rows.setdefault(stamp, {})
            if key in row:
                raise ValueError("duplicate sensor hour")
            value = item["mean"]
            if value is not None:
                value = number(value)
                if key == "indoor_f" and unit == "C":
                    value = value * 1.8 + 32
                if key == "indoor_rh" and not 0 <= value <= 100:
                    raise ValueError("invalid humidity")
            row[key] = value
    return {
        "kind": "retrospective_hourly_means",
        "units": {"indoor_f": "F", "indoor_rh": "%"},
        "hours": [
            {
                "start": t.isoformat(),
                "end": (t + HOUR).isoformat(),
                "available_at": None,
                "quality": "aggregate"
                if None not in (row.get("indoor_f"), row.get("indoor_rh"))
                else "partial",
                "indoor_f": row.get("indoor_f"),
                "indoor_rh": row.get("indoor_rh"),
            }
            for t, row in sorted(rows.items())
        ],
    }


def common_choice(results, start):
    """Maximize the smallest saving across both solvers and both paths."""
    if any(not r["reference"] for r in results.values()):
        return {"status": "unavailable"}
    groups = {
        step: {(q["lead_minutes"], q["offset_f"]): q for q in r.pop("qualifying")}
        for step, r in results.items()
    }
    best = {"status": "reference", "minimum_savings": 0}
    for key in sorted(set.intersection(*(set(g) for g in groups.values()))):
        saving = min(g[key]["minimum_savings"] for g in groups.values())
        if saving > best["minimum_savings"] + 1e-9:
            best = {
                "status": "precool",
                "minimum_savings": saving,
                "lead_minutes": key[0],
                "offset_f": key[1],
                "effective_start": (start - key[0] * HOUR / 60).isoformat(),
                "by_step_minutes": {step: g[key] for step, g in groups.items()},
            }
    return best


def report(data):
    """Frozen inputs only. No inferred forecast issues or price revisions."""
    if data["kind"] not in ("synthetic", "as_of") or data["units"] != [
        "F",
        "%",
        "USD/kWh",
        "kW",
        "minutes",
    ]:
        raise ValueError("expected a frozen cooling scenario with explicit units")
    now, start, end = map(utc, (data["now"], data["event_start"], data["event_end"]))
    slots = []
    quotes = {}
    for row in data["hours"]:
        t = utc(row["start"])
        supply, delivery = row.get("supply"), row.get("delivery")
        price = (
            None if None in (supply, delivery) else number(supply) + number(delivery)
        )
        if row.get("price_available_at"):
            quotes[t] = utc(row["price_available_at"])
        slots.append(
            ForecastSlot(
                t,
                t + HOUR,
                number(row["outdoor_f"]),
                number(row["outdoor_rh"]),
                price=price,
                weather_issue=utc(row["weather_issue"])
                if row.get("weather_issue")
                else None,
                weather_retrieved=utc(row["weather_available_at"])
                if row.get("weather_available_at")
                else None,
            )
        )
        if not row.get("weather_available_at") or row.get("quality") != "valid":
            raise ValueError("valid weather availability required")
    peaks = []
    for i, p in enumerate(data["declarations"]):
        declared = utc(p["declared"])
        if declared > now or (p.get("released") and utc(p["released"]) <= now):
            continue
        peaks.append(
            Peak(
                str(i),
                utc(p["start"]),
                utc(p["end"]),
                utc(p["protect_from"]),
                ("declared",),
                declared,
            )
        )
    if data["unrestricted"] is not True:
        raise ValueError(
            "explicit clearance for doors, holds and manual overrides required"
        )
    snap = Snapshot(
        now,
        1,
        Thermostat("cool", data["action"]),
        number(data["indoor_f"]),
        number(data["indoor_rh"]),
        None,
        None,
        (False, False),
        tuple(slots),
        peaks=tuple(peaks),
        intended_mode="cool",
    )
    settings = {
        **POLICY,
        **{
            k: number(data[k])
            for k in (
                "ac_kw",
                "cycle_minutes",
                "off_minutes",
                "deadband",
                "action_minutes",
                "run_on_minutes",
            )
        },
    }
    if settings["run_on_minutes"] < 0 or settings["deadband"] <= 0:
        raise ValueError("invalid equipment")
    model = Model(
        **{
            k: {name: number(v) for name, v in data[k].items()}
            for k in ("thermal", "moisture", "errors")
        }
    )
    results = {}
    for step in (5, 1):
        trial = replay(
            snap,
            model,
            settings,
            tuple(map(number, data["bounds"])),
            start,
            end,
            number(data["target"]),
            quotes,
            step_minutes=step,
            max_rh=number(data["max_rh"]),
        )
        results[str(step)] = asdict(trial)
        if trial.selected:
            results[str(step)]["effective_start"] = (
                (start - trial.selected.lead_minutes * HOUR / 60).isoformat()
                if trial.selected.lead_minutes
                else None
            )
    return {
        "kind": data["kind"],
        "now": now.isoformat(),
        "event_start": start.isoformat(),
        "event_end": end.isoformat(),
        "recovery_end": (end + 6 * HOUR).isoformat(),
        "common_choice": common_choice(results, start),
        "by_step_minutes": results,
        "same_selection": len(
            {
                (
                    r["status"],
                    (r["selected"] or {}).get("lead_minutes"),
                    (r["selected"] or {}).get("offset_f"),
                )
                for r in results.values()
            }
        )
        == 1,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    imports = commands.add_parser("import-rollups")
    imports.add_argument("temperature_id")
    imports.add_argument("humidity_id")
    imports.add_argument("unit", choices=["F", "C"])
    for sub in (imports, commands.add_parser("report")):
        sub.add_argument("input", type=Path)
    args = parser.parse_args()
    try:
        data = json.loads(args.input.read_text(encoding="utf-8-sig"))
        result = (
            report(data)
            if args.command == "report"
            else rollups(data, args.temperature_id, args.humidity_id, args.unit)
        )
        print(json.dumps(result, allow_nan=False, indent=2))
    except (
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        ArithmeticError,
        OSError,
    ) as exc:
        parser.error(f"invalid {args.command} input ({type(exc).__name__})")


if __name__ == "__main__":
    main()
