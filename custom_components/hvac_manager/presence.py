"""Evaluate configured household presence for Shadow diagnostics."""

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from json import dumps

from .const import CHICAGO
from .inputs import UNAVAILABLE, freshness
from .types import ReturnDeadline

PRESENCE_MODES = ("disabled", "phones", "occupancy", "either", "guarded")
PHONE_MODES = ("phones", "either", "guarded")
SENSOR_MODES = ("occupancy", "either", "guarded")
DEFAULT_GRACE_MINUTES = 15
DEFAULT_TRACKER_AGE_MINUTES = 180
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def linked_trackers(person):
    return tuple(person.attributes.get("device_trackers", ())) if person else ()


def phone_presence(states, person_id, exclusions, now, max_age, primary=None):
    person = states.get(person_id)
    if not person or person.state in UNAVAILABLE:
        return None
    links = linked_trackers(person)
    if primary:
        # A secondary device can veto vacancy but never establish departure.
        if any(
            getattr(states.get(link), "state", None) == "home"
            for link in links
            if link not in exclusions
        ):
            return True
        if primary not in links or primary in exclusions:
            return None
        return (
            False if freshness(now, states.get(primary), max_age) == "fresh" else None
        )
    if not links and not exclusions:
        if person.state == "home":
            return True
        source = person.attributes.get("source")
        report = states.get(source) if source else person
        if freshness(now, report, max_age) == "fresh" and report.state != "home":
            return False
        return None

    trackers = [states.get(entity) for entity in links if entity not in exclusions]
    if any(state and state.state == "home" for state in trackers):
        return True
    if trackers and all(
        freshness(now, state, max_age) == "fresh" for state in trackers
    ):
        return False
    return None


@dataclass(frozen=True)
class PresenceDecision:
    state: str = "disabled"
    reason: str = "Presence monitoring is disabled"
    quality: str = "disabled"


