"""Validate dated PJM supply before accepting a combined day-ahead quote."""

from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .const import CHICAGO, DEFAULTS
from .inputs import HOUR, MINUTE, hour, number, timestamp
from .rates import day_ahead, dollars

EASTERN = ZoneInfo("America/New_York")
GRACE = 6 * MINUTE


def starts(day):
    first, end = (
        datetime.combine(day + timedelta(days=i), time.min, CHICAGO).astimezone(UTC)
        for i in (0, 1)
    )
    return [first + i * HOUR for i in range((end - first) // HOUR)]


def _rows(rows, *, date=None, node=None):
    values, bad = {}, set()
    invalid = not isinstance(rows, (list, tuple))
    for row in () if invalid else rows:
        if not isinstance(row, dict):
            invalid = True
            continue
        start = timestamp(
            next(
                (
                    row[k]
                    for k in ("start_utc", "interval_start", "start", "datetime")
                    if k in row
                ),
                None,
            )
        )
        if (
            start is None
            or start != hour(start)
            or (date and start.astimezone(CHICAGO).date() != date)
        ):
            invalid = True
            continue
        value = number(row.get("price", row.get("lmp", row.get("value"))))
        if (
            value is None
            or (node and str(row.get("pnode_id", node)) != node)
            or ("start_local" in row and timestamp(row["start_local"]) != start)
            or (start in values and values[start] != value)
        ):
            bad.add(start)
        values[start] = value
    return {t: v for t, v in values.items() if t not in bad}, bad, invalid


def _matches(h, supply, combined):
    # Verify the existing AC template at its displayed precision. Never generate a quote.
    delivery = (
        4.401
        if 6 <= h < 13
        else 11.654
        if 13 <= h < 19
        else 4.117
        if 19 <= h < 21
        else 3.291
    )
    return combined == round(round(supply, 4) / 10 + delivery, 3)


def polling_evidence(hass, registry, entity_id):
    """Resolve evidence from the live registry owner, never from sensor attributes."""
    if not entity_id:
        return None
    row = registry.async_get(entity_id)
    if not row or row.platform != "pjm" or not row.config_entry_id or row.disabled_by:
        return None
    entry = hass.config_entries.async_get_entry(row.config_entry_id)
    runtime = getattr(entry, "runtime_data", None)
    prices = getattr(runtime, "prices", None)
    if not isinstance(prices, dict) or not runtime.is_set():
        return None
    data = prices.get(entity_id)
    generation = getattr(runtime, "generation", None)
    if not isinstance(data, dict) or not generation:
        return None
    zone = entry.options.get("zone", entry.data.get("zone"))
    if (
        entry.domain != "pjm"
        or entry.options.get("polling") != "optimized"
        or row.unique_id != f"pjm_da_hrl_lmp_{zone}"
        or data.get("entry") != row.config_entry_id
        or data.get("entity") != entity_id
        or data.get("generation") != generation
        or data.get("zone") != zone
    ):
        return None
    return data


def _heartbeat(now, success, raw, evidence):
    """Use only a locally reproducible deadline for the isolated future gap."""
    fallback = success + 2 * GRACE
    local = success.astimezone(CHICAGO)
    if (
        not isinstance(evidence, dict)
        or evidence.get("version") != 1
        or evidence.get("policy") != "optimized"
        or evidence.get("failed") is not False
        or evidence.get("as_of") != raw.get("as_of")
        or evidence.get("zone") != raw.get("zone")
        or evidence.get("day") != local.date().isoformat()
        or local.date() != now.astimezone(CHICAGO).date()
        or local.hour >= 11
        or success > now
    ):
        return fallback
    due = min(
        success + 30 * MINUTE,
        local.replace(hour=11, minute=0, second=0, microsecond=0).astimezone(UTC),
    )
    if timestamp(evidence.get("due")) != due:
        return fallback
    return due + 7 * MINUTE


def validate(
    now, combined, raw, combined_at, raw_at, settings, previous=None, *, evidence=None
):
    """Return (planner quotes, masked, dashboard coverage, propagation start times)."""
    source = settings.get("raw_da")
    local = now.astimezone(CHICAGO)
    today = local.date()
    installed = source == DEFAULTS["raw_da"]
    pair = (source, settings.get("day_ahead"))
    if previous and previous.get("pair") != pair:
        previous = None
    if not source or (
        not installed
        and "hourly_prices" not in raw
        and "lmp_day" not in raw
        and not (previous or {}).get("dated")
    ):
        quotes, masked = day_ahead(now, combined, raw, combined_at, raw_at)
        return quotes, masked, None, {}
    day = starts(today)
    selected = settings.get("day_ahead")
    template = installed and selected == DEFAULTS["day_ahead"]
    success = timestamp(raw.get("as_of")) if "as_of" in raw or installed else raw_at
    dated = next(
        (
            combined[k]
            for k in ("forecast", "prices", "data", "hourly_prices")
            if k in combined
        ),
        None,
    )
    explicit, invalid_prices, broken = _rows(dated if dated is not None else [])
    combined_day = next(
        (
            combined[k]
            for k in ("date", "delivery_date", "forecast_date")
            if k in combined
        ),
        combined_at.astimezone(CHICAGO).date().isoformat() if combined_at else None,
    )
    raw_day = raw.get("lmp_day", raw.get("delivery_date", raw.get("date")))
    node = "33092371" if installed else str(raw.get("pnode_id", ""))
    wrong_node = str(raw.get("pnode_id", node)) != node or (
        installed and raw.get("zone", "COMED") != "COMED"
    )
    raw_ok = raw_day == today.isoformat()
    combined_ok = combined_day == today.isoformat() or (
        dated is not None
        and not any(
            key in combined for key in ("date", "delivery_date", "forecast_date")
        )
        and any(t in explicit for t in day)
    )
    yesterday = today - timedelta(days=1)
    raw_date = yesterday if raw_day == yesterday.isoformat() else today
    supply, invalid_supply, malformed = _rows(
        raw.get("hourly_prices"), date=raw_date, node=node
    )
    bad_source = (
        not raw
        or wrong_node
        or not success
        or success > now + MINUTE
        or raw.get("price_stale") is True
    )
    if not raw_ok or bad_source:
        supply = {}
    quotes, reasons, raw_missing, unverified, confirmed = {}, {}, [], {}, {}
    masked = False
    for start in day:
        civil = start.astimezone(CHICAGO)
        h = civil.hour
        repeated = (
            civil.replace(fold=0).utcoffset() != civil.replace(fold=1).utcoffset()
        )
        value = explicit.get(start)
        if (
            start not in explicit
            and start not in invalid_prices
            and combined_ok
            and not repeated
            and dated is None
        ):
            value = number(combined.get(f"h{h}"))
        if start not in supply:
            masked |= value is not None
            raw_missing.append(start)
            reason = (
                "source_unavailable"
                if bad_source
                else "wrong_date"
                if not raw_ok
                else "invalid_supply"
                if start in invalid_supply
                else "missing_supply"
            )
        elif value is None or not combined_ok:
            reason = (
                "ambiguous_hour" if repeated and dated is None else "missing_combined"
            )
        elif template and not _matches(h, supply[start], value):
            reason = "combined_mismatch"
        elif not template and (
            not combined_at
            or not raw_at
            or (
                combined_at < raw_at
                and (previous or {}).get("confirmed", {}).get(start)
                != (supply[start], value)
            )
        ):
            reason = "combined_unverified"
        else:
            confirmed[start] = (supply[start], value)
            quotes[start] = dollars(value)
            reason = "published"
        reasons[start] = reason
        if start in supply and start not in quotes:
            unverified[start] = (previous or {}).get(start, now)
    missed = [t for t in day if t not in quotes]
    rolling = now < day[0] + GRACE and (
        raw_day == yesterday.isoformat()
        or (
            raw_ok
            and (
                combined_day == yesterday.isoformat()
                or (
                    template
                    and combined_at
                    and raw_at
                    and combined_at < raw_at
                    and unverified
                )
            )
            and not set(raw_missing).difference([day[-1]])
        )
    )
    # PJM stops refetching after completion. Only incomplete curves need a polling heartbeat.
    stalled = bool(raw_missing) and (not success or now - success > 2 * GRACE)
    if (
        success
        and raw_missing == missed == [day[-1]]
        and day[-1] > hour(now)
        and day[-1].astimezone(EASTERN).date() > today
        and raw.get("price_stale") is False
        and all(t in supply for t in day[:-1])
    ):
        stalled = now > _heartbeat(now, success, raw, evidence)
    defect = bool(invalid_supply or invalid_prices or malformed or broken or wrong_node)
    if rolling and raw and combined and not defect and (not bad_source):
        status = "synchronizing"
    elif (
        bad_source or defect or stalled or not raw_ok or not combined_ok or not combined
    ):
        status = "unexpected_gap"
    elif not missed:
        status = "complete"
    elif raw_missing:
        if (
            missed == [day[-1]]
            and day[-1] > hour(now)
            and day[-1].astimezone(EASTERN).date() > today
        ):
            status = (
                "pending"
                if local.hour < 13
                else "delayed"
                if local.hour < 14
                else "overdue"
            )
        else:
            status = "unexpected_gap"
    else:
        status = "combined_unverified"
    warn = status in ("unexpected_gap", "overdue") or (
        status == "combined_unverified"
        and any(now - t >= GRACE for t in unverified.values())
    )
    return (
        quotes,
        masked,
        {
            "version": 1,
            "date": today.isoformat(),
            "expected": len(day),
            "raw": len(supply),
            "usable": len(quotes),
            "status": status,
            "warning": warn,
            "retrieved": success.isoformat() if success else None,
            "missing": [int(t.timestamp()) for t in missed],
            "intervals": [[int(t.timestamp()), reasons[t], supply.get(t)] for t in day],
        },
        {"dated": True, "pair": pair, "confirmed": confirmed, **unverified},
    )


def publication_policy(now, slots, quality, coverage, *, configured, live, seen):
    """Limit only affected forecasts. Never manufacture an accounting observation."""
    result = list(slots)
    current = result[0]
    if live:
        quality["running"] = "live provisional" + (
            " · slot count unavailable"
            if "slot count unavailable" in quality["running"]
            else ""
        )
    elif configured:
        reason = quality["running"]
        waiting = (
            not seen
            and now - hour(now) < 15 * MINUTE
            and reason in ("missing", "previous billing hour")
        )
        if waiting:
            label = "awaiting first interval" + (
                " · day-ahead estimate"
                if current.da is not None
                else " · no day-ahead quote"
            )
            result[0] = replace(current, price=current.da, price_quality=label)
        else:
            label = "degraded · current average " + reason
            result[0] = replace(current, price=None, price_quality=label)
        quality["running"] = label
    if coverage and coverage["missing"]:
        status = coverage["status"]
        missing = set(coverage["missing"])
        waiting = status in ("pending", "delayed")
        label = (
            "11 PM Central · " + status + " PJM publication"
            if waiting
            else status.replace("_", " ")
        )
        estimate = False
        for i, slot in enumerate(result):
            if slot.start.timestamp() not in missing or (i == 0 and live):
                continue
            keep = (
                waiting
                and slot.price_quality == "historical estimate"
                and slot.price is not None
            )
            estimate |= keep
            result[i] = replace(
                slot,
                price=slot.price if keep else None,
                price_quality=label
                + (" · historical estimate" if keep else " · unavailable"),
            )
        quality["day_ahead"] = label + (" · historical estimate" if estimate else "")
    return tuple(result)
