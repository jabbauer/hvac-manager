"""Input subscriptions, bounded workers, and control scheduling."""

import asyncio
import logging
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from json import dumps
from random import randint
from threading import Event

from aiohttp import ClientError
from homeassistant.components.weather import DOMAIN as WEATHER
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import callback
from homeassistant.helpers import entity_registry
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
    async_track_state_report_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from pypdf.errors import PyPdfError

from . import adaptive
from .actuator import Actuator, commanded_echo
from .comparison import required_horizon
from .const import CHICAGO, DEFAULTS, DOMAIN, EQUIPMENT, POLICY, SIGNAL_SNAPSHOT
from .cooling_risk import advisory
from .cooling_shadow import CoolingShadow
from .coverage import polling_evidence, publication_policy, validate
from .dashboard import Dashboard
from .ecobee import ecobee_entity, equipment_settings, imported_thresholds, peak_run_on
from .inputs import (
    HOUR,
    MINUTE,
    PEAK_HEARTBEAT,
    attrs,
    boolean,
    current_weather_slot,
    freshness,
    hour,
    number,
    read_snapshot,
    reported,
    selected_weather_slots,
    timestamp,
    weather_quality,
    weather_slot_usable,
    weather_slots,
)
from .learning import Learning
from .metrics import Metrics
from .model import Model, train
from .nicor import (
    DOCUMENTS,
    DOWNLOAD_REVISION,
    ROOT,
    Component,
    download_pdf,
    marginal,
    merge_component,
    parse_pdf,
    seed_components,
    select_rates,
)
from .performance import Performance
from .planner import plan as build_plan
from .presence import Presence, ReturnPolicy
from .providers import provider_status, supports
from .rates import Prices, PriceTier, dollars, publication_slots
from .recovery import (
    changed_recovery_coverage,
    search_recovery,
    thermostat_target,
    without_recovery_costs,
)
from .return_learning_ha import ReturnLearning
from .return_validation import ReturnValidation
from .shadow_experiments import ShadowEvidence
from .storage import Records, append_decision, peak_from, save_store
from .supervisor import (
    Conditions,
    external_change,
    peak_declarations,
    reconcile_start,
    refresh_peaks,
    supervise,
    usable_peaks,
    window,
)
from .types import Demand, Ready
from .validation import collect_closes, due, last_average, recorder_closes, run_checks

_LOGGER = logging.getLogger(__name__)


