"""Home Assistant presence adapter and private return-learning storage."""

from asyncio import Lock
from collections import Counter
from dataclasses import asdict
from datetime import timedelta
from hmac import digest
from uuid import uuid4

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_state_report_event,
)
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .inputs import UNAVAILABLE, reported, timestamp
from .presence import DEFAULT_TRACKER_AGE_MINUTES, WEEKDAYS, linked_trackers
from .return_learning import (
    EPISODE_LIMIT,
    RETENTION,
    WORK_LIMIT,
    Report,
    ResidentObservation,
    ReturnHistory,
    episode,
    read_episode,
    replay_episodes,
)
from .return_learning_options import return_learning_mode
from .storage import save_store

RECORDER_LIMIT = 10_000


def return_learning_store(hass, entry_id):
    return Store(
        hass,
        1,
        f"{DOMAIN}.{entry_id}.return_learning",
        private=True,
        atomic_writes=True,
    )


def recorder_changes(hass, sources, start, now):
    """Query only state changes, keeping exclusively three normalized states."""
    from homeassistant.components.recorder.history import state_changes_during_period

    changes = {}
    for source in sources:
        results = state_changes_during_period(
            hass,
            start,
            now,
            source,
            no_attributes=True,
            limit=RECORDER_LIMIT,
            include_start_time_state=False,
        ).get(source, ())
        if len(results) == RECORDER_LIMIT:
            raise HomeAssistantError("Recorder return history exceeds the replay limit")
        changes[source] = [
            (
                state.last_changed,
                "home"
                if state.state == "home"
                else "missing"
                if state.state in UNAVAILABLE
                else "away",
            )
            for state in results
        ]
    return changes


