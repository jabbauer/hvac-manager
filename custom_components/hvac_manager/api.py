"""Permission-checked WebSocket view and scoped manager actions."""

from dataclasses import asdict, is_dataclass, replace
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
from .presence import WEEKDAYS, civil_occurrence
from .price_learning import trace_prices
from .reconstruction import reconstruction_view
from .return_forecast import predict
from .return_learning import EPISODE_LIMIT
from .return_learning_options import RETURN_MODES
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


def public_return(deadline):
    row = asdict(deadline)
    if deadline.source == "predicted":
        row.pop("occurrence", None)
    return row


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
    backfill, unallocated = reconstruction_view(
        manager.records.heating_backfill, manager.records.history, now=snap.now
    )
    shadow = {
        key: asdict(value) if is_dataclass(value) else value
        for key, value in getattr(manager, "shadow", {}).items()
        if key not in ("earlier_arrivals", "result")
    }
    experimental = None
    if ctl.mode == "shadow":
        calls = getattr(manager.records, "history", {}).get("stage_calls", ())
        archived = getattr(manager.records, "history", {}).get("shadow_experiments", {})
        experimental = {
            "calibration": {
                "status": "inactive",
                "reason": "awaiting_shadow_validation",
                "recorded_calls": len(calls),
                "verified_calls": {
                    stage: sum(
                        call["complete"]
                        and call["verified_fractions"].get(stage, 0) > 0
                        for call in calls
                    )
                    for stage in ("1", "2")
                },
            },
            "prices": {
                "status": "inactive",
                "reason": "awaiting_shadow_validation",
                "hours": len(archived.get("prices", {}).get("hours", {})),
            },
            "risk": {
                "status": "unavailable",
                "reason": "awaiting_comparable_shadow_search",
            },
        }
        diagnostics = archived.get("diagnostics", {})
        for key in ("calibration", "prices"):
            experimental[key] = {**diagnostics.get(key, {}), **experimental[key]}
            if key in diagnostics:
                experimental[key].update(
                    status=diagnostics[key]["status"],
                    reason=diagnostics[key].get("reason"),
                    checked=diagnostics["checked"],
                )
        price_trial = experimental["prices"]
        price_trial["episodes"] = len(archived.get("episodes", {}))
        origin = getattr(getattr(manager, "experiments", None), "origin", None)
        if (
            origin
            and price_trial.get("preview_betas")
            and 0 <= snap.now.timestamp() - price_trial.get("checked", 0) <= 86400
        ):
            trace = trace_prices(
                snap,
                origin,
                {int(h): b for h, b in price_trial["preview_betas"].items()},
            )
            price_trial["preview_curve"] = [
                {
                    "hours": int((slot.start.timestamp() - origin["hour"]) / 3600),
                    "price": slot.price,
                }
                for slot in trace.forecasts
                if slot.price_quality == "Shadow learned estimate"
            ]
    if shadow:
        if (deadline := shadow.get("deadline")) and deadline.get(
            "source"
        ) == "predicted":
            deadline.pop("occurrence", None)
        result = manager.shadow.get("result")
        shadow["result"] = None
        shadow["economic_valid"] = False
        if result is not None:
            comparison = result.comparison
            validation = result.validation or {}
            if comparison.disposition == "staging_unverified":
                staging = validation.get("staging", {})
                shadow["suppression_reason"] = (
                    "Staging sensitivity evaluation is incomplete."
                    if staging.get("reason") == "staging_sensitivity_budget"
                    else "Plausible staging rules disagree on schedule ranking or deadline readiness."
                )
            elif (
                not shadow.get("suppression_reason")
                and comparison.chosen == "reference"
                and validation.get("risk", {}).get("selected") == "reference"
            ):
                shadow["suppression_reason"] = (
                    "Scenario risk favors the occupied reference."
                )
            rows = tuple(
                row
                for row in comparison.candidates
                if row.name in ("reference", comparison.chosen)
            )
            shadow["result"] = asdict(
                replace(
                    result,
                    comparison=replace(comparison, candidates=rows),
                    replay=None,
                    validation=None,
                )
            )
            if experimental is not None and result.validation is not None:
                experimental = {
                    key: {**experimental.get(key, {}), **value}
                    for key, value in result.validation.items()
                }
            shadow["economic_valid"] = any(
                row.name == comparison.chosen and row.savings is not None
                for row in rows
            )
        shadow["earlier_arrivals"] = [
            public_return(item) for item in manager.shadow.get("earlier_arrivals", ())
        ]
        shadow["provenance"] = {
            **getattr(manager, "provider_status", {}),
            "retail": snap.quality.get("running"),
            "gas": "Marginal daily rates",
        }
    observations = manager.records.history.get("observations", ())[-320:]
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
        "cooling_study": manager.cooling.view
        if getattr(manager, "cooling", None) and manager.control.mode == "shadow"
        else None,
        "recovery_scores": {
            k: v for k, v in manager.performance.recovery.items() if k in ("0", "15")
        }
        if getattr(manager, "performance", None) and manager.control.mode == "shadow"
        else {},
        "shadow_accuracy": manager.performance.diagnostics()
        if hasattr(getattr(manager, "performance", None), "diagnostics")
        else {},
        "performance_archived": manager.performance.archived_counts()
        if hasattr(getattr(manager, "performance", None), "archived_counts")
        else [],
        "performance_seasons": {
            season: season_rows
            for season in ("winter", "spring", "summer", "fall")
            if (season_rows := manager.performance.summary(season))[0]["eligible"]
        }
        if getattr(manager, "performance", None)
        else {},
        "performance": manager.performance.summary()
        if getattr(manager, "performance", None)
        else [],
        "dashboard": manager.dashboard.view(manager)
        if getattr(manager, "dashboard", None)
        else {},
        "history": [
            {
                k: row.get(k)
                for k in (
                    "time",
                    "air",
                    "rh",
                    "outdoor",
                    "outdoor_rh",
                    "target",
                    "action",
                    "prediction_error",
                )
            }
            for row in observations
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
        "shadow_recovery": shadow or None,
        "shadow_experiments": experimental,
        "presence": asdict(manager.presence.decision)
        if hasattr(manager, "presence")
        else None,
        "stage_recovery": manager.metrics.stage_recovery.summary(snap.now),
        "heating_backfill": backfill,
        "heating_backfill_unallocated": len(unallocated),
        "heating_backfill_status": "reconstructed" if backfill else None,
        "providers": getattr(manager, "provider_status", {}),
        "planning_time_zone": "America/Chicago",
        "observed_actions": totals.get("minutes", {}),
        "commissioning": {
            "equipment_provenance": manager.settings.get("equipment_provenance", {}),
            "ownership_verified": bool(manager.settings.get("ownership_verified")),
            "peak_verified": bool(manager.settings.get("peak_verified")),
            "fan_auto_available": "auto" in snap.thermostat.fan_modes,
            "run_on_verified": manager.settings.get("run_on_minutes") is not None,
            "masked_price": manager.masked_price,
        },
        "rates": {
            "current_running": manager.prices.realtime
            if snap.quality.get("running", "").startswith("live provisional")
            else None,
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
        vol.Optional("price_coverage"): bool,
        ENTRY: str,
    }
)
@callback
def snapshot(hass, connection, msg):
    if manager := authorize_view(hass, connection, msg):
        payload = view(manager)
        if msg.get("price_coverage") and (
            coverage := getattr(manager, "coverage", None)
        ):
            if not all(
                connection.user.permissions.check_entity(
                    manager.settings[key], POLICY_READ
                )
                for key in ("raw_da", "day_ahead")
                if manager.settings.get(key)
            ):
                connection.send_result(msg["id"], payload)
                return
            payload["price_coverage"] = {
                **coverage,
                "revision": manager.snapshot.revision,
            }
        connection.send_result(msg["id"], payload)