class Presence:
    def __init__(self, config=None):
        config = config or {}
        self.mode = config.get("mode", "disabled")
        self.people = tuple(config.get("people", ()))
        self.primary = config.get("primary_trackers", {})
        self.exclusions = config.get("exclusions", {})
        self.occupancy = tuple(config.get("occupancy", ()))
        self.motion = tuple(config.get("motion", ()))
        self.guests = config.get("guests")
        self.grace = timedelta(minutes=DEFAULT_GRACE_MINUTES)
        self.max_age = config.get("tracker_age_minutes", DEFAULT_TRACKER_AGE_MINUTES)
        self.away_since = None
        self.uncertain_since = None
        self.last_update = None
        self.decision = PresenceDecision()
        self.residents_home = ()

    def reset(self):
        self.away_since = self.uncertain_since = None
        self.decision = PresenceDecision(
            "uncertain", "Vacancy must be confirmed again", "pending"
        )

    def entities(self, states):
        if self.mode == "disabled":
            return ()
        people = self.people if self.mode in PHONE_MODES else ()
        reports = {person: states.get(person) for person in people}
        devices = (
            tracker
            for person, report in reports.items()
            if report is not None
            for tracker in linked_trackers(report) or (report.attributes.get("source"),)
            if tracker and tracker not in self.exclusions.get(person, ())
        )
        sensors = self.occupancy + self.motion if self.mode in SENSOR_MODES else ()
        guests = (self.guests,) if self.guests else ()
        return tuple(dict.fromkeys((*people, *devices, *sensors, *guests)))

    def update(self, states, now):
        if self.mode == "disabled":
            return
        now = now.astimezone(UTC)
        if self.last_update is not None and now < self.last_update:
            self.reset()
        self.last_update = now
        guests = states.get(self.guests) if self.guests else None
        people = (
            {
                p: phone_presence(
                    states,
                    p,
                    self.exclusions.get(p, ()),
                    now,
                    self.max_age,
                    self.primary.get(p),
                )
                for p in self.people
            }
            if self.mode in PHONE_MODES
            else {}
        )
        self.residents_home = tuple(
            person for person, present in people.items() if present is True
        )
        sensors = (
            [states.get(entity) for entity in self.occupancy]
            if self.mode in SENSOR_MODES
            else []
        )
        motion = self.motion if self.mode in SENSOR_MODES else ()
        indoor = any(s and s.state == "on" for s in sensors)
        if guests and guests.state == "on":
            occupied = "Guests home override"
        elif self.residents_home:
            occupied = "A selected resident is home"
        elif indoor or any(
            getattr(states.get(entity), "state", None) == "on" for entity in motion
        ):
            occupied = "Indoor activity or occupancy detected"
            if self.mode == "guarded":
                occupied = (
                    "Indoor occupancy detected" if indoor else "Indoor motion detected"
                )
        else:
            occupied = None

        phones_clear = bool(people) and all(value is False for value in people.values())
        clear = "Selected residents are away" if phones_clear else None
        if self.mode == "guarded":
            # Indoor signals can veto a phone-based vacancy, never establish it.
            if not sensors or not all(
                getattr(states.get(entity), "state", None) == "off"
                for entity in (*self.occupancy, *motion)
            ):
                clear = None
        elif (
            not clear
            and sensors
            and all(
                # Available binary sensors report state transitions. The phone
                # age budget is unrelated to how long a room has been clear.
                getattr(sensor, "state", None) == "off"
                and not getattr(sensor, "attributes", {}).get("restored")
                for sensor in sensors
            )
        ):
            clear = "Selected occupancy areas are clear"
        if occupied:
            self.reset()
            self.decision = PresenceDecision("occupied", occupied, "positive")
            return
        guest_missing = self.guests and getattr(guests, "state", None) != "off"
        if not clear or guest_missing:
            reason = (
                "Guest override unavailable"
                if guest_missing
                else "Indoor evidence incomplete or unavailable"
                if sensors and not clear and (phones_clear or not people)
                else "Phone reports inconclusive and indoor evidence incomplete"
                if sensors
                else "Waiting for fresh away reports from all residents"
            )
            if self.mode == "guarded":
                # A new continuous grace period is required after an interruption.
                self.away_since = None
            if self.decision.state in ("away", "frozen"):
                self.uncertain_since = self.uncertain_since or now
                if now - self.uncertain_since < timedelta(minutes=5):
                    self.decision = PresenceDecision("frozen", reason, "uncertain")
                    return
            self.reset()
            self.decision = PresenceDecision("uncertain", reason, "uncertain")
            return
        if self.uncertain_since is not None and now - self.uncertain_since >= timedelta(
            minutes=5
        ):
            self.reset()
        self.uncertain_since = None
        self.away_since = self.away_since or now
        self.decision = (
            PresenceDecision("away", clear, "confirmed")
            if now - self.away_since >= self.grace
            else PresenceDecision(
                "uncertain", "Waiting for fifteen minutes of vacancy", "pending"
            )
        )


def civil_occurrence(day, value):
    local = datetime.combine(day, time.fromisoformat(value))
    original = local
    while True:
        instants = sorted(
            {
                aware.astimezone(UTC)
                for fold in (0, 1)
                if (aware := local.replace(tzinfo=CHICAGO, fold=fold))
                .astimezone(UTC)
                .astimezone(CHICAGO)
                .replace(tzinfo=None)
                == local
            }
        )
        if instants:
            adjustment = (
                f"Advanced to {local:%H:%M} Chicago after DST gap"
                if local != original
                else "Earlier Chicago occurrence at DST fallback"
                if len(instants) > 1
                else None
            )
            return instants[0], adjustment
        local = local.replace(second=0, microsecond=0) + timedelta(minutes=1)