class Manager:
    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry
        self.configured_settings = {**DEFAULTS, **POLICY, **entry.data, **entry.options}
        self.configured_settings["_disabled_roles"] = tuple(
            key
            for key in entry.data.keys() | entry.options.keys()
            if not self.configured_settings.get(key)
        )
        self.ecobee = ecobee_entity(hass, self.configured_settings)
        self.ecobee_import = imported_thresholds(hass, self.ecobee)
        self.settings = equipment_settings(
            self.configured_settings, self.ecobee, self.ecobee_import
        )
        self.presence = Presence(self.settings.get("presence"))
        self.returns = ReturnPolicy(self.settings.get("presence"))
        self.return_learning = ReturnLearning(
            hass,
            entry.entry_id,
            self.settings.get("return_learning"),
            self.settings.get("presence"),
        )
        self.return_validation = ReturnValidation(self)
        self.presence_entities = ()
        self.presence_unsub = []
        self.cooling = CoolingShadow()
        self.shadow = {}
        self.shadow_revision = 0
        self.shadow_key = self.shadow_safety = None
        self.shadow_request = self.shadow_cancel = self.next_shadow = None
        self.shadow_observed = None
        self.shadow_evidence = ((), (), ())
        self.shadow_experiment_key = None
        self.listeners = set()
        self.unsub = []
        self.closed = False
        self.stopped = False
        self.stop_lock = asyncio.Lock()
        self.shutdown_unsub = None
        self.dashboard_ready = False
        self.revision = 0
        self.forecast = ()
        self.snapshot = None
        self.weather_task = None
        self.weather_failed = False
        self.prices = Prices()
        self.tier = PriceTier()
        self.rate_store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.rates")
        self.gas_versions = seed_components()
        self.gas_failures = set()
        self.gas_check = None
        self.gas_task = None
        self.gas_download_revision = 0
        self.gas_rows = []
        self.gas_price = None
        self.masked_price = False
        self.coverage = None
        self.coverage_wait = {}
        self.coverage_issue = None
        self.records = Records(hass, entry.entry_id)
        self.control = None
        self.conditions = Conditions()
        self.actuator = None
        self.evaluation = None
        self.evaluate_again = False
        self.plan = None
        self.status = "Shadow"
        self.initial = True
        self.worker = None
        self.plan_again = False
        self.next_plan = None
        self.model = Model()
        self.planning_inputs = None
        self.learning = None
        self.metrics = None
        self.validation_task = None
        self.validation_loaded = False
        self.fit_task = None
        self.fit_at = None
        self.last_flush = None
        self.last_decision = None
        self.control_saved = None
        self.control_lock = asyncio.Lock()
        self.history_lock = asyncio.Lock()
        self.learning_saved_version = 0
        self.raw_publications = ()
        self.realtime_task = None
        self.last_raw_check = None
        self.recovery_events = {}
        self.last_publication_payload = None
        self.next_boundary = None
        self.boundary_unsub = None

    pjm_poll_contract = 1

    async def start(self):
        self.control = await self.records.load()
        try:
            await self.return_learning.start(datetime.now(UTC))
            self.return_learning.refresh(datetime.now(UTC))
        except (OSError, TypeError, ValueError, KeyError):
            self.return_learning.disable()
            _LOGGER.exception("Unable to initialize resident return observation")
        self.model = Model(**self.records.history.get("model", {}))
        self.learning = Learning(self.records.history.get("learning"))
        self.learning_saved_version = self.learning.version
        self.metrics = Metrics(self.records.history)
        self.dashboard = Dashboard(self.hass, self.settings)
        self.adaptation = self.records.history.setdefault("adaptation", {})
        for key in ("last", "recent", "boundary"):
            self.adaptation.pop(key, None)
        self.performance = Performance(self.records.history, self.settings)
        self.experiments = ShadowEvidence(
            self.records.history,
            (
                self.settings.get(key)
                for key in (
                    "thermostat",
                    "indoor",
                    "stage_source",
                    "weather",
                    "day_ahead",
                    "running",
                )
            ),
        )
        self.recovery_events = {
            peak.id: peak
            for peak in (
                *(
                    peak_from(row)
                    for row in self.records.history.get("accounting_events", ())
                ),
                *self.control.peaks,
            )
            if peak.id not in self.control.released
        }
        self.last_flush = datetime.now(UTC)
        self.fit_at = self.next_fit(self.last_flush)
        self.actuator = Actuator(
            self.hass,
            self.settings["thermostat"],
            self.control,
            self.current_thermostat,
            self.save_control,
        )
        self.actuator.reevaluate = self.refresh
        self.actuator.allowed = self.command_allowed
        saved_entity = self.records.history.get("thermostat")
        self.records.history["thermostat"] = self.settings["thermostat"]
        if saved_entity and saved_entity != self.settings["thermostat"]:
            self.control.mode = "shadow"
            self.control.acknowledged = self.control.pending = None
            self.control.owned_pause = None
            self.control.intended_mode = "off"
            self.control.manual_off = False
            self.control.hold = self.control.ready = None
        saved = await self.rate_store.async_load() or {}
        self.gas_check = timestamp(saved.get("check"))
        self.gas_failures = set(saved.get("failures", ()))
        self.gas_download_revision = saved.get("download_revision", 0)
        for row in saved.get("versions", ()):
            item = Component(
                row["component"],
                Decimal(row["rate"]),
                date.fromisoformat(
                    row["effective_from"],
                ),
                timestamp(row["retrieved_at"]),
                row["source_url"],
                row["verification_status"],
                date.fromisoformat(row["confirmed_through"])
                if row["confirmed_through"]
                else None,
            )
            self.gas_versions = merge_component(self.gas_versions, item)
        self.prices.history = {
            timestamp(k): tuple(v) for k, v in saved.get("history", {}).items()
        }
        self.prices.supply_components = {
            timestamp(k): v
            for k, v in saved.get("supply_components", {}).items()
            if timestamp(k) is not None
        }
        self.metrics.reconcile_supply_corrections(self.prices)
        self.metrics.compact_history(self.last_flush, self.prices)
        entities = [self.settings[key] for key in DEFAULTS if self.settings[key]]
        self.unsub.extend(
            (
                async_track_state_change_event(self.hass, entities, self.changed),
                async_track_state_report_event(self.hass, entities, self.reported),
                async_track_time_interval(self.hass, self.tick, MINUTE),
                async_track_time_interval(self.hass, self.refresh_weather, 30 * MINUTE),
            )
        )
        self.shutdown_unsub = self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self.shutdown
        )
        self.refresh()
        await self.save_control()
        await self.refresh_weather()
        self.schedule_gas(self.snapshot.now)
        self.schedule_realtime(self.snapshot.now)
        self.entry.async_create_background_task(
            self.hass, self.load_dashboard(), "HVAC dashboard history"
        )

    async def load_dashboard(self):
        await self.dashboard.load(self.snapshot.now)
        if not self.closed:
            self.last_publication_payload = None
            self.publish()

    @callback
    def changed(self, event):
        self.refresh()

    @callback
    def presence_changed(self, event):
        if self.closed or self.snapshot is None:
            return
        now = datetime.now(UTC)
        was_away = self.confirmed_away()
        self.refresh_presence(now)
        if was_away != self.confirmed_away():
            self.refresh()
            return
        if self.control.mode == "shadow":
            previous = dumps(self.control.shadow_return, sort_keys=True)
            self.update_shadow(replace(self.snapshot, now=now))
            if previous != dumps(self.control.shadow_return, sort_keys=True):
                self.entry.async_create_background_task(
                    self.hass,
                    self.save_control(),
                    "Persist Shadow return occurrence",
                    eager_start=False,
                )
        self.publish()

    @callback
    def refresh_presence(self, now):
        entities = self.presence.entities(self.hass.states)
        if entities != self.presence_entities:
            for unsubscribe in self.presence_unsub:
                unsubscribe()
            self.presence_entities = entities
            self.presence_unsub = (
                [
                    subscribe(self.hass, entities, self.presence_changed)
                    for subscribe in (
                        async_track_state_change_event,
                        async_track_state_report_event,
                    )
                ]
                if entities
                else []
            )
        self.presence.update(self.hass.states, now)

    @callback
    def recovery_evidence(self, snap):
        """Record simulation values and usable coverage, independent of report timestamps."""
        cap = min(snap.now + 36 * HOUR, required_horizon(snap) + 6 * HOUR)
        slots = {slot.start: slot for slot in snap.forecasts}
        weather, electricity = [], []
        stamp = hour(snap.now)
        # Include the last potentially usable hour even when sampled exactly on
        # the hour. An otherwise identical report a second later is immaterial.
        while stamp <= hour(cap):
            slot = slots.get(stamp)
            weather.append(
                (
                    stamp,
                    (slot.temperature, slot.humidity)
                    if weather_slot_usable(slot, snap.now)
                    else None,
                )
            )
            electricity.append(
                (
                    stamp,
                    (
                        slot.price,
                        slot.da,
                        slot.price_quality in ("day-ahead", "revised day-ahead"),
                    )
                    if slot
                    else (None, None, False),
                )
            )
            stamp += HOUR
        day = snap.now.astimezone(CHICAGO).date()
        gas = []
        while day <= cap.astimezone(CHICAGO).date():
            gas.append((day, self.gas_rate(day)))
            day += timedelta(days=1)
        return tuple(weather), tuple(electricity), tuple(gas)

    @callback
    def update_shadow(self, snap):
        self.shadow_observed = snap
        ctl = self.control
        explicit = (
            ctl.ready if ctl.ready and snap.now < ctl.ready.time + 15 * MINUTE else None
        )
        learned = snap.ready if ctl.ready is None else None
        validation = getattr(self, "return_validation", None)
        if ctl.mode == "shadow":
            predictions = validation.proposals(snap.now) if validation else ()
            deadline, conflicts, missed = self.returns.update(
                self.presence,
                snap.now,
                ctl.shadow_return,
                explicit,
                learned,
                predictions,
            )
        else:
            deadline, conflicts, missed = None, (), False
        presence = self.presence.decision
        bounds = window(snap, self.settings, self.learning.boundary(snap))
        targets = self.returns.config.get("targets", {})
        mode = ctl.intended_mode
        occupied = targets.get(f"{mode}_occupied")
        away = targets.get(f"{mode}_away")
        if explicit and explicit.mode == mode:
            occupied = explicit.target
        if occupied is not None:
            occupied = thermostat_target(occupied, snap.thermostat, bounds)
        if away is not None:
            away = thermostat_target(away, snap.thermostat, bounds)
        constraints = []
        if ctl.manual_off:
            constraints.append("manual_off")
        if ctl.fault:
            constraints.append("control_fault")
        if self.conditions.paused or any(door is not False for door in snap.doors):
            constraints.append("door_protection")
        if deadline:
            end = deadline.time + 15 * MINUTE
            if explicit and explicit.mode != mode:
                constraints.append("explicit_mode_conflict")
            if explicit and snap.now >= deadline.time:
                constraints.append("explicit_comfort_window")
            if any(p.protect_from < end and deadline.time < p.end for p in snap.peaks):
                constraints.append("peak_at_deadline")
            if ctl.hold and deadline.time < ctl.hold.end:
                constraints.append("hold_at_deadline")
        weather_ok = snap.quality.get("weather", "").startswith("available")
        eligible = (
            ctl.mode == "shadow"
            and self.returns.enabled
            and presence.state == "away"
            and deadline
            and deadline.source in ("explicit", "scheduled", "predicted")
            and occupied is not None
            and away is not None
            and (away <= occupied if mode == "heat" else away >= occupied)
            and mode in ("heat", "cool")
            and not constraints
            and weather_ok
            and snap.indoor is not None
            and snap.thermostat.mode != "unavailable"
        )
        status = (
            "disabled"
            if ctl.mode != "shadow" or not self.returns.enabled
            else "missed_return"
            if missed
            else "occupied"
            if presence.state == "occupied"
            else "constrained"
            if constraints
            else "unavailable"
            if not weather_ok
            or snap.indoor is None
            or snap.thermostat.mode == "unavailable"
            else "frozen"
            if presence.state == "frozen"
            else "pending_vacancy"
            if presence.state != "away"
            else "unknown_return"
            if not deadline or deadline.source == "learned"
            else "pending_search"
            if eligible
            else "unavailable"
        )
        actual = snap.thermostat
        safety = (
            validation.revision()
            if validation and deadline and deadline.source == "predicted"
            else None,
            deadline,
            conflicts,
            ctl.hold,
            ctl.manual_off,
            ctl.fault,
            mode,
            tuple(constraints),
            tuple(
                (peak.id, peak.start, peak.end, peak.protect_from)
                for peak in snap.peaks
            ),
            weather_ok,
            snap.quality.get("Heating stage"),
            actual.action,
            actual.heating_stage,
            actual.mode,
            actual.target,
            actual.low,
            actual.high,
            actual.step,
            actual.minimum,
            actual.maximum,
            actual.modes,
            self.conditions.mode_since,
            self.metrics.action_since,
            self.metrics.last_cooling_end,
            bounds,
            occupied,
            away,
            snap.indoor,
            snap.humidity,
            self.metrics.slow,
            snap.humid,
            self.model,
            self.returns.signature,
            tuple(
                self.settings.get(key)
                for key in (*EQUIPMENT, "separation", "stage_source")
            ),
            tuple(sorted((self.settings.get("ecobee_thresholds") or {}).items())),
        )
        shadow_snap = (
            replace(snap, ready=Ready(occupied, deadline.time, mode))
            if (eligible or status == "frozen") and deadline and occupied is not None
            else snap
        )
        evidence = (
            self.recovery_evidence(shadow_snap)
            if eligible or status == "frozen"
            else ((), (), ())
        )
        experiments = getattr(self, "experiments", None)
        experimental_revision = (
            experiments.revision_key()
            if experiments is not None and (eligible or status == "frozen")
            else None
        )
        key = (status, presence, safety, evidence, experimental_revision)
        refresh_due = bool(
            eligible and (self.next_shadow is None or snap.now >= self.next_shadow)
        )
        if key == self.shadow_key and not refresh_due:
            return
        previous, suppression = None, None
        if status == "frozen":
            previous = self.shadow.get("result")
            suppression = self.shadow.get("suppression_reason")
            if previous is None:
                suppression = (
                    suppression or "Waiting for confirmed vacancy before recalculating."
                )
            elif safety != self.shadow_safety:
                previous = None
                suppression = (
                    "Comparison withdrawn after indoor or equipment conditions changed."
                )
            else:
                changes = changed_recovery_coverage(
                    self.shadow_evidence,
                    evidence,
                    snap.now,
                    previous.comparison.horizon,
                )
                if "weather coverage" in changes:
                    previous = None
                    suppression = (
                        f"Comparison withdrawn after changes to {', '.join(changes)}."
                    )
                elif changes:
                    previous = without_recovery_costs(previous)
                    suppression = (
                        f"Savings withdrawn after changes to {', '.join(changes)}."
                    )
                elif experimental_revision != getattr(
                    self, "shadow_experiment_key", None
                ):
                    validation = getattr(previous, "validation", None) or {}
                    if any(
                        validation.get(name, {}).get("status") == "active"
                        for name in ("prices", "risk")
                    ):
                        previous = without_recovery_costs(previous)
                        suppression = "Savings withdrawn after Shadow price or scenario evidence changed."
        elif status == "unavailable" and presence.state == "frozen" and not weather_ok:
            suppression = "Comparison withdrawn because the selected weather forecast is unavailable."
        self.shadow_key, self.shadow_safety = key, safety
        self.shadow_evidence = evidence
        self.shadow_experiment_key = experimental_revision
        self.shadow_revision += 1
        if self.shadow_cancel is not None:
            self.shadow_cancel.set()
        self.shadow_request = None
        self.shadow = {
            "status": status,
            "presence": presence,
            "deadline": deadline,
            "earlier_arrivals": conflicts,
            "occupied_target": occupied,
            "away_target": away,
            "constraints": tuple(constraints),
            "result": previous,
            "suppression_reason": suppression,
            "revision": self.shadow_revision,
        }
        if eligible:
            self.next_shadow = snap.now + 5 * MINUTE
            self.shadow_cancel = Event()
            self.shadow_request = (
                self.shadow_revision,
                shadow_snap,
                tuple(bounds),
                Demand(mode, occupied),
                away,
                dict(evidence[2]),
                self.shadow_cancel,
            )
            self.request_plan()

    @callback
    def reported(self, event):
        if (
            self.snapshot
            and event.data["entity_id"]
            in (
                self.settings["indoor"],
                self.settings["humidity"],
                self.settings["running"],
            )
            and any(
                self.snapshot.quality[key] != "fresh"
                for key in ("indoor", "humidity", "running")
            )
        ):
            self.refresh()
        elif event.data["entity_id"] in (
            self.settings["pjm"],
            self.settings["comed"],
        ) and boolean(attrs(event.data["new_state"]).get("peak_hour_active")):
            self.refresh()

    def current_thermostat(self):
        return read_snapshot(
            self.hass, self.settings, datetime.now(UTC), self.revision
        ).thermostat

    async def save_control(self):
        async with self.control_lock:
            state = asdict(self.control)
            if state != self.control_saved:
                await self.records.save_control(self.control)
                self.control_saved = state

    def command_allowed(self, demand):
        if demand.mode == "off":
            return True
        snap = self.snapshot
        now = datetime.now(UTC)
        return (
            snap.indoor is not None
            and snap.thermostat.mode != "unavailable"
            and not any(peak.protect_from <= now < peak.end for peak in snap.peaks)
        )

    @callback
    def queue_evaluation(self):
        self.evaluate_again = True
        if self.evaluation is None and not self.closed:
            self.evaluation = self.entry.async_create_background_task(
                self.hass,
                self.evaluate(),
                "HVAC Manager supervisor",
                eager_start=False,
            )

    async def evaluate(self):
        try:
            while self.evaluate_again and not self.closed:
                self.evaluate_again = False
                snapshot = self.snapshot
                bounds = window(
                    snapshot, self.settings, self.learning.boundary(snapshot)
                )
                self.status, demand = supervise(
                    snapshot,
                    self.control,
                    self.conditions,
                    {**self.settings, "_confirmed_away": self.confirmed_away()},
                    bounds,
                    self.plan,
                )
                await self.save_learning()
                await self.save_control()
                if snapshot is self.snapshot and not self.closed:
                    await self.actuator.evaluate(snapshot.now, demand)
                decision = (self.status, demand, self.control.fault)
                if decision != self.last_decision:
                    self.last_decision = decision
                    append_decision(
                        self.records.history,
                        {
                            "time": snapshot.now,
                            "status": self.status,
                            "demand": asdict(demand) if demand else None,
                            "fault": self.control.fault,
                        },
                    )
                self.publish()
        finally:
            self.evaluation = None

    @callback
    def request_plan(self):
        if validation := getattr(self, "return_validation", None):
            validation.preempt()
        self.plan_again = True
        if self.worker is None and not self.closed:
            self.worker = self.entry.async_create_background_task(
                self.hass,
                self.planning(),
                "HVAC Manager planning",
                eager_start=False,
            )

    def confirmed_away(self):
        decision = getattr(getattr(self, "presence", None), "decision", None)
        return getattr(decision, "state", None) == "away"

    async def planning(self):
        try:
            while self.plan_again and not self.closed:
                self.plan_again = False
                shadow_request = self.shadow_request
                self.shadow_request = None
                snapshot = self.snapshot
                sampled_now = (
                    shadow_request[1].now
                    if shadow_request is not None
                    else snapshot.now
                )
                model = self.model
                settings = {
                    **self.settings,
                    "_confirmed_away": self.confirmed_away(),
                    "mode_since": self.conditions.mode_since,
                    "manual_off": self.control.manual_off,
                    "last_cooling_end": self.metrics.last_cooling_end,
                    "action_minutes": (sampled_now - self.metrics.action_since) / MINUTE
                    if self.metrics.action_since
                    else 0.0,
                }
                if self.control.mode == "shadow" and hasattr(self, "adaptation"):
                    settings["_response"] = adaptive.profile(
                        self.adaptation, sampled_now.timestamp()
                    )
                if self.metrics.slow is not None:
                    settings["slow_temperature"] = self.metrics.slow
                if shadow_request is not None:
                    revision, snap, bounds, occupied, away, gas, cancellation = (
                        shadow_request
                    )
                    paths = {}
                    settings["_score_paths"] = paths
                    experiments = getattr(self, "experiments", None)
                    if experiments is not None:
                        settings["_shadow_evidence"] = experiments.capture()
                    result = await self.hass.async_add_executor_job(
                        search_recovery,
                        snap,
                        model,
                        settings,
                        gas,
                        bounds,
                        occupied,
                        away,
                        cancellation,
                    )
                    if (
                        not self.closed
                        and revision == self.shadow_revision
                        and self.control.mode == "shadow"
                    ):
                        current = max(
                            (self.shadow_observed, self.snapshot),
                            key=lambda sample: sample.now,
                        )
                        self.update_shadow(
                            replace(current, now=max(current.now, datetime.now(UTC)))
                        )
                    if (
                        not self.closed
                        and revision == self.shadow_revision
                        and not cancellation.is_set()
                        and self.control.mode == "shadow"
                    ):
                        status = (
                            "partial_search"
                            if result.comparison.partial
                            else "unavailable"
                            if result.comparison.disposition == "unverified"
                            else "evaluated"
                        )
                        self.shadow = {
                            **self.shadow,
                            "status": status,
                            "result": result,
                        }
                        if experiments is not None:
                            experiments.remember(result.replay)
                        if status == "evaluated" and (
                            scores := getattr(self, "performance", None)
                        ):
                            scores.issue_recovery(
                                snap, paths.get(result.comparison.chosen, ())
                            )
                        self.publish()
                    if not self.closed and (
                        self.plan is None
                        or self.plan.revision != self.snapshot.revision
                    ):
                        self.plan_again = True
                    continue
                day = snapshot.now.astimezone(CHICAGO).date()
                days = (day + timedelta(days=offset) for offset in (-1, 0, 1, 2))
                gas = {selected: self.gas_rate(selected) for selected in days}
                result = await self.hass.async_add_executor_job(
                    build_plan,
                    snapshot,
                    model,
                    settings,
                    gas,
                    window(snapshot, settings, self.learning.boundary(snapshot)),
                )
                if self.closed:
                    return
                if snapshot.revision == self.snapshot.revision:
                    self.plan = result
                    self.metrics.archive(snapshot.now, snapshot.forecasts, result)
                    if self.control.mode == "shadow" and (
                        scores := getattr(self, "performance", None)
                    ):
                        scores.issue(
                            snapshot, result, model, settings.get("slow_temperature")
                        )
                    self.queue_evaluation()
                    self.publish()
                    if self.control.mode == "shadow" and hasattr(
                        self, "validation_task"
                    ):
                        self.schedule_validation(snapshot, model, settings, gas)
        finally:
            self.worker = None

    def schedule_validation(self, snap, model, settings, gas):
        if self.validation_task or self.closed:
            return
        data = self.experiments.data()
        flags = due(
            data,
            self.records.history.get("stage_calls", ()),
            snap.now,
            self.experiments.origin,
        )
        if not any(flags) and self.validation_loaded:
            return
        bounds = window(snap, settings, self.learning.boundary(snap))
        self.validation_task = self.entry.async_create_background_task(
            self.hass,
            self.validate_shadow(snap, model, settings, gas, bounds, data, flags),
            "HVAC Manager independent Shadow validation",
            eager_start=False,
        )

    async def validate_shadow(self, snap, model, settings, gas, bounds, data, flags):
        def active():
            return (
                not self.closed
                and self.control.mode == "shadow"
                and self.records.history.get("shadow_experiments") is data
            )

        try:
            fit, daily = flags
            if not self.validation_loaded:
                entity = settings.get("running")
                if entity and "recorder" in self.hass.config.components:
                    try:
                        from homeassistant.components.recorder import get_instance

                        samples = await get_instance(self.hass).async_add_executor_job(
                            recorder_closes,
                            self.hass,
                            entity,
                            snap.now - timedelta(days=30),
                            snap.now,
                        )
                        if not active():
                            return
                        if collect_closes(data["prices"], snap.now, samples):
                            self.experiments.price_revision += 1
                            fit = True
                    except Exception:
                        _LOGGER.exception("Shadow hourly average history unavailable")
                self.validation_loaded = True
            if not active() or not (fit or daily):
                return
            evidence = self.experiments.capture()
            report, episode = await self.hass.async_add_executor_job(
                run_checks,
                snap,
                model,
                settings,
                gas,
                bounds,
                evidence,
                fit,
                daily,
            )
            if not active():
                return
            if report:
                data["diagnostics"] = report
            if daily and snap.revision == self.snapshot.revision:
                data["replay_attempt"] = snap.now.timestamp()
                self.experiments.remember(episode)
            self.publish()
        except Exception:
            _LOGGER.exception("Independent Shadow validation failed")
        finally:
            self.validation_task = None

    @callback
    def schedule_boundary(self, now, peaks):
        cycle = self.settings.get("cycle_minutes", 0.0) * MINUTE
        next_boundary = min(
            (
                time
                for peak in peaks
                for time in (
                    peak.protect_from - cycle,
                    peak.protect_from,
                    peak.end,
                )
                if time > now
            ),
            default=None,
        )
        if next_boundary == self.next_boundary:
            return
        if self.boundary_unsub:
            self.boundary_unsub()
        self.next_boundary = next_boundary
        self.boundary_unsub = (
            async_track_point_in_utc_time(
                self.hass,
                self.reached_boundary,
                next_boundary,
            )
            if next_boundary
            else None
        )

    @callback
    def reached_boundary(self, now):
        self.boundary_unsub = None
        self.next_boundary = None
        self.refresh()

    @callback
    def publish(self):
        payload = (
            self.revision,
            self.status,
            self.snapshot.thermostat,
            self.snapshot.indoor,
            self.snapshot.humidity,
            self.snapshot.outdoor,
            tuple(self.snapshot.quality.items()),
            self.plan,
            self.control.fault,
            self.control.pending,
            self.control.acknowledged,
            self.control.mode,
            self.control.owned_pause,
            self.control.manual_off,
            tuple(self.control.released),
            self.control.hold,
            self.control.ready,
            self.learning.version,
            self.metrics.sample_at,
            tuple(self.gas_rows),
            self.presence.decision,
            self.shadow,
        )
        if payload != self.last_publication_payload:
            self.last_publication_payload = payload
            for listener in tuple(self.listeners):
                listener()
            if self.dashboard_ready:
                self.publish_dashboard()

    @callback
    def publish_dashboard(self):
        async_dispatcher_send(
            self.hass,
            f"{SIGNAL_SNAPSHOT}_{self.entry.entry_id}",
            None if self.closed else self,
        )

    async def tick(self, now):
        if self.closed:
            return
        self.refresh()
        if self.weather_failed and now.minute % 5 == 0:
            await self.refresh_weather(now)
        self.schedule_gas(now)
        self.schedule_realtime(now)
        if now - self.last_flush >= 15 * MINUTE:
            self.last_flush = now
            await self.save_history()
            await self.save_rates()
        if self.closed:
            return
        if now >= self.fit_at and self.fit_task is None:
            self.fit_at = self.next_fit(now + timedelta(days=1))
            self.fit_task = self.entry.async_create_background_task(
                self.hass,
                self.fit(),
                "HVAC Manager daily fit",
                eager_start=False,
            )

    def next_fit(self, now):
        local = now.astimezone(CHICAGO)
        day = (
            local.date()
            if self.records.history.get("last_fit") != local.date().isoformat()
            else (local.date() + timedelta(days=1))
        )
        return (
            datetime(day.year, day.month, day.day, tzinfo=CHICAGO).astimezone(UTC)
            + randint(1, 15) * MINUTE
        )

    async def fit(self):
        try:
            rows = list(self.records.history.get("observations", ()))
            model = await self.hass.async_add_executor_job(train, self.model, rows)
            if self.control.mode == "shadow" and hasattr(self, "adaptation"):
                source = "/".join(
                    str(self.settings.get(k))
                    for k in ("thermostat", "indoor", "humidity")
                )
                try:
                    report = await self.hass.async_add_executor_job(
                        adaptive.calibrate,
                        [r for r in rows if r.get("source") == source],
                        list(self.adaptation.get("events", ())),
                        datetime.now(UTC).timestamp(),
                        list(self.adaptation.get("samples", ())),
                        dict(self.settings),
                    )
                    if not self.closed and self.control.mode == "shadow":
                        self.adaptation["fit"] = report
                except Exception:
                    _LOGGER.exception("Shadow response fit failed")
                    self.adaptation.pop("fit", None)
            if not self.closed:
                self.model = model
                self.records.history["last_fit"] = (
                    datetime.now(UTC).astimezone(CHICAGO).date().isoformat()
                )
                await self.save_history()
                self.refresh()
        finally:
            self.fit_task = None

    async def save_history(self):
        async with self.history_lock:
            self.metrics.compact_history(datetime.now(UTC), self.prices)
            version = self.learning.version
            self.records.history["learning"] = self.learning.view()
            self.records.history["model"] = asdict(self.model)
            await self.records.save()
            self.learning_saved_version = version

    async def save_learning(self):
        if self.learning.version != self.learning_saved_version:
            await self.save_history()

    def gas_for(self, when):
        return self.gas_rate(when.astimezone(CHICAGO).date())

    def gas_rate(self, day):
        rows = select_rates(
            day,
            self.gas_versions,
            self.settings.get("gas_overrides", ()),
            self.gas_failures,
        )
        value = marginal(rows)
        return float(value) if value is not None else None

    @callback
    def schedule_gas(self, now):
        retry = self.gas_download_revision < DOWNLOAD_REVISION and self.gas_failures
        if (
            not self.closed
            and self.gas_task is None
            and (
                retry
                or self.gas_check is None
                or now - self.gas_check >= timedelta(days=1)
            )
        ):
            self.gas_task = self.entry.async_create_background_task(
                self.hass,
                self.update_gas(now),
                "HVAC Manager Nicor update",
                eager_start=False,
            )

    async def update_gas(self, now):
        self.gas_check = now
        self.gas_download_revision = DOWNLOAD_REVISION
        session = async_get_clientsession(self.hass)
        try:
            for component, document in DOCUMENTS.items():
                try:
                    pdf = await download_pdf(session, ROOT + document)
                    item = await self.hass.async_add_executor_job(
                        parse_pdf, component, pdf, now
                    )
                    self.gas_versions = merge_component(self.gas_versions, item)
                    self.gas_failures.discard(component)
                    ir.async_delete_issue(self.hass, DOMAIN, f"nicor_{component}")
                except (ClientError, TimeoutError, ValueError, PyPdfError):
                    self.gas_failures.add(component)
                    ir.async_create_issue(
                        self.hass,
                        DOMAIN,
                        f"nicor_{component}",
                        is_fixable=False,
                        severity=ir.IssueSeverity.WARNING,
                        translation_key="nicor",
                        translation_placeholders={"component": component},
                    )
            self.refresh()
            await self.save_rates()
        finally:
            self.gas_task = None

    async def save_rates(self):
        await save_store(
            self.rate_store,
            {
                "check": self.gas_check.isoformat() if self.gas_check else None,
                "download_revision": self.gas_download_revision,
                "versions": [row.view() for row in self.gas_versions],
                "failures": sorted(self.gas_failures),
                "history": {
                    key.isoformat(): value for key, value in self.prices.history.items()
                },
                "supply_components": {
                    key.isoformat(): value
                    for key, value in self.prices.supply_components.items()
                },
            },
        )

    @callback
    def schedule_realtime(self, now):
        if (
            not self.settings["running"]
            or self.realtime_task
            or (self.last_raw_check and now - self.last_raw_check < 5 * MINUTE)
        ):
            return
        self.last_raw_check = now
        self.realtime_task = self.entry.async_create_background_task(
            self.hass,
            self.fetch_realtime(),
            "HVAC Manager ComEd publication metadata",
            eager_start=False,
        )

    async def fetch_realtime(self):
        try:
            session = async_get_clientsession(self.hass)
            async with (
                asyncio.timeout(10),
                session.get(
                    "https://hourlypricing.comed.com/api",
                    params={"type": "5minutefeed"},
                ) as response,
            ):
                response.raise_for_status()
                rows = await response.json(content_type=None)
            if isinstance(rows, list):
                self.raw_publications = tuple(
                    row for row in rows if isinstance(row, dict)
                )
                self.refresh()
        except (ClientError, TimeoutError, ValueError):
            pass
        finally:
            self.realtime_task = None

    async def refresh_weather(self, now=None):
        entity = self.settings["weather"]
        if self.closed or not entity or self.weather_task is not None:
            return
        self.weather_task = self.entry.async_create_background_task(
            self.hass,
            self.fetch_weather(entity),
            "HVAC Manager weather",
            eager_start=False,
        )

    async def fetch_weather(self, entity):
        from homeassistant.exceptions import HomeAssistantError

        try:
            state = self.hass.states.get(entity)
            registry = entity_registry.async_get(self.hass)
            if not supports("weather", registry.async_get(entity), state):
                raise ValueError(
                    "selected WeatherFlow entity or hourly capability unavailable"
                )
            response = await self.hass.services.async_call(
                WEATHER,
                "get_forecasts",
                {"entity_id": entity, "type": "hourly"},
                blocking=True,
                return_response=True,
            )
            retrieved = datetime.now(UTC)
            primary = selected_weather_slots(
                response, entity, self.hass.states.get(entity), retrieved
            )
            state = self.hass.states.get(entity)
            quality = weather_quality(
                retrieved, state, current_weather_slot(retrieved, state, primary), False
            )
            if not quality.startswith("available"):
                raise ValueError(quality)
            nws = self.settings.get("nws")
            nws_entry = registry.async_get(nws) if nws else None
            if nws_entry is not None and nws_entry.platform == "nws":
                try:
                    response = await self.hass.services.async_call(
                        WEATHER,
                        "get_forecasts",
                        {"entity_id": nws, "type": "hourly"},
                        blocking=True,
                        return_response=True,
                    )
                    nws_payload = (
                        response.get(nws) if isinstance(response, dict) else None
                    )
                    metadata = (
                        nws_payload.get("forecast")
                        if isinstance(nws_payload, dict)
                        else None
                    )
                    fallback = {
                        slot.start: slot
                        for slot in weather_slots(
                            [row for row in metadata if isinstance(row, dict)]
                            if isinstance(metadata, (list, tuple))
                            else (),
                            attrs(self.hass.states.get(nws)),
                            None,
                        )
                    }
                    primary = tuple(
                        replace(
                            slot,
                            condition=slot.condition or fallback[slot.start].condition,
                            precipitation=slot.precipitation
                            if slot.precipitation is not None
                            else fallback[slot.start].precipitation,
                        )
                        if slot.start in fallback
                        else slot
                        for slot in primary
                    )
                except (HomeAssistantError, TimeoutError):
                    pass
            self.forecast = primary
            self.weather_failed = False
            self.refresh()
        except (HomeAssistantError, TimeoutError, ValueError) as err:
            self.forecast = ()
            self.weather_failed = (
                str(err)
                if isinstance(err, ValueError)
                else "selected WeatherFlow refresh failed"
            )
            self.refresh()
        finally:
            self.weather_task = None

    def _coverage_repair(self, coverage, masked):
        # HVAC Manager is single-entry. Reuse its existing repair key on upgrade.
        warning = coverage["warning"] if coverage else masked
        if (
            coverage
            and coverage["status"] == "combined_unverified"
            and not warning
            and (
                getattr(self, "coverage_issue", None)
                or (
                    not getattr(self, "coverage_checked", False)
                    and ir.async_get(self.hass).async_get_issue(DOMAIN, "masked_price")
                )
            )
        ):
            # Keep a persistent warning through the transient template refresh.
            if not getattr(self, "coverage_checked", False):
                self.coverage_issue = ("restored",)
            return
        detail = None
        if warning:
            missing = coverage["missing"] if coverage else []
            times = ", ".join(
                datetime.fromtimestamp(t, CHICAGO).strftime("%H:%M %Z") for t in missing
            )
            reason = coverage["status"] if coverage else "missing_supply"
            detail = (reason, times, masked)
        if getattr(self, "coverage_issue", None) == detail and getattr(
            self, "coverage_checked", False
        ):
            return
        if warning:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                "masked_price",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="masked_price" if masked else "price_coverage",
                translation_placeholders={
                    "hours": times or "delivery day",
                    "source": f"{self.settings.get('raw_da')} / {self.settings.get('day_ahead')}",
                    "reason": reason.replace("_", " "),
                },
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, "masked_price")
        self.coverage_issue = detail
        self.coverage_checked = True

    @callback
    def refresh(self):
        if self.closed:
            return
        selected = ecobee_entity(self.hass, self.configured_settings)
        automatic = imported_thresholds(self.hass, selected)
        if selected != self.ecobee or automatic != self.ecobee_import:
            self.ecobee = selected
            self.ecobee_import = automatic
            self.settings = equipment_settings(
                self.configured_settings, self.ecobee, automatic
            )
            if scores := getattr(self, "performance", None):
                scores.configure(self.settings)
        self.settings["_stage_unpaired"] = bool(
            self.settings.get("stage_source") and selected is None
        )
        registry = entity_registry.async_get(self.hass)
        weather = self.settings.get("weather")
        self.settings["_weather_unavailable"] = bool(
            weather
            and not supports(
                "weather", registry.async_get(weather), self.hass.states.get(weather)
            )
        )
        old = self.snapshot
        self.snapshot = read_snapshot(
            self.hass,
            self.settings,
            datetime.now(UTC),
            self.revision,
            self.forecast,
            weather_failed=self.weather_failed,
        )
        snapshot = self.snapshot

        def state(key):
            return self.hass.states.get(self.settings.get(key, ""))

        da_st, raw_da, rt_st = (
            state(key) for key in ("day_ahead", "raw_da", "running")
        )
        da, masked, coverage, self.coverage_wait = validate(
            snapshot.now,
            attrs(da_st),
            attrs(raw_da),
            getattr(da_st, "last_updated", None),
            getattr(raw_da, "last_updated", None),
            self.settings,
            getattr(self, "coverage_wait", None),
            evidence=polling_evidence(self.hass, registry, self.settings.get("raw_da")),
        )
        self.coverage = coverage
        self.masked_price = masked
        self._coverage_repair(coverage, masked)
        if coverage:
            self.prices.history = {
                t: item
                for t, item in self.prices.history.items()
                if t < hour(snapshot.now)
                or t.timestamp() not in coverage["missing"]
                or not item[1].startswith("day-ahead")
            }
        corrections = self.prices.ingest_supply_corrections(
            snapshot.now, attrs(rt_st).get("hourly_supply_corrections")
        )
        for start in corrections:
            self.metrics.preserve_supply_correction(
                start, self.prices.supply_components[start]
            )
        raw_rows = attrs(state("raw_rt")).get("prices") or ()
        count, pub = publication_slots(
            snapshot.now, tuple(raw_rows) + self.raw_publications
        )
        running = (
            dollars(rt_st.state) if snapshot.quality["running"] == "fresh" else None
        )
        if snapshot.quality["running"] == "fresh" and running is None:
            snapshot.quality["running"] = "invalid"
        if (
            rt_st
            and snapshot.quality["running"] in ("fresh", "stale")
            and (
                reported(rt_st, ("interval_updated_at", "last_success")) or snapshot.now
            )
            < hour(snapshot.now)
        ):
            running = None
            snapshot.quality["running"] = "previous billing hour"
        forecasts = self.prices.update(
            snapshot.now, da, running, pub, count, snapshot.forecasts
        )
        if pub is None and running is not None:
            snapshot.quality["running"] = (
                "fresh reported average · slot count unavailable"
            )
        if not da:
            snapshot.quality["day_ahead"] = "no usable dated combined curve"
        forecasts = publication_policy(
            snapshot.now,
            forecasts,
            snapshot.quality,
            coverage,
            configured=bool(self.settings.get("running")),
            live=running is not None,
            seen=self.prices.realtime is not None,
        )
        self.prices.expected = forecasts[0].price
        tier = self.tier.update(
            snapshot.now, forecasts[0].price, running is not None, pub, self.settings
        )
        lead = (peak_run_on(self.settings, 8) + 2) * MINUTE
        sources = []
        used = set()
        for key in ("pjm", "comed"):
            entity = self.settings.get(key)
            valid = (
                entity
                and entity not in used
                and supports(key, registry.async_get(entity), state(key))
            )
            if entity:
                used.add(entity)
            if entity and not valid:
                snapshot.quality[key] = (
                    "selected PJM Sensor identity or capability unavailable"
                )
            sources.append(
                (
                    key,
                    attrs(state(key)),
                    bool(valid) and snapshot.quality[key] in ("fresh", PEAK_HEARTBEAT),
                )
            )
        if any(self.settings.get(role) and not fresh for role, _, fresh in sources):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                "peak_source",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="peak_source",
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, "peak_source")
        self.provider_status = provider_status(
            self.hass, self.settings, snapshot.now, snapshot.quality
        )
        for key in ("pjm", "comed"):
            if (
                number(attrs(state(key)).get("max_daily_curtailment_minutes"))
                is not None
            ):
                self.provider_status[key]["limitation"] = (
                    "Provider activation is limited by its daily curtailment cap"
                )
        declared = peak_declarations(
            snapshot.now,
            sources,
            lead,
            hour_ending=tuple(
                key
                for key in ("pjm", "comed")
                if self.settings.get(f"{key}_hour_ending")
            ),
            report_times={key: reported(state(key)) for key in ("pjm", "comed")},
        )
        self.control.peaks = refresh_peaks(
            snapshot.now,
            self.control.peaks,
            declared,
            {key for key, _, fresh in sources if fresh},
        )
        self.control.released = {
            key: end for key, end in self.control.released.items() if end > snapshot.now
        }
        peaks = usable_peaks(self.control, snapshot.now)
        self.schedule_boundary(snapshot.now, peaks)
        # Accounting keeps the billing hours and providers even when the control
        # schedule merges adjacent mandatory intervals.
        billing_peaks = {
            peak.id: peak
            for peak in self.control.peaks
            if peak.id not in self.control.released
        }
        self.recovery_events = {
            key: peak
            for key, peak in self.recovery_events.items()
            if key not in self.control.released
            and (peak.protect_from <= snapshot.now or key in billing_peaks)
        }
        self.recovery_events.update(billing_peaks)
        accounting_events = tuple(self.recovery_events.values())
        self.recovery_events = {
            key: peak
            for key, peak in self.recovery_events.items()
            if snapshot.now < peak.end + 6 * HOUR
        }
        self.records.history["accounting_events"] = [
            asdict(peak) for peak in self.recovery_events.values()
        ]
        self.conditions.update(snapshot)
        actual = snapshot.thermostat
        previous = self.control.hold
        if previous and snapshot.now >= previous.end:
            if (
                snapshot.indoor is None
                or True in snapshot.doors
                or self.control.fault
                or any(peak.protect_from <= snapshot.now < peak.end for peak in peaks)
            ):
                self.learning.pending = None
            self.learning.finish(snapshot.now, self.settings)
            self.control.hold = None
            previous = None
        if self.control.ready and snapshot.now >= self.control.ready.time + 15 * MINUTE:
            self.control.ready = None
        if self.initial or (old and old.thermostat.mode == "unavailable"):
            reconcile_start(self.control, actual)
            self.initial = False
        elif (
            old
            and old.thermostat != actual
            and not commanded_echo(
                actual,
                self.control.pending,
                self.control.acknowledged,
                old.thermostat,
            )
        ):
            active = next(
                (p for p in peaks if p.protect_from <= snapshot.now < p.end), None
            )
            external_change(
                self.control,
                old.thermostat,
                actual,
                snapshot.now,
                self.settings,
                during_peak=active is not None,
                during_door=self.conditions.paused,
            )
            if (
                self.control.hold is not previous or self.control.manual_off
            ) and self.control.pending:
                self.control.pending = None
            if self.control.hold is not previous and active and self.control.hold:
                self.control.hold = replace(
                    self.control.hold,
                    end=active.end + self.settings["hold_hours"] * timedelta(hours=1),
                )
        if actual.mode in ("heat", "cool", "heat_cool", "auto") and (
            old is None or old.thermostat.mode != actual.mode
        ):
            self.conditions.mode_since = snapshot.now
        self.snapshot = replace(
            snapshot,
            forecasts=forecasts,
            tier=tier,
            peaks=peaks,
            hold=self.control.hold,
            ready=self.control.ready,
            intended_mode=self.control.intended_mode,
            humid=self.conditions.humid,
        )
        excluded = bool(
            self.conditions.paused
            or self.control.fault
            or snapshot.indoor is None
            or actual.mode == "unavailable"
            or any(door is not False for door in snapshot.doors)
            or any(p.protect_from <= snapshot.now < p.end for p in peaks)
        )
        if excluded:
            self.learning.pending = None
        if self.control.hold and self.control.hold is not previous:
            self.learning.observe(self.snapshot, self.control.hold, excluded=excluded)
            append_decision(
                self.records.history,
                {
                    "time": snapshot.now,
                    "status": "External thermostat adjustment",
                    "hold": asdict(self.control.hold),
                },
            )
        self.control.learned_version = self.learning.version
        self.refresh_presence(snapshot.now)
        if self.snapshot.ready is None:
            self.snapshot = replace(
                self.snapshot, ready=self.learning.ready(self.snapshot)
            )
        outdoor_fresh = (
            not self.settings.get("_weather_unavailable")
            and freshness(snapshot.now, state("weather"), 30) == "fresh"
        )
        self.metrics.observe(
            self.snapshot,
            self.settings,
            self.prices,
            self.gas_for,
            self.plan,
            accounting_events,
            window(self.snapshot, self.settings, self.learning.boundary(self.snapshot)),
            capture_shadow=self.control.mode == "shadow",
            outdoor_fresh=outdoor_fresh,
        )
        if scores := getattr(self, "performance", None):
            if hasattr(self, "adaptation"):
                if self.control.mode == "shadow":
                    adaptive.observe(self.adaptation, self.snapshot, self.settings)
                else:
                    self.adaptation.pop("last", None)
            scores.observe(self.snapshot, self.control.mode == "shadow", outdoor_fresh)
        if dashboard := getattr(self, "dashboard", None):
            if coverage:
                for stamp in coverage["missing"]:
                    dashboard.quotes.pop(stamp, None)
            dashboard.observe(self.snapshot, da)
        self.experiments.observe(
            self.snapshot,
            self.model,
            self.metrics.slow,
            self.control.mode == "shadow",
            da,
            running,
            self.prices,
            {
                stamp: self.prices.history.get(stamp, (None, "unavailable"))
                for stamp in corrections
            },
            outdoor_fresh,
            coverage["missing"] if coverage else (),
        )
        if self.control.mode == "shadow" and hasattr(self.experiments, "data"):
            sample = last_average(rt_st, snapshot.now) if running is not None else None
            if collect_closes(
                self.experiments.data()["prices"],
                snapshot.now,
                [sample] if sample else [],
            ):
                self.experiments.price_revision += 1
        self.gas_rows = select_rates(
            snapshot.now.astimezone(CHICAGO).date(),
            self.gas_versions,
            self.settings.get("gas_overrides", ()),
            self.gas_failures,
        )
        self.gas_price = marginal(self.gas_rows)
        if learning := getattr(self, "return_learning", None):
            try:
                learning.refresh(self.snapshot.now)
                if learning.people:
                    self.return_validation.observe(self.snapshot.now)
            except (TypeError, ValueError, KeyError):
                _LOGGER.exception("Unable to refresh resident return observations")
        self.update_shadow(self.snapshot)
        if scores and scores.recovery_pending:
            scores.check_deadline(self.snapshot.now, self.shadow.get("deadline"))
        if cooling := getattr(self, "cooling", None):
            if self.control.mode == "shadow" and actual.mode == "cool":
                try:
                    # Mandatory intervals already include the supervisor's locks and releases.
                    signals = advisory(
                        self.snapshot,
                        sources,
                        lead,
                        self.control.released,
                        hour_ending=tuple(
                            k
                            for k in ("pjm", "comed")
                            if self.settings.get(f"{k}_hour_ending")
                        ),
                        report_times={k: reported(state(k)) for k in ("pjm", "comed")},
                    )
                    cooling.refresh(self, self.snapshot, da, signals)
                except (TypeError, KeyError, ValueError, ArithmeticError):
                    cooling.clear("unavailable")
                    _LOGGER.exception("Cooling inputs unavailable")
            else:
                cooling.clear()
        planning_inputs = (
            self.confirmed_away(),
            forecasts,
            tier,
            peaks,
            self.snapshot.hold,
            self.snapshot.ready,
            self.snapshot.doors,
            self.control.intended_mode,
            self.control.manual_off,
            self.conditions.humid,
            self.gas_price,
            self.model.version,
            self.snapshot.quality["indoor"],
            actual.mode,
            self.snapshot.quality["weather"],
            self.learning.version,
            pub,
            self.control.mode,
            self.settings.get("peak_verified"),
            self.settings.get("ecobee_thresholds"),
        )
        if (
            self.next_plan is None
            or snapshot.now >= self.next_plan
            or planning_inputs != self.planning_inputs
        ):
            self.revision += 1
            self.snapshot = replace(
                self.snapshot, revision=self.revision, model_version=self.model.version
            )
            self.next_plan = snapshot.now + 5 * MINUTE
            self.planning_inputs = planning_inputs
            self.request_plan()
        self.queue_evaluation()
        self.publish()

    async def shutdown(self, _event):
        """Home Assistant awaits this listener before entering final write."""
        self.shutdown_unsub = None
        await self.stop()

    async def stop(self):
        async with self.stop_lock:
            if self.stopped:
                return
            await self._stop()
            self.stopped = True

    async def _stop(self):
        self.closed = True
        cooling = getattr(self, "cooling", None)
        if cooling:
            cooling.clear()
        learning = getattr(self, "return_learning", None)
        if learning:
            self.return_validation.reset()
            learning.close(datetime.now(UTC))
        if self.shadow_cancel is not None:
            self.shadow_cancel.set()
        for unsubscribe in self.presence_unsub:
            unsubscribe()
        self.presence_unsub.clear()
        if self.shutdown_unsub:
            self.shutdown_unsub()
            self.shutdown_unsub = None
        if self.dashboard_ready:
            self.publish_dashboard()
        self.actuator.closed = True
        if self.boundary_unsub:
            self.boundary_unsub()
        if self.actuator.ack_unsub:
            self.actuator.ack_unsub()
        for unsubscribe in self.unsub:
            unsubscribe()
        self.unsub.clear()
        tasks = [
            task
            for task in (
                self.weather_task,
                cooling.task if cooling else None,
                self.gas_task,
                self.worker,
                getattr(self, "validation_task", None),
                self.fit_task,
                self.realtime_task,
                self.evaluation,
            )
            if task
        ]
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.save_control()
        self.metrics.finish_heating_start()
        self.metrics.stage_recovery.finish()
        self.metrics.full_calls.finish()
        await self.save_history()
        await self.save_rates()
        if learning and (learning.seed or learning.replayed):
            await learning.save()
        self.listeners.clear()