def private_return_view(manager, now):
    learning, validation = manager.return_learning, manager.return_validation
    status = learning.summary()
    status["can_observe"] = bool(learning.configured_people)
    schedules = manager.returns.config.get("returns", {})
    for row in status["residents"]:
        key = row["resident"]
        person = learning.person_for(key)
        if not person:
            continue
        state = manager.hass.states.get(person)
        row["name"] = state.name if state else "Selected resident"
        row["approvals"] = learning.approved_days(person)
        row["schedule"] = {day: schedules.get(person, {}).get(day) for day in WEEKDAYS}
        row["validation"] = {
            day: validation.summary(person, now, weekday=index)
            for index, day in enumerate(WEEKDAYS)
        }
        observer = learning.observers.get(key)
        pending = observer.pending if observer else None
        day = (pending.departure if pending else now).astimezone(CHICAGO)
        row["weekday"] = WEEKDAYS[day.weekday()]
        value = row["schedule"][row["weekday"]]
        if value:
            row["fixed_deadline"] = civil_occurrence(day.date(), value)[0]
        if pending and pending.confirmed and pending.arrival is None:
            trial = validation.open.get(key, {})
            estimate_at = trial.get("decision", pending.confirmed)
            if updates := trial.get("updates"):
                estimate_at = datetime.fromisoformat(updates[-1][1])
            result = predict(
                learning.history.episodes.get(key, ()),
                key,
                observer.generation,
                pending.departure,
                estimate_at,
            )
            row["forecast"] = asdict(result)
            row["forecast"]["evaluated_at"] = estimate_at
            if result.deadline and result.deadline <= now:
                row["forecast"].update(deadline=None, reason="deadline_elapsed")
    return status


