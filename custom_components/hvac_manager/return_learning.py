"""Observation-only resident return episodes, independent of household control."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from itertools import groupby

from .const import CHICAGO

AWAY_GRACE = timedelta(minutes=15)
HOME_GRACE = timedelta(minutes=5)
WORK_LIMIT = timedelta(hours=12)
RETENTION = timedelta(days=180)
EPISODE_LIMIT = 500


@dataclass(frozen=True)
class Episode:
    resident: str
    generation: int
    departure: datetime
    arrival: datetime | None
    known: datetime
    weekday: int
    quality: str
    reason: str | None = None

    @property
    def key(self):
        return self.generation, self.departure


@dataclass(frozen=True)
class Pending:
    departure: datetime
    confirmed: datetime | None = None
    arrival: datetime | None = None


@dataclass(frozen=True)
class Report:
    # The adapter strips location, attributes and named states before passing data.
    state: str
    at: datetime | None = None


@dataclass(frozen=True)
class Evidence:
    state: str
    reason: str
    valid_until: datetime | None = None


def episode(resident, generation, departure, arrival, known, quality, reason=None):
    return Episode(
        resident,
        generation,
        departure,
        arrival,
        known,
        departure.astimezone(CHICAGO).weekday(),
        quality,
        reason,
    )


class ResidentObservation:
    """Use only continuous evidence from this runtime and source generation."""

    def __init__(self, resident, generation, start, max_age, work_limit=WORK_LIMIT):
        self.resident = resident
        self.generation = generation
        self.start = start
        self.max_age = max_age
        self.work_limit = work_limit
        self.pending = None
        self.home_since = None
        self.armed = False
        self.work_expiry = {}
        self.latest = start
        self.evidence = Evidence("unknown", "awaiting_fresh_report")

    def close(self, now, quality, reason=None):
        if not self.pending:
            return None
        pending, self.pending = self.pending, None
        return episode(
            self.resident,
            self.generation,
            pending.departure,
            pending.arrival,
            now,
            quality,
            reason,
        )

    def interrupt(self, now, reason):
        self.armed = False
        self.home_since = None
        self.work_expiry.clear()
        return self.close(now, "rejected", reason)

    def classify(self, now, reports, work_entry, blocked):
        if blocked:
            return Evidence("unknown", blocked)
        home, away, missing = [], [], []
        on_exception = False
        for source, report in reports.items():
            fresh = report.at is not None and self.start <= report.at <= now
            expiry = report.at + self.max_age if fresh else None
            if report.state != "work":
                self.work_expiry.pop(source, None)
            elif source == work_entry and self.armed and expiry and now <= expiry:
                self.work_expiry.setdefault(source, report.at + self.work_limit)
            if report.state == "missing":
                missing.append("tracker_unavailable")
                continue
            extension = self.work_expiry.get(source)
            if extension:
                on_exception |= now > extension - self.work_limit + self.max_age
                expiry = extension
            if expiry is None or now > expiry:
                missing.append(
                    "work_exception_expired"
                    if extension and now > extension
                    else "tracker_report_stale"
                    if expiry
                    else "awaiting_fresh_report"
                )
            elif report.state == "home":
                home.append(expiry)
            else:
                away.append(expiry)
        if home:
            return Evidence("home", "fresh_home", max(home))
        if away and not missing:
            return Evidence(
                "away", "unchanged_at_work" if on_exception else "fresh_away", min(away)
            )
        return Evidence("unknown", missing[0] if missing else "no_eligible_trackers")

    def update(self, now, reports, *, work_entry=None, blocked=None):
        previous = self.evidence
        completed = None
        if now < self.latest:
            completed = self.interrupt(self.latest, "clock_reversed")
            self.start = self.latest = now
            previous = Evidence("unknown", "clock_reversed")
        self.latest = now
        if previous.valid_until and now > previous.valid_until:
            work_expired = any(
                expiry == previous.valid_until for expiry in self.work_expiry.values()
            )
            expired_work = self.work_expiry.copy() if work_expired else {}
            completed = (
                self.interrupt(
                    now,
                    "work_exception_expired"
                    if work_expired
                    else "tracker_report_stale",
                )
                or completed
            )
            self.work_expiry.update(expired_work)

        current = self.evidence = self.classify(now, reports, work_entry, blocked)
        if current.state == "unknown":
            expired_work = (
                self.work_expiry.copy()
                if current.reason == "work_exception_expired"
                else {}
            )
            completed = self.interrupt(now, current.reason) or completed
            self.work_expiry.update(expired_work)
            return completed
        if current.state == "home":
            self.work_expiry.clear()
            self.home_since = self.home_since or now
            if self.pending:
                if self.pending.confirmed is None:
                    completed = self.close(now, "rejected", "short_absence")
                elif self.pending.arrival is None:
                    self.pending = replace(self.pending, arrival=now)
            if now - self.home_since >= HOME_GRACE:
                self.armed = True
                return self.close(now, "verified") or completed
            return completed

        self.home_since = None
        if self.pending and self.pending.arrival is not None:
            return self.interrupt(now, "brief_home") or completed
        if self.armed and self.pending is None:
            self.pending = Pending(now)
        if (
            self.pending
            and self.pending.confirmed is None
            and now - self.pending.departure >= AWAY_GRACE
        ):
            self.pending = replace(self.pending, confirmed=now)
        return completed


def overlaps(left, right):
    if left.departure == right.departure:
        return True
    return left.departure < (right.arrival or right.known) and right.departure < (
        left.arrival or left.known
    )


class ReturnHistory:
    """Bound closed rows and keep live evidence ahead of provisional overlaps."""

    def __init__(self, rows=()):
        self.episodes = {}
        for row in rows:
            self.add(row)

    def prune(self, now):
        for resident, rows in tuple(self.episodes.items()):
            kept = sorted(
                (row for row in rows if now - RETENTION <= row.departure),
                key=lambda row: row.departure,
            )[-EPISODE_LIMIT:]
            if kept:
                self.episodes[resident] = kept
            else:
                del self.episodes[resident]

    def add(self, row):
        if row is None:
            return False
        rows = self.episodes.setdefault(row.resident, [])
        if any(
            (existing.key == row.key and existing.quality != "provisional")
            or (row.quality == "provisional" and overlaps(existing, row))
            for existing in rows
        ):
            return False
        rows[:] = [
            existing
            for existing in rows
            if existing.quality != "provisional" or not overlaps(existing, row)
        ]
        rows.append(row)
        if len(rows) > EPISODE_LIMIT:
            rows.sort(key=lambda item: item.departure)
            del rows[:-EPISODE_LIMIT]
        return True

    def remove(self, resident):
        self.episodes.pop(resident, None)


def replay_episodes(resident, generation, changes, known):
    """Reconstruct provisional intervals from sanitized Recorder state changes."""
    states = dict.fromkeys(changes)
    events = sorted(
        (at, source, state)
        for source, reports in changes.items()
        for at, state in reports
    )
    home_since = departure = arrival = None
    armed = False
    for at, simultaneous in groupby(events, key=lambda item: item[0]):
        if arrival and at - arrival >= HOME_GRACE:
            yield episode(
                resident,
                generation,
                departure,
                arrival,
                known,
                "provisional",
                "recorder_without_freshness",
            )
            departure = arrival = None
        states.update((source, state) for _, source, state in simultaneous)
        if "home" in states.values():
            home_since = home_since or at
            if departure and arrival is None:
                if at - departure >= AWAY_GRACE:
                    arrival = at
                else:
                    departure = None
        elif all(value == "away" for value in states.values()):
            if arrival:
                departure = arrival = None
                armed = False
            if home_since and at - home_since >= HOME_GRACE:
                armed = True
            if armed and departure is None:
                departure = at
            home_since = None
        else:
            armed = False
            home_since = departure = arrival = None
    if arrival and known - arrival >= HOME_GRACE:
        yield episode(
            resident,
            generation,
            departure,
            arrival,
            known,
            "provisional",
            "recorder_without_freshness",
        )


def read_episode(row):
    return Episode(
        **{
            **row,
            **{
                key: datetime.fromisoformat(row[key]).astimezone(UTC)
                for key in ("departure", "arrival", "known")
                if row.get(key)
            },
        }
    )