class ReturnLearning:
    def __init__(self, hass, entry_id, settings, presence):
        self.hass = hass
        self.store = return_learning_store(hass, entry_id)
        settings, presence = settings or {}, presence or {}
        self.selected = tuple(dict.fromkeys(presence.get("people", ())))
        people = set(settings.get("people", ()))
        self.configured_people = tuple(
            person for person in self.selected if person in people
        )
        self.mode = return_learning_mode(settings)
        self.control_lock = Lock()
        self.people = self.configured_people if self.mode != "off" else ()
        self.approvals = settings.get("approvals", {})
        self.approval_bindings = settings.get("approval_bindings", {})
        self.zones = frozenset(settings.get("work_zones", ())) - {"zone.home"}
        self.primary = presence.get("primary_trackers", {})
        self.exclusions = presence.get("exclusions", {})
        self.max_age = timedelta(
            minutes=presence.get("tracker_age_minutes", DEFAULT_TRACKER_AGE_MINUTES)
        )
        self.work_hours_people = frozenset(settings.get("work_hours_people", ()))
        self.work_limit = timedelta(
            hours=min(16, max(1, int(settings.get("work_hours", 12))))
        )
        self.history = ReturnHistory()
        self.metadata = {}
        self.validation = {}
        self.observers = {}
        self.resident_keys = {}
        self.sources = {}
        self.topology = {}
        self.last_reports = {}
        self.shared = set()
        self.entities = ()
        self.unsubscribers = []
        self.seed = None
        self.started = None
        self.replayed = self.replaying = self.closed = False
        self.epoch = 0
        self.version = 0
        self.pruned = None

    async def start(self, now):
        saved = await self.store.async_load() or {}
        self.seed = saved.get("seed")
        self.metadata = saved.get("metadata", {})
        self.validation = saved.get("validation", {})
        for rows in self.validation.values():
            for row in rows:
                if (row.get("thermal") or {}).get("reason") == "awaiting_settlement":
                    row["thermal"] = {"reason": "restart_before_replay"}
        self.history = ReturnHistory(read_episode(row) for row in saved.get("rows", ()))
        self.replayed = saved.get("replayed", False)
        self.started = now
        for resident, generation, departure, arrival in saved.get("pending", ()):
            departed, arrived = timestamp(departure), timestamp(arrival)
            if departed and departed <= now:
                self.history.add(
                    episode(
                        resident,
                        generation,
                        departed,
                        arrived,
                        now,
                        "rejected",
                        "restart",
                    )
                )
        self.prune(now)
        if saved.get("pending") or saved:
            self.dirty()

    def fingerprint(self, purpose, *values):
        return digest(
            self.seed.encode(), "\0".join((purpose, *values)).encode(), "sha256"
        ).hex()

    def binding(self, person):
        if self.seed and (
            meta := self.metadata.get(self.fingerprint("resident", person))
        ):
            return f"{meta['key']}:{meta['generation']}"
        return None

    def person_for(self, resident):
        return next(
            (
                person
                for person in self.configured_people
                if (binding := self.binding(person))
                and binding.split(":")[0] == resident
            ),
            None,
        )

    def approved_days(self, person):
        binding = self.binding(person)
        if binding is None or self.approval_bindings.get(person) != binding:
            return ()
        return tuple(day for day in WEEKDAYS if day in self.approvals.get(person, ()))

    def approved(self, person, weekday):
        return (
            self.mode == "suggest"
            and person in self.people
            and weekday in self.approved_days(person)
        )

    @callback
    def apply_controls(self, settings, now):
        self.mode = return_learning_mode(settings)
        self.approvals = settings.get("approvals", {})
        self.approval_bindings = settings.get("approval_bindings", {})
        if self.mode == "off":
            if self.people:
                self.epoch += 1
            self.people = ()
            self.unsubscribe()
            self.entities = ()
            self.last_reports.clear()
            for observer in self.observers.values():
                if self.history.add(observer.interrupt(now, "paused")):
                    self.dirty()
            self.observers.clear()
        elif not self.people:
            self.people = self.configured_people
            self.started = now
            self.refresh(now)

    def refresh_sources(self, now):
        states = self.hass.states
        for person in self.selected:
            state = states.get(person)
            if state is None or state.state in UNAVAILABLE or state.last_updated > now:
                continue
            links = linked_trackers(state) or (state.attributes.get("source"),)
            self.topology[person] = tuple(
                sorted(
                    {
                        source
                        for source in links
                        if source
                        and source.startswith("device_tracker.")
                        and source not in self.exclusions.get(person, ())
                    }
                )
            )
        count = Counter(source for links in self.topology.values() for source in links)
        for person in self.people:
            sources = self.topology.get(person, ())
            primary = self.primary.get(person)
            if primary:
                sources = (primary,) if primary in sources else ()
            self.sources[person] = tuple(
                source for source in sources if count[source] == 1
            )
            if sources and not self.sources[person]:
                self.shared.add(person)
            else:
                self.shared.discard(person)
            if not self.seed:
                self.seed = uuid4().hex
            alias = self.fingerprint("resident", person)
            key = self.resident_keys.get(person)
            source_key = self.fingerprint("sources", *self.sources[person])
            meta = self.metadata.get(alias)
            if meta and person not in self.topology:
                self.resident_keys[person] = meta["key"]
                continue
            if not meta:
                meta = {"key": uuid4().hex, "generation": 1, "sources": source_key}
                self.metadata[alias] = meta
                self.dirty()
            elif source_key != meta["sources"]:
                old = self.observers.pop(key, None)
                if old:
                    self.history.add(old.interrupt(now, "tracker_changed"))
                self.validation.pop(meta["key"], None)
                meta["generation"] += 1
                meta["sources"] = source_key
                self.dirty()
            self.resident_keys[person] = key = meta["key"]
            if key not in self.observers:
                self.observers[key] = ResidentObservation(
                    key,
                    meta["generation"],
                    self.started if not self.entities else now,
                    self.max_age,
                    self.work_limit
                    if not self.work_hours_people or person in self.work_hours_people
                    else WORK_LIMIT,
                )

    def work_names(self):
        zones = self.hass.states.async_all("zone")
        names = Counter(state.name for state in zones)
        return {
            state.name
            for state in zones
            if state.entity_id in self.zones
            and state.state not in UNAVAILABLE
            and names[state.name] == 1
        }

    @callback
    def state_changed(self, event):
        changed = event.data["entity_id"]
        current = event.data.get("new_state")
        previous = event.data.get("old_state")
        self.refresh(
            event.time_fired,
            work_entry=changed
            if previous
            and previous.state not in UNAVAILABLE
            and current
            and previous.state != current.state
            else None,
            event_state=(changed, current),
            event_report=event.data.get("last_reported", event.time_fired),
        )

    @callback
    def refresh(self, now, *, work_entry=None, event_state=None, event_report=None):
        if self.started is None or self.closed:
            return
        if not self.people:
            if self.seed and now - self.pruned >= timedelta(hours=1):
                self.prune(now)
            return
        self.refresh_sources(now)
        entities = tuple(
            dict.fromkeys(
                (
                    *self.selected,
                    *sorted(self.zones),
                    *(
                        source
                        for sources in self.topology.values()
                        for source in sources
                    ),
                )
            )
        )
        if entities != self.entities:
            self.unsubscribe()
            self.entities = entities
            self.last_reports = {
                source: report
                for source, report in self.last_reports.items()
                if source in entities
            }
            self.unsubscribers = [
                subscribe(self.hass, entities, self.state_changed)
                for subscribe in (
                    async_track_state_change_event,
                    async_track_state_report_event,
                )
            ]
        states = self.hass.states
        work = self.work_names() if self.zones else ()
        for person, key in self.resident_keys.items():
            observer = self.observers.get(key)
            if observer is None:
                continue
            resident = states.get(person)
            blocked = (
                "resident_unavailable"
                if not resident or resident.state in UNAVAILABLE
                else "shared_tracker"
                if person in self.shared
                else None
            )
            reports = {}
            for source in self.sources[person]:
                own_event = event_state and event_state[0] == source
                state = event_state[1] if own_event else states.get(source)
                label = getattr(state, "state", None)
                at = event_report if own_event else reported(state)
                if at is not None and at > now:
                    reports[source] = self.last_reports.get(source, Report("missing"))
                else:
                    reports[source] = self.last_reports[source] = Report(
                        "missing"
                        if label in UNAVAILABLE
                        else "home"
                        if label == "home"
                        else "work"
                        if label in work and label != "not_home"
                        else "away",
                        at,
                    )
            before = observer.pending
            result = observer.update(
                now, reports, blocked=blocked, work_entry=work_entry
            )
            if self.history.add(result) or before != observer.pending:
                self.dirty()
        if self.pruned is None or now - self.pruned >= timedelta(hours=1):
            self.prune(now)

    def prune(self, now):
        before = sum(map(len, self.history.episodes.values()))
        self.history.prune(now)
        selected = (
            {self.fingerprint("resident", person) for person in self.selected}
            if self.seed
            else set()
        )
        for alias, meta in tuple(self.metadata.items()):
            if alias not in selected and meta["key"] not in self.history.episodes:
                del self.metadata[alias]
                self.validation.pop(meta["key"], None)
        for resident, rows in tuple(self.validation.items()):
            self.validation[resident] = [
                row
                for row in rows
                if (departure := timestamp(row.get("departure")))
                and departure >= now - RETENTION
            ][-EPISODE_LIMIT:]
        self.pruned = now
        if before != sum(map(len, self.history.episodes.values())):
            self.dirty()

    def payload(self):
        rows = []
        for episodes in self.history.episodes.values():
            for item in episodes:
                row = asdict(item)
                for field in ("departure", "arrival", "known"):
                    if row[field] is not None:
                        row[field] = row[field].isoformat()
                rows.append(row)
        pending = [
            (
                key,
                observer.generation,
                active.departure.isoformat(),
                active.arrival.isoformat() if active.arrival else None,
            )
            for key, observer in self.observers.items()
            if (active := observer.pending)
        ]
        return {
            "seed": self.seed,
            "metadata": self.metadata,
            "replayed": self.replayed,
            "rows": rows,
            "pending": pending,
            "validation": self.validation,
        }

    @callback
    def dirty(self):
        self.version += 1
        if not self.closed:
            self.store.async_delay_save(self.payload, 5)

    def summary(self):
        people = []
        for meta in self.metadata.values():
            key, generation = meta["key"], meta["generation"]
            rows = self.history.episodes.get(key, ())
            observer = self.observers.get(key)
            people.append(
                {
                    "resident": key,
                    "generation": generation,
                    "observed": sum(row.quality == "verified" for row in rows),
                    "provisional": sum(row.quality == "provisional" for row in rows),
                    "rejected": sum(row.quality == "rejected" for row in rows),
                    "eligible": sum(
                        row.quality == "verified" and row.generation == generation
                        for row in rows
                    ),
                    "rejected_reasons": dict(
                        Counter(row.reason for row in rows if row.quality == "rejected")
                    ),
                    "evidence": observer.evidence.reason if observer else "inactive",
                    "last_observation": max((row.known for row in rows), default=None),
                }
            )
        return {
            "mode": self.mode,
            "enabled": bool(self.people),
            "replayed": self.replayed,
            "residents": people,
        }

    async def replay(self, now):
        from homeassistant.components.recorder import get_instance, is_entity_recorded

        if self.closed or self.replayed or self.replaying or not self.people:
            raise HomeAssistantError(
                "Recorder replay is unavailable or already requested"
            )
        if "recorder" not in self.hass.config.components:
            raise HomeAssistantError("Recorder is unavailable")
        topology = {
            key: (self.observers[key].generation, self.sources[person])
            for person, key in self.resident_keys.items()
            if key in self.observers
            and self.sources[person]
            and all(
                is_entity_recorded(self.hass, source) for source in self.sources[person]
            )
        }
        if not topology:
            raise HomeAssistantError("No eligible tracker history is recorded")
        epoch, self.replaying = self.epoch, True
        try:
            changes = await get_instance(self.hass).async_add_executor_job(
                recorder_changes,
                self.hass,
                tuple(
                    sorted(
                        {source for _, links in topology.values() for source in links}
                    )
                ),
                now - RETENTION,
                now,
            )
            if self.closed or self.epoch != epoch:
                raise HomeAssistantError(
                    "Return history changed during Recorder replay"
                )
            for key, (generation, links) in topology.items():
                observer = self.observers.get(key)
                if observer is None or observer.generation != generation:
                    continue
                for row in replay_episodes(
                    key,
                    generation,
                    {source: changes[source] for source in links},
                    max(now, observer.latest),
                ):
                    if (
                        observer.pending is None
                        or row.arrival <= observer.pending.departure
                    ):
                        self.history.add(row)
            self.replayed = True
            self.prune(now)
            await self.save()
        finally:
            self.replaying = False

    async def forget(self, now, resident=None):
        if resident is not None and not any(
            meta["key"] == resident for meta in self.metadata.values()
        ):
            raise HomeAssistantError("Unknown resident history")
        self.epoch += 1
        for alias, meta in tuple(self.metadata.items()):
            key = meta["key"]
            if resident is None or key == resident:
                self.history.remove(key)
                self.validation.pop(key, None)
                self.observers.pop(key, None)
                del self.metadata[alias]
        self.resident_keys = {
            person: key
            for person, key in self.resident_keys.items()
            if resident is not None and key != resident
        }
        if resident is None:
            self.seed = None
        await self.save()

    async def save(self):
        self.version += 1
        await save_store(self.store, self.payload())

    def unsubscribe(self):
        for unsubscribe in self.unsubscribers:
            unsubscribe()
        self.unsubscribers.clear()

    def close(self, now):
        if self.closed:
            return
        self.closed = True
        self.unsubscribe()
        for observer in self.observers.values():
            self.history.add(observer.interrupt(now, "restart"))
        if self.seed or self.replayed:
            self.prune(now)

    def disable(self):
        self.closed = True
        self.people = ()
        self.seed = None
        self.replayed = False
        self.unsubscribe()