def revoke_return(approvals, bindings, person, day=None):
    if day and person in approvals:
        approvals[person] = [weekday for weekday in approvals[person] if weekday != day]
    if day is None or not approvals.get(person):
        approvals.pop(person, None)
        bindings.pop(person, None)


def refresh_return_controls(manager, now):
    manager.update_shadow(replace(manager.snapshot, now=now))
    manager.publish()


def apply_return_controls(manager, settings, now):
    learning = manager.return_learning
    mode = learning.mode
    learning.apply_controls(settings, now)
    if mode != "off" and learning.mode == "off":
        manager.return_validation.reset()
    refresh_return_controls(manager, now)


async def change_return_learning(hass, manager, msg, now):
    learning = manager.return_learning
    action, key = msg["action"], msg.get("resident")
    person = learning.person_for(key) if key else None
    entry = manager.entry
    options = dict(entry.options)
    settings = dict(
        options.get("return_learning", entry.data.get("return_learning", {}))
    )
    approvals = dict(settings.get("approvals", {}))
    bindings = dict(settings.get("approval_bindings", {}))
    day = msg.get("weekday")
    mode = learning.mode

    if action == "approve":
        if not person or not day or mode != "suggest":
            raise ServiceValidationError(
                "Select a resident and weekday while Suggest is active"
            )
        if not manager.return_validation.summary(
            person, now, weekday=WEEKDAYS.index(day)
        )["eligible"]:
            raise ServiceValidationError(
                "This resident and weekday do not have a validated suggestion"
            )
        approvals[person] = [
            weekday
            for weekday in WEEKDAYS
            if weekday == day or weekday in learning.approved_days(person)
        ]
        bindings[person] = learning.binding(person)
    elif action == "ignore":
        if not person or not day:
            raise ServiceValidationError("Select a resident and weekday to ignore")
        revoke_return(approvals, bindings, person, day)
    elif action == "forget":
        if not key or not any(row["key"] == key for row in learning.metadata.values()):
            raise ServiceValidationError("Select a resident history to forget")
        if person:
            revoke_return(approvals, bindings, person)
    elif action == "reset":
        approvals.clear()
        bindings.clear()
    else:
        mode = "off" if action == "pause" else msg.get("mode")
        if not mode:
            raise ServiceValidationError("Select a return learning mode")
        if mode != "off" and not learning.configured_people:
            raise ServiceValidationError(
                "Choose residents in Return learning options first"
            )

    settings.update(
        {
            "enabled": mode != "off",
            "mode": mode,
            "approvals": approvals,
            "approval_bindings": bindings,
        }
    )
    apply_return_controls(manager, settings, now)
    if action in ("forget", "reset"):
        await learning.forget(now, key if action == "forget" else None)
        if action == "forget":
            manager.return_validation.forget(key)
        else:
            manager.return_validation.reset()
        refresh_return_controls(manager, now)
    hass.config_entries.async_update_entry(
        entry, options={**options, "return_learning": settings}
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hvac_manager/return_learning",
        ENTRY: str,
        vol.Optional("action", default="status"): vol.In(
            (
                "status",
                "outcomes",
                "replay",
                "approve",
                "ignore",
                "mode",
                "pause",
                "forget",
                "reset",
            )
        ),
        vol.Optional("resident"): str,
        vol.Optional("weekday"): vol.In(WEEKDAYS),
        vol.Optional("mode"): vol.In(RETURN_MODES),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def return_learning(hass, connection, msg):
    if (manager := authorize_view(hass, connection, msg)) is None:
        return
    learning = manager.return_learning
    action = msg["action"]
    if action == "outcomes":
        if not (resident := msg.get("resident")):
            raise ServiceValidationError("Select a resident outcome history")
        connection.send_result(
            msg["id"],
            {
                "resident": resident,
                "outcomes": learning.validation.get(resident, [])[-EPISODE_LIMIT:],
            },
        )
        return
    if action == "replay":
        await learning.replay(datetime.now(UTC))
    elif action != "status":
        async with learning.control_lock:
            if manager.closed:
                raise ServiceValidationError("HVAC Manager is stopping")
            await change_return_learning(hass, manager, msg, datetime.now(UTC))
    connection.send_result(msg["id"], private_return_view(manager, datetime.now(UTC)))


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
    if hasattr(manager, "update_shadow"):
        manager.update_shadow(
            replace(
                manager.snapshot,
                now=now,
                hold=ctl.hold,
                ready=ctl.ready,
                intended_mode=ctl.intended_mode,
            )
        )
    await manager.save_learning()
    await manager.save_control()
    manager.refresh()


def register(hass):
    websocket_api.async_register_command(hass, snapshot)
    websocket_api.async_register_command(hass, subscribe)
    websocket_api.async_register_command(hass, return_learning)
    for name, schema in SCHEMAS.items():
        hass.services.async_register(
            DOMAIN, name, partial(mutate, hass), vol.Schema({ENTRY: str, **schema})
        )
