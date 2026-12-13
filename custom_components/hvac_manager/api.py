"""Permission-checked WebSocket view and scoped manager actions."""

from dataclasses import asdict, replace
from datetime import UTC, datetime
from functools import partial

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import CHICAGO, DEFAULTS, DOMAIN, SIGNAL_SNAPSHOT
from .inputs import HOUR, MINUTE, timestamp
from .types import Hold, Ready

ENTRY = vol.Optional("entry_id")
TARGET = vol.All(vol.Coerce(float), vol.Range(min=45, max=95))
SCHEMAS = {
    "set_hold": {
        vol.Required("target"): TARGET,
        vol.Optional("duration"): vol.All(
            vol.Coerce(float), vol.Range(min=5, max=1440)
        ),
        vol.Optional("tag", default="temporary"): vol.In(("temporary", "learn")),
    },
    "set_ready_by": {vol.Required("target"): TARGET, vol.Required("time"): str},
    "resume": {
        vol.Optional("release_manual_off", default=False): bool,
        vol.Optional("mode"): vol.In(("heat", "cool", "heat_cool", "auto")),
    },
    "release_peak": {vol.Required("event_id"): str},
    "undo_learning": {vol.Required("change_id"): str},
}


def manager_for(hass, entry_id=None):
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state == ConfigEntryState.LOADED and entry_id in (
            None,
            entry.entry_id,
        ):
            if not entry.runtime_data.closed:
                return entry.runtime_data
    return None


def view(manager):
    snap, ctl = manager.snapshot, manager.control
    actual = asdict(replace(snap, forecasts=()))
    for key in ("context", "parent", "user"):
        actual["thermostat"].pop(key)
    plan = (
        manager.plan
        if manager.plan and manager.plan.revision == snap.revision
        else None
    )
    events = [
        dict(
            asdict(peak),
            released=peak.id in ctl.released,
            late=peak.declared > peak.protect_from,
        )
        for peak in ctl.peaks
    ]
    totals = manager.metrics.totals(snap.now, manager.prices)
    rows = manager.records.history.get("observations", ())[-288:]
    return {
        "schema_version": 1,
        "entry_id": manager.entry.entry_id,
        "mode": ctl.mode,
        "status": manager.status,
        "actual": actual,
        "plan": asdict(plan) if plan else None,
        "forecast": [asdict(slot) for slot in snap.forecasts],
        "peaks": events,
        "fault": ctl.fault,
        "manual_off": ctl.manual_off,
        "owned_pause": ctl.owned_pause,
        "pending": asdict(ctl.pending) if ctl.pending else None,
        "acknowledged": asdict(ctl.acknowledged) if ctl.acknowledged else None,
        "history": [
            {
                k: row.get(k)
                for k in (
                    "time",
                    "air",
                    "rh",
                    "outdoor",
                    "target",
                    "action",
                    "prediction_error",
                )
            }
            for row in rows
        ],
        "model": {
            "version": manager.model.version,
            "errors": manager.model.errors,
            "heating": manager.model.supports("heat"),
            "cooling": manager.model.supports("cool"),
            "moisture": "fitted"
            if manager.model.moisture
            else "persistence · low confidence",
        },
        "learning": {
            "preferences": manager.learning.preferences,
            "changes": [
                {k: change[k] for k in ("id", "key", "at")}
                for change in manager.learning.changes
            ],
        },
        "totals": totals,
        "stage_recovery": manager.metrics.stage_recovery.summary(snap.now),
        "heating_backfill": manager.records.heating_backfill.get("days", {}),
        "planning_time_zone": "America/Chicago",
        "observed_actions": totals.get("minutes", {}),
        "commissioning": {
            "ownership_verified": bool(manager.settings.get("ownership_verified")),
            "peak_verified": bool(manager.settings.get("peak_verified")),
            "fan_auto_available": "auto" in snap.thermostat.fan_modes,
            "run_on_verified": manager.settings.get("run_on_minutes") is not None,
            "masked_price": manager.masked_price,
        },
        "rates": {
            "current_running": manager.prices.realtime,
            "current_expected": manager.prices.expected,
            "last_complete": manager.prices.final_hour,
            "hourly_error": manager.prices.error,
            "gas_price": str(manager.gas_price)
            if manager.gas_price is not None
            else None,
            "gas": [row.view() for row in manager.gas_rows],
            "gas_future": [
                row.view()
                for row in manager.gas_versions
                if row.effective_from > snap.now.astimezone(CHICAGO).date()
            ],
        },
    }


