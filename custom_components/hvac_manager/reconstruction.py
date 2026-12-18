"""Local import and reconstruction of separate, provenance-tagged heating totals."""

import argparse
import hashlib
import json
import os
import re
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from math import isclose
from pathlib import Path
from tempfile import NamedTemporaryFile

from .const import CHICAGO
from .inputs import HOUR, MINUTE, number, timestamp
from .storage import HISTORY_DAYS, local_cutoff

UNITS = {"runtime": "min", "electricity": "kWh", "gas": "therm", "currency": "USD"}
AMOUNTS = ("minutes", "kwh", "therms", "electric", "gas")
EVIDENCE = {"estimated": 0, "timestamped": 1}
IDENTITY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}")


def fingerprint(data):
    canonical = json.dumps(data, separators=(",", ":"), sort_keys=True, allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def normalize(row):
    required = {"id", "start", "end", "stage", "evidence", *AMOUNTS}
    if not isinstance(row, dict) or not required <= row.keys():
        raise ValueError("missing interval fields")
    if not isinstance(row["id"], str) or not IDENTITY.fullmatch(row["id"]):
        raise ValueError("invalid interval identity")
    if not all(
        isinstance(row[key], str)
        and timestamp(row[key]) is not None
        and abs(datetime.fromisoformat(row[key]).utcoffset()) <= 14 * HOUR
        for key in ("start", "end")
    ):
        raise ValueError("interval times require explicit valid offsets")
    start, end = timestamp(row["start"]), timestamp(row["end"])
    amounts = {key: number(row[key]) for key in AMOUNTS}
    if (
        not start < end
        or None in amounts.values()
        or any(amounts[key] < 0 for key in AMOUNTS[:3])
    ):
        raise ValueError("invalid interval or quantity")
    if amounts["minutes"] > (end - start) / MINUTE or (
        amounts["minutes"] == 0 and any(amounts[key] for key in AMOUNTS[1:])
    ):
        raise ValueError("runtime inconsistent with interval and amounts")
    if row["stage"] not in ("1", "2", "unknown") or row["evidence"] not in tuple(
        EVIDENCE
    ):
        raise ValueError("invalid stage or provenance")
    if type(row.get("uniform", False)) is not bool:
        raise ValueError("uniform attribution must be explicit")
    return {
        "id": row["id"],
        "start": start.isoformat(),
        "end": end.isoformat(),
        "stage": row["stage"],
        "evidence": row["evidence"],
        "uniform": row.get("uniform", False),
        **amounts,
    }


def merge_import(document, existing, history):
    """Produce one additive Store payload. Persist only after explicit approval."""
    if (
        not isinstance(document, dict)
        or document.get("schema") != 1
        or document.get("units") != UNITS
    ):
        raise ValueError("unsupported reconstruction schema or units")
    namespace = document.get("namespace")
    rows = document.get("intervals")
    if (
        not isinstance(namespace, str)
        or not IDENTITY.fullmatch(namespace)
        or not isinstance(rows, list)
    ):
        raise ValueError("invalid namespace or interval collection")

    result = deepcopy(existing)
    if "ledger" not in result and result.get("days"):
        result["legacy_days"] = result["days"]
    ledger = result.setdefault("ledger", {})
    quarantine = result.setdefault("quarantine", {})
    manifest = result.setdefault("manifest", {})
    batch = fingerprint(document)
    last_start = None
    groups = {}
    for row in rows:
        interval = normalize(row)
        if last_start is not None and interval["start"] < last_start:
            raise ValueError("intervals out of order")
        last_start = interval["start"]
        key = f"{namespace}/{interval['id']}"
        content = fingerprint(interval)
        replaces = row.get("replaces")
        if replaces is not None and (
            not isinstance(replaces, str)
            or re.fullmatch(r"[0-9a-f]{64}", replaces) is None
        ):
            raise ValueError("invalid replaced content hash")
        prior = groups.setdefault(key, {}).setdefault(content, (interval, set()))
        prior[1].add(replaces)

    for key, candidates in groups.items():
        previous = ledger.get(key)
        for content, (interval, replaces) in candidates.items():
            if previous and content in (previous["hash"], *previous.get("retired", ())):
                continue
            if len(candidates) > 1 or (
                replaces != {previous["hash"]} if previous else replaces != {None}
            ):
                quarantine[f"{key}/{content}"] = {
                    "reason": "conflicting_revision",
                    "interval": interval,
                }
                continue
            if previous and any(
                interval[field] != previous["interval"][field]
                for field in ("start", "end")
            ):
                quarantine[f"{key}/{content}"] = {
                    "reason": "conflicting_interval_identity",
                    "interval": interval,
                }
                continue
            retired = (
                [*previous.get("retired", ()), previous["hash"]] if previous else []
            )
            ledger[key] = {
                "source": namespace,
                "hash": content,
                "interval": interval,
                "retired": retired,
            }
            quarantine.pop(f"{key}/{content}", None)
    manifest[batch] = {"source": namespace, "rows": len(rows)}
    result["days"], result["unallocated"] = reconstruction_view(result, history)
    return result


def subtract(parts, occupied):
    for first, last in occupied:
        remaining = []
        for start, end in parts:
            if start >= last or first >= end:
                remaining.append((start, end))
            else:
                if start < first:
                    remaining.append((start, first))
                if last < end:
                    remaining.append((last, end))
        parts = remaining
    return parts


def conflicting_spans(entries):
    """Disputed overlaps cannot be assigned to either equally strong source."""
    disputed, involved, active = {}, set(), []
    evidence = None
    for key, record in entries:
        row = record["interval"]
        strength = row["evidence"]
        start, end = timestamp(row["start"]), timestamp(row["end"])
        if evidence != strength:
            active.clear()
        evidence = strength
        active = [
            (other_key, other, stop)
            for other_key, other, stop in active
            if stop > start
        ]
        for other_key, other, stop in active:
            exact_duplicate = all(
                row[field] == other[field]
                for field in ("start", "end", "stage", *AMOUNTS)
            )
            uniform_agreement = (
                row["uniform"]
                and other["uniform"]
                and row["stage"] == other["stage"]
                and all(
                    isclose(
                        row[field] / ((end - start) / MINUTE),
                        other[field] / ((stop - timestamp(other["start"])) / MINUTE),
                    )
                    for field in AMOUNTS
                )
            )
            if not exact_duplicate and not uniform_agreement:
                disputed.setdefault(strength, []).append((start, min(end, stop)))
                involved.update((key, other_key))
        active.append((key, row, end))
    return disputed, involved


def reconstruction_view(payload, history, *, now=None):
    """Project only dates for which observed exclusion evidence is retained."""
    boundary = timestamp(history.get("accounted_through"))
    cutoff = max(
        history.get("retained_from", ""),
        local_cutoff(now, HISTORY_DAYS) if now is not None else "",
        local_cutoff(boundary, HISTORY_DAYS) if boundary is not None else "",
    )
    first_retained = (
        datetime.combine(date.fromisoformat(cutoff), time.min, CHICAGO).astimezone(UTC)
        if cutoff
        else datetime.min.replace(tzinfo=UTC)
    )
    if "ledger" not in payload:
        return {
            day: row for day, row in payload.get("days", {}).items() if day >= cutoff
        }, {}
    # Preserve the old reconstruction as a separate legacy view for days whose
    # input covered no exact ledger timestamps.
    legacy = {
        day: row for day, row in payload.get("legacy_days", {}).items() if day >= cutoff
    }
    days, exclusions = deepcopy(legacy), {}
    occupied = [
        (timestamp(first), timestamp(last))
        for spans in history.get("observed_spans", {}).values()
        for first, last in spans
    ]
    occupied.extend(
        (timestamp(row["start"]), timestamp(row["end"]))
        for row in history.get("pending_heating", ())
    )
    summaries = history.get("summaries", {}) | history.get("daily", {})
    entries = sorted(
        (
            item
            for item in payload["ledger"].items()
            if timestamp(item[1]["interval"]["end"]) > first_retained
        ),
        key=lambda item: (
            -EVIDENCE[item[1]["interval"]["evidence"]],
            item[1]["interval"]["start"],
            item[0],
        ),
    )
    disputed, involved = conflicting_spans(entries)
    evidence = None
    for key, record in entries:
        row = record["interval"]
        if evidence != row["evidence"]:
            evidence = row["evidence"]
            occupied.extend(disputed.get(evidence, ()))
        if key in involved:
            exclusions[key] = "conflicting_overlap"
        start, end = timestamp(row["start"]), timestamp(row["end"])
        remaining = subtract([(max(start, first_retained), end)], occupied)
        if not remaining:
            exclusions.setdefault(key, "covered")
            continue
        midnight = datetime.combine(
            start.astimezone(CHICAGO).date() + timedelta(days=1), time.min, CHICAGO
        )
        clipped = remaining != [(start, end)] or end > midnight
        if clipped and (not row["uniform"] or row["minutes"] != (end - start) / MINUTE):
            exclusions[key] = "ambiguous_proration"
            continue
        for first, last in remaining:
            while first < last:
                local_date = first.astimezone(CHICAGO).date()
                next_date = datetime.combine(
                    local_date + timedelta(days=1), time.min, CHICAGO
                )
                stop = min(last, next_date.astimezone(first.tzinfo))
                share = (stop - first) / (end - start)
                day = local_date.isoformat()
                if day in legacy:
                    exclusions[key] = "legacy_reconstruction_overlap"
                    first = stop
                    continue
                bucket = days.setdefault(
                    day,
                    {
                        **dict.fromkeys(AMOUNTS, 0.0),
                        "cost": 0.0,
                        "stages": {},
                        "coverage": "separate",
                    },
                )
                for amount in AMOUNTS:
                    bucket[amount] += row[amount] * share
                bucket["cost"] = bucket["electric"] + bucket["gas"]
                bucket["stages"][row["stage"]] = (
                    bucket["stages"].get(row["stage"], 0.0) + row["minutes"] * share
                )
                if stop.isoformat() > bucket.get("through_utc", ""):
                    bucket["through_utc"] = stop.isoformat()
                    bucket["through"] = stop.astimezone(CHICAGO).isoformat()
                if day in summaries:
                    spans = history.get("observed_spans", {}).get(day, ())
                    if not spans or first < timestamp(spans[0][0]):
                        bucket["coverage"] = "separate · legacy overlap unverified"
                occupied.append((first, stop))
                first = stop
    return days, exclusions


def write_import(target, payload):
    """Replace one local JSON file atomically, including data and manifest."""
    temp = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=target.parent, delete=False
        ) as handle:
            temp = Path(handle.name)
            json.dump(payload, handle, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("document", type=Path)
    parser.add_argument("--history", required=True, type=Path)
    parser.add_argument(
        "--store",
        required=True,
        type=Path,
        help="Local copy of the reconstruction Store",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Atomically update the local Store after validation",
    )
    args = parser.parse_args()
    document = json.loads(args.document.read_text(encoding="utf-8-sig"))
    history = json.loads(args.history.read_text(encoding="utf-8-sig"))
    store = json.loads(args.store.read_text(encoding="utf-8-sig"))
    previous = store.get("data", store)
    payload = merge_import(document, previous, history.get("data", history))
    if args.apply:
        write_import(
            args.store, {**store, "data": payload} if "data" in store else payload
        )
    print(
        json.dumps(
            {
                "applied": args.apply,
                "days": payload["days"],
                "unallocated": payload["unallocated"],
                "quarantined": len(payload["quarantine"]),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
