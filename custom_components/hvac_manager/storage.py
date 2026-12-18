"""Integration-owned HA Stores and bounded retained data."""

import asyncio
from copy import deepcopy
from dataclasses import asdict
from datetime import timedelta

from homeassistant.helpers.storage import Store

from .const import CHICAGO, DOMAIN
from .inputs import timestamp
from .types import Command, ControlState, Demand, Hold, Peak, Ready

DETAILED_DAYS = 35
HISTORY_DAYS = 365


def local_cutoff(now, days):
    return (now.astimezone(CHICAGO).date() - timedelta(days=days - 1)).isoformat()


def record_observed_span(history, day, start, end):
    days = history.setdefault("observed_spans", {})
    spans = days.setdefault(day, [])
    if spans and spans[-1][1] == start:
        spans[-1][1] = end
    else:
        spans.append([start, end])


async def save_store(store, data):
    """Let an atomic write already in progress finish before worker cleanup."""
    write = asyncio.create_task(store.async_save(data))
    try:
        await asyncio.shield(write)
    except asyncio.CancelledError:
        await write
        raise


def control_from(data):
    values = dict(data)
    for key in ("acknowledged", "pending"):
        if record := values.get(key):
            values[key] = Command(
                record["id"],
                Demand(**record["demand"]),
                timestamp(record["deadline"]),
                record["retry"],
            )
    for key, cls, dates in (
        ("hold", Hold, ("end", "started")),
        ("ready", Ready, ("time",)),
    ):
        if record := values.get(key):
            values[key] = cls(
                **{k: timestamp(v) if k in dates else v for k, v in record.items()}
            )
    values["peaks"] = tuple(peak_from(row) for row in values.get("peaks", ()))
    values["released"] = {
        k: timestamp(v) for k, v in values.get("released", {}).items()
    }
    return ControlState(**values)


def peak_from(row):
    return Peak(
        row["id"],
        timestamp(row["start"]),
        timestamp(row["end"]),
        timestamp(row["protect_from"]),
        tuple(row["sources"]),
        timestamp(row["declared"]),
    )


class Records:
    def __init__(self, hass, entry_id):
        self.critical = Store(
            hass, 1, f"{DOMAIN}.{entry_id}.control", atomic_writes=True
        )
        self.data = Store(hass, 1, f"{DOMAIN}.{entry_id}.history", atomic_writes=True)
        self.backfill = Store(
            hass, 1, f"{DOMAIN}.{entry_id}.heating_backfill", atomic_writes=True
        )
        self.history = {}
        self.heating_backfill = {}

    async def load(self):
        control = control_from(await self.critical.async_load() or {})
        self.history = await self.data.async_load() or {}
        self.heating_backfill = await self.backfill.async_load() or {}
        return control

    async def save_control(self, control):
        await save_store(self.critical, asdict(control))

    async def save(self):
        await save_store(self.data, deepcopy(self.history))

    async def remove(self):
        await self.critical.async_remove()
        await self.data.async_remove()
        await self.backfill.async_remove()


def append_decision(history, item):
    decisions = history.setdefault("decisions", [])
    decisions.append(item)
    del decisions[:-100]


def append_observation(history, item):
    rows = history.setdefault("observations", [])
    rows.append(item)
    cutoff = item["time"] - 30 * 86400
    first = next((i for i, row in enumerate(rows) if row["time"] >= cutoff), len(rows))
    del rows[: max(first, len(rows) - 9000)]


def keep_daily(history, section, key, value, limit):
    days = history.setdefault(section, {})
    days[key] = value
    for old in sorted(days)[:-limit]:
        del days[old]