def authorize_view(hass, connection, msg):
    manager = manager_for(hass, msg.get("entry_id"))
    if manager is None:
        connection.send_error(msg["id"], "not_found", "HVAC Manager is unavailable")
        return None
    if not connection.user.permissions.check_entity(
        manager.settings["thermostat"], POLICY_READ
    ):
        connection.send_error(
            msg["id"], "unauthorized", "Thermostat read permission is required"
        )
        return None
    return manager


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hvac_manager/get_snapshot",
        ENTRY: str,
    }
)
@callback
def snapshot(hass, connection, msg):
    if manager := authorize_view(hass, connection, msg):
        connection.send_result(msg["id"], view(manager))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hvac_manager/subscribe",
        ENTRY: str,
    }
)
@callback
def subscribe(hass, connection, msg):
    entry = next(
        (
            entry
            for entry in hass.config_entries.async_entries(DOMAIN)
            if msg.get("entry_id") in (None, entry.entry_id)
        ),
        None,
    )
    if entry is None:
        connection.send_error(msg["id"], "not_found", "HVAC Manager is unavailable")
        return
    thermostat = entry.options.get(
        "thermostat", entry.data.get("thermostat", DEFAULTS["thermostat"])
    )
    if not connection.user.permissions.check_entity(thermostat, POLICY_READ):
        connection.send_error(
            msg["id"], "unauthorized", "Thermostat read permission is required"
        )
        return

    @callback
    def update(manager):
        if manager is not None and connection.user.permissions.check_entity(
            manager.settings["thermostat"], POLICY_READ
        ):
            connection.send_event(msg["id"], view(manager))
        else:
            connection.send_event(
                msg["id"],
                {
                    "schema_version": 1,
                    "entry_id": entry.entry_id,
                    "unavailable": True,
                },
            )

    connection.subscriptions[msg["id"]] = async_dispatcher_connect(
        hass,
        f"{SIGNAL_SNAPSHOT}_{entry.entry_id}",
        update,
    )
    connection.send_result(msg["id"])
    update(manager_for(hass, entry.entry_id))


async def mutate(hass, call):
    manager = manager_for(hass, call.data.get("entry_id"))
    if manager is None:
        raise ServiceValidationError("HVAC Manager is unavailable")
    if call.context.user_id:
        user = await hass.auth.async_get_user(call.context.user_id)
        if user is None or not user.permissions.check_entity(
            manager.settings["thermostat"], POLICY_CONTROL
        ):
            raise Unauthorized(
                entity_id=manager.settings["thermostat"], permission=POLICY_CONTROL
            )
    if manager.closed:
        raise ServiceValidationError("HVAC Manager is stopping")
    actual, ctl, now = (
        manager.snapshot.thermostat,
        manager.control,
        datetime.now(UTC),
    )
    if call.service in ("set_hold", "set_ready_by"):
        target = call.data["target"]
        if not actual.minimum <= target <= actual.maximum or ctl.intended_mode not in (
            "heat",
            "cool",
        ):
            raise ServiceValidationError(
                "Select heat or cool and a supported thermostat target"
            )
        if call.service == "set_hold":
            active = next(
                (
                    peak
                    for peak in manager.snapshot.peaks
                    if peak.protect_from <= now < peak.end
                ),
                None,
            )
            duration = (
                call.data.get("duration", manager.settings["hold_hours"] * 60) * MINUTE
            )
            tag = (
                "peak"
                if active
                else "door"
                if manager.conditions.paused
                else call.data["tag"]
            )
            ctl.hold = Hold(
                target,
                (active.end if active else now) + duration,
                ctl.intended_mode,
                tag,
                now,
            )
            manager.learning.observe(
                manager.snapshot,
                ctl.hold,
                excluded=bool(
                    ctl.fault
                    or active
                    or manager.conditions.paused
                    or manager.snapshot.indoor is None
                    or any(door is not False for door in manager.snapshot.doors)
                ),
            )
        else:
            due = timestamp(call.data["time"])
            if due is None or not now < due <= now + 36 * HOUR:
                raise ServiceValidationError(
                    "Specify a timestamp with a UTC offset within the next 36 hours"
                )
            ctl.ready = Ready(target, due, ctl.intended_mode)
    elif call.service == "resume":
        if call.data["release_manual_off"]:
            mode = call.data.get("mode", ctl.intended_mode)
            if mode not in actual.modes or mode == "off":
                raise ServiceValidationError(
                    "Select a supported non-Off HVAC mode to resume"
                )
            ctl.manual_off = False
            ctl.intended_mode = mode
        if (
            ctl.hold
            and ctl.hold.tag == "learn"
            and not ctl.fault
            and not manager.conditions.paused
        ):
            manager.learning.finish(now, manager.settings)
        ctl.hold = ctl.ready = None
        ctl.fault = None
        ctl.pending = None
        manager.actuator.failed = None
        manager.learning.pending = None
    elif call.service == "release_peak":
        peak = next(
            (
                item
                for item in ctl.peaks
                if item.id == call.data["event_id"]
                and item.protect_from <= now < item.end
            ),
            None,
        )
        if peak is None:
            raise ServiceValidationError("Select an active peak interval")
        ctl.released[peak.id] = peak.end
        from .storage import append_decision

        append_decision(
            manager.records.history,
            {"time": now, "status": "User released peak", "event_id": peak.id},
        )
        if (
            ctl.hold
            and ctl.hold.tag == "peak"
            and not any(
                item.id not in ctl.released and item.protect_from <= now < item.end
                for item in ctl.peaks
            )
        ):
            ctl.hold = replace(
                ctl.hold, end=now + manager.settings["hold_hours"] * HOUR
            )
    elif call.service == "undo_learning":
        if not manager.learning.undo(call.data["change_id"]):
            raise ServiceValidationError(
                "The selected learning change has been superseded"
            )
    await manager.save_learning()
    await manager.save_control()
    manager.refresh()


def register(hass):
    websocket_api.async_register_command(hass, snapshot)
    websocket_api.async_register_command(hass, subscribe)
    for name, schema in SCHEMAS.items():
        hass.services.async_register(
            DOMAIN, name, partial(mutate, hass), vol.Schema({ENTRY: str, **schema})
        )
