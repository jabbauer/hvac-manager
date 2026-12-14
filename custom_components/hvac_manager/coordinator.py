"""Input subscriptions, bounded workers, and control scheduling."""

import asyncio
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from random import randint

from aiohttp import ClientError
from homeassistant.components.weather import DOMAIN as WEATHER
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import callback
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

from .actuator import Actuator, commanded_echo
from .const import CHICAGO, DEFAULTS, DOMAIN, POLICY, SIGNAL_SNAPSHOT
from .inputs import (
    HOUR,
    MINUTE,
    PEAK_HEARTBEAT,
    attrs,
    boolean,
    hour,
    read_snapshot,
    reported,
    timestamp,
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
from .planner import plan as build_plan
from .rates import Prices, PriceTier, day_ahead, dollars, publication_slots
from .storage import Records, append_decision, save_store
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


class Manager:
    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry
        self.settings = {**DEFAULTS, **POLICY, **entry.data, **entry.options}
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

    async def start(self):
        self.control = await self.records.load()
        self.model = Model(**self.records.history.get("model", {}))
        self.learning = Learning(self.records.history.get("learning"))
        self.learning_saved_version = self.learning.version
        self.metrics = Metrics(self.records.history)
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

    @callback
    def changed(self, event):
        self.refresh()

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
                    self.settings,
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
        self.plan_again = True
        if self.worker is None and not self.closed:
            self.worker = self.entry.async_create_background_task(
                self.hass,
                self.planning(),
                "HVAC Manager planning",
                eager_start=False,
            )

    async def planning(self):
        try:
            while self.plan_again and not self.closed:
                self.plan_again = False
                snapshot = self.snapshot
                model = self.model
                settings = {
                    **self.settings,
                    "mode_since": self.conditions.mode_since,
                    "manual_off": self.control.manual_off,
                    "action_minutes": (snapshot.now - self.metrics.action_since)
                    / MINUTE
                    if self.metrics.action_since
                    else 0.0,
                }
                if self.metrics.slow is not None:
                    settings["slow_temperature"] = self.metrics.slow
                day = snapshot.now.astimezone(CHICAGO).date()
                gas = {}
                for offset in (-1, 0, 1, 2):
                    selected = day + timedelta(days=offset)
                    value = marginal(
                        select_rates(
                            selected,
                            self.gas_versions,
                            settings.get("gas_overrides", ()),
                            self.gas_failures,
                        )
                    )
                    gas[selected] = float(value) if value is not None else None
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
                    self.queue_evaluation()
                    self.publish()
        finally:
            self.worker = None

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
            version = self.learning.version
            self.records.history["learning"] = self.learning.view()
            self.records.history["model"] = asdict(self.model)
            await self.records.save()
            self.learning_saved_version = version

    async def save_learning(self):
        if self.learning.version != self.learning_saved_version:
            await self.save_history()

    def gas_for(self, when):
        rows = select_rates(
            when.astimezone(CHICAGO).date(),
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
            response = await self.hass.services.async_call(
                WEATHER,
                "get_forecasts",
                {"entity_id": entity, "type": "hourly"},
                blocking=True,
                return_response=True,
            )
            state = attrs(self.hass.states.get(entity))
            payload = (response or {}).get(entity, {})
            issue = timestamp(
                payload.get("issued_at") or state.get("forecast_issued_at")
            )
            retrieved = datetime.now(UTC)
            primary = weather_slots(
                payload.get("forecast") or (), state, issue, retrieved=retrieved
            )
            if not any(
                slot.end > retrieved and slot.temperature is not None
                for slot in primary
            ):
                self.weather_failed = True
                self.refresh()
                return
            nws = self.settings.get("nws")
            if nws:
                try:
                    response = await self.hass.services.async_call(
                        WEATHER,
                        "get_forecasts",
                        {"entity_id": nws, "type": "hourly"},
                        blocking=True,
                        return_response=True,
                    )
                    nws_payload = (response or {}).get(nws, {})
                    fallback = {
                        slot.start: slot
                        for slot in weather_slots(
                            nws_payload.get("forecast", []),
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
                except HomeAssistantError:
                    pass
            self.forecast = primary
            self.weather_failed = False
            self.refresh()
        except HomeAssistantError:
            self.weather_failed = True
            self.refresh()
        finally:
            self.weather_task = None

    @callback
    def refresh(self):
        if self.closed:
            return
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
        da, masked = day_ahead(
            snapshot.now,
            attrs(da_st),
            attrs(raw_da),
            getattr(da_st, "last_updated", None),
            getattr(raw_da, "last_updated", None),
        )
        if self.settings["raw_da"] and not attrs(raw_da):
            # The installed h23 template can publish delivery alone. Require supply
            # coverage for this slot even when its validation sensor is unavailable.
            for start in tuple(da):
                if start.astimezone(CHICAGO).hour == 23:
                    del da[start]
                    masked = True
        if masked != self.masked_price:
            if masked:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    "masked_price",
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="masked_price",
                )
            else:
                ir.async_delete_issue(self.hass, DOMAIN, "masked_price")
            self.masked_price = masked
        correction_rows = attrs(rt_st).get("hourly_supply_corrections") or ()
        for row in (
            correction_rows if isinstance(correction_rows, (list, tuple)) else ()
        ):
            if not isinstance(row, dict):
                continue
            start = timestamp(row.get("interval_start"))
            if (
                start is None
                or start.minute
                or start.second
                or not timedelta() < snapshot.now - start <= 30 * 24 * HOUR
            ):
                continue
            if snapshot.now < start + HOUR:
                continue
            self.prices.finalize_supply(
                start,
                dollars(row.get("configured_combined_cents")),
                dollars(row.get("matching_supply_cents")),
                dollars(row.get("final_supply_cents")),
            )
        raw_rows = attrs(state("raw_rt")).get("prices") or ()
        count, pub = publication_slots(
            snapshot.now, tuple(raw_rows) + self.raw_publications
        )
        running = (
            dollars(rt_st.state) if snapshot.quality["running"] == "fresh" else None
        )
        if running is not None and rt_st.last_reported < hour(snapshot.now):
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
        tier = self.tier.update(
            snapshot.now, forecasts[0].price, running is not None, pub, self.settings
        )
        if any(
            snapshot.quality[key] not in ("fresh", PEAK_HEARTBEAT)
            for key in ("pjm", "comed")
        ):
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
        lead = (
            10 * MINUTE
            if self.settings.get("run_on_minutes") is None
            else (self.settings["run_on_minutes"] + 2) * MINUTE
        )
        sources = tuple(
            (key, attrs(state(key)), snapshot.quality[key] in ("fresh", PEAK_HEARTBEAT))
            for key in ("pjm", "comed")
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
        self.recovery_events = {
            key: peak
            for key, peak in self.recovery_events.items()
            if peak.protect_from <= snapshot.now
            or any(item.id == key for item in peaks)
        }
        self.recovery_events.update({peak.id: peak for peak in peaks})
        self.recovery_events = {
            key: peak
            for key, peak in self.recovery_events.items()
            if snapshot.now < peak.end + 6 * HOUR
        }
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
        if self.snapshot.ready is None:
            self.snapshot = replace(
                self.snapshot, ready=self.learning.ready(self.snapshot)
            )
        self.metrics.observe(
            self.snapshot,
            self.settings,
            self.prices,
            self.gas_for,
            self.plan,
            tuple(self.recovery_events.values()),
            window(self.snapshot, self.settings, self.learning.boundary(self.snapshot)),
        )
        self.gas_rows = select_rates(
            snapshot.now.astimezone(CHICAGO).date(),
            self.gas_versions,
            self.settings.get("gas_overrides", ()),
            self.gas_failures,
        )
        self.gas_price = marginal(self.gas_rows)
        planning_inputs = (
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
                self.gas_task,
                self.worker,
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
        self.metrics.stage_recovery.finish()
        await self.save_history()
        await self.save_rates()
        self.listeners.clear()