class ReturnPolicy:
    def __init__(self, config):
        self.config = config or {}
        self.enabled = self.config.get("recovery_enabled", False)
        self.signature = dumps(self.config, sort_keys=True)

    def upcoming(self, presence, now, consumed):
        schedules = self.config.get("returns", {})
        owners = ("household",) if presence.mode == "occupancy" else presence.people
        today = now.astimezone(CHICAGO).date()
        results = []
        for offset in range(8):
            day = today + timedelta(days=offset)
            for owner in owners:
                value = schedules.get(owner, {}).get(WEEKDAYS[day.weekday()])
                key = f"{owner}/{day}"
                if value and key not in consumed:
                    stamp, adjustment = civil_occurrence(day, value)
                    if stamp > now:
                        results.append(
                            ReturnDeadline(stamp, "scheduled", key, adjustment)
                        )
        return sorted(results, key=lambda item: (item.time, item.occurrence))

    def update(self, presence, now, stored, explicit, learned, predictions=()):
        """Resolve the Shadow deadline without writing to the Ready by service state."""
        if not self.enabled or presence.mode == "disabled":
            deadline = explicit or learned
            return (
                (
                    ReturnDeadline(deadline.time, "explicit" if explicit else "learned")
                    if deadline
                    else None
                ),
                (),
                False,
            )
        now = now.astimezone(UTC)
        consumed = stored.setdefault("consumed", {})
        for key, stamp in tuple(consumed.items()):
            if now - datetime.fromisoformat(stamp) > timedelta(days=14):
                del consumed[key]
        pending = stored.get("pending")
        if pending and pending["schedule"] != self.signature:
            stored.pop("pending")
            pending = None
        home = presence.decision.state == "occupied"
        due = datetime.fromisoformat(pending["time"]) if pending else None
        # Household-only inputs can cancel a proposal immediately, but only
        # selected resident evidence can attribute an early return to its owner.
        matched = (
            home
            and pending
            and pending["id"].rpartition("/")[0] in presence.residents_home
        )
        if due is not None and (matched or due <= now):
            consumed[pending["id"]] = now.isoformat()
            stored.pop("pending")
            if not home and not explicit:
                presence.reset()
                if now < due + timedelta(minutes=30):
                    stored["occupied_until"] = (due + timedelta(minutes=30)).isoformat()
        missed = stored.get("occupied_until")
        if missed and (home or datetime.fromisoformat(missed) <= now):
            stored.pop("occupied_until")
            if not home:
                presence.reset()
            missed = None
        away = presence.decision.state in ("away", "frozen") and not missed
        upcoming = self.upcoming(presence, now, consumed) if away else []
        if away and (predictions or (pending and pending.get("predicted"))):
            # A prediction shares its scheduled occurrence. Favor the saved
            # schedule on ties and never move an accepted prediction later.
            by_id = {item.occurrence: item for item in upcoming}
            for item in predictions:
                key = item.occurrence
                if key in consumed or item.time <= now:
                    continue
                if (
                    pending
                    and pending.get("predicted")
                    and pending["id"] == key
                    and due
                ):
                    item = ReturnDeadline(min(item.time, due), "predicted", key)
                elif presence.decision.state == "frozen":
                    continue
                if key not in by_id or item.time < by_id[key].time:
                    by_id[key] = item
            upcoming = sorted(
                by_id.values(), key=lambda row: (row.time, row.occurrence)
            )
            if (
                pending
                and pending.get("predicted")
                and not any(
                    item.occurrence == pending["id"] and item.source == "predicted"
                    for item in upcoming
                )
            ):
                stored.pop("pending", None)
        if explicit:
            return (
                ReturnDeadline(explicit.time, "explicit"),
                tuple(row for row in upcoming if row.time < explicit.time),
                bool(missed),
            )
        if upcoming:
            first = upcoming[0]
            stored["pending"] = {
                "id": first.occurrence,
                "time": first.time.isoformat(),
                "schedule": self.signature,
            }
            if first.source == "predicted":
                stored["pending"]["predicted"] = True
            return first, (), False
        if learned and home and not missed:
            return ReturnDeadline(learned.time, "learned"), (), False
        return None, (), bool(missed)
