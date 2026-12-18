"""Prospective return validation. Collect facts now and score only closed absences."""

from collections import deque
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from statistics import median
from threading import Event

from .const import CHICAGO
from .inputs import HOUR, MINUTE
from .presence import WEEKDAYS, civil_occurrence
from .recovery import thermostat_target
from .return_learning import EPISODE_LIMIT, RETENTION
from .return_replay import Trial, outcome, paired_thermal, summarize, timing
from .supervisor import window
from .types import Demand, ReturnDeadline


def prior_median(rows, observer, departure, now):
    day = departure.astimezone(CHICAGO).date()
    minutes = []
    for row in rows:
        if (
            row.quality != "verified"
            or row.weekday != day.weekday()
            or row.generation != observer.generation
            or row.known >= now
            or row.arrival is None
            or row.arrival >= now
            or row.arrival > row.known
            or row.departure >= departure
        ):
            continue
        local = row.arrival.astimezone(CHICAGO)
        minutes.append(
            (local.date() - row.departure.astimezone(CHICAGO).date()).days * 1440
            + local.hour * 60
            + local.minute
        )
    if not minutes:
        return None
    days, m = divmod(int(median(minutes)), 1440)
    return civil_occurrence(day + timedelta(days=days), f"{m // 60:02}:{m % 60:02}")[0]


def capture(manager):
    """Copy only planner inputs. This snapshot never enters the Store."""
    snap = manager.snapshot
    mode = manager.control.intended_mode
    if (
        manager.presence.decision.state != "away"
        or manager.control.ready
        or manager.control.manual_off
        or manager.control.fault
        or manager.conditions.paused
        or snap.hold
        or any(door is not False for door in snap.doors)
        or snap.indoor is None
        or mode not in ("heat", "cool")
        or snap.thermostat.mode == "unavailable"
        or not manager.returns.enabled
    ):
        return None
    bounds = tuple(window(snap, manager.settings, manager.learning.boundary(snap)))
    targets = manager.returns.config.get("targets", {})
    if any(f"{mode}_{k}" not in targets for k in ("occupied", "away")):
        return None
    occupied, away = (
        thermostat_target(targets[f"{mode}_{k}"], snap.thermostat, bounds)
        for k in ("occupied", "away")
    )
    if (
        None in (occupied, away)
        or (mode == "heat" and occupied < away)
        or (mode == "cool" and occupied > away)
    ):
        return None

    settings = {
        **manager.settings,
        "mode_since": manager.conditions.mode_since,
        "last_cooling_end": manager.metrics.last_cooling_end,
        "action_minutes": (snap.now - manager.metrics.action_since) / MINUTE
        if manager.metrics.action_since
        else 0.0,
    }
    if manager.metrics.slow is not None:
        settings["slow_temperature"] = manager.metrics.slow
    settings.pop("return_learning", None)
    settings.pop("presence", None)
    if manager.experiments is not None:
        settings["_shadow_evidence"] = manager.experiments.capture()
    gas = dict(manager.recovery_evidence(snap)[2])
    return deepcopy(
        Trial(
            snap,
            manager.model,
            settings,
            gas,
            bounds,
            Demand(mode, occupied),
            away,
            snap.now,
        )
    )


class ReturnValidation:
    """Only live observations can enter the paired gate. Restart loses open trials."""

    def __init__(self, manager):
        self.manager = manager
        self.learning = manager.return_learning
        self.open = {}
        self.queue = deque(maxlen=4)
        self.worker = None
        self.cancel = None
        self.epoch = self.learning.epoch

    def proposals(self, now):
        """Only validated opt-ins with complete coverage can advance a deadline."""
        manager = self.manager
        if (
            manager.control.mode != "shadow"
            or self.epoch != self.learning.epoch
            or not self.open
            or manager.presence.decision.state not in ("away", "frozen")
            or manager.presence.mode == "occupancy"
        ):
            return ()
        proposals = []
        today = now.astimezone(CHICAGO).date()
        for person in manager.presence.people:
            key = self.learning.resident_keys.get(person)
            observer = self.learning.observers.get(key)
            trial = self.open.get(key)
            schedules = manager.returns.config.get("returns", {}).get(person, {})
            fixed = schedules.get(WEEKDAYS[today.weekday()])
            covered = bool(fixed and civil_occurrence(today, fixed)[0] > now)
            if (
                observer
                and trial
                and observer.pending
                and observer.pending.arrival is None
                and observer.generation == trial["generation"]
                and observer.pending.departure == trial["departure"]
                and trial["version"] == self.version()
                and self.learning.approved(person, WEEKDAYS[trial["weekday"]])
                and self.summary(person, now)["eligible"]
            ):
                due = trial["predicted"]
                if trial["updates"]:
                    latest = trial["updates"][-1][-1]
                    due = datetime.fromisoformat(latest) if latest else None
                pending = manager.control.shadow_return.get("pending", {})
                if (
                    pending.get("predicted")
                    and pending["id"].rpartition("/")[0] == person
                ):
                    accepted = datetime.fromisoformat(pending["time"])
                    due = min(accepted, due) if due else accepted
                if due and now < due <= now + 36 * HOUR:
                    day = due.astimezone(CHICAGO).date()
                    if day == trial["departure"].astimezone(
                        CHICAGO
                    ).date() or self.learning.approved(person, WEEKDAYS[day.weekday()]):
                        proposals.append(
                            ReturnDeadline(due, "predicted", f"{person}/{day}")
                        )
                        covered = True
            if not covered:
                return ()
        return tuple(proposals)

    def revision(self):
        return (
            self.learning.epoch,
            tuple(
                (
                    key,
                    trial["generation"],
                    trial["departure"],
                    trial["version"],
                    self.learning.approved(person, WEEKDAYS[trial["weekday"]]),
                )
                for person, key in self.learning.resident_keys.items()
                if (trial := self.open.get(key))
            ),
        )

    def version(self):
        return self.learning.fingerprint(
            "validation-v1", self.manager.returns.signature
        )

    def summary(self, person, now, *, weekday=None):
        key = self.learning.resident_keys.get(person)
        observer = self.learning.observers.get(key)
        if not observer:
            return summarize([])
        dep = observer.pending.departure if observer.pending else now
        if weekday is None:
            weekday = dep.astimezone(CHICAGO).weekday()
        version = self.version()
        return summarize(
            [
                (
                    r
                    if not r.get("scored_at")
                    or datetime.fromisoformat(r["scored_at"]) < now
                    else {**r, "thermal": None}
                )
                for r in self.learning.validation.get(key, ())
                if r["weekday"] == weekday
                and not r.get("warmup")
                and r["generation"] == observer.generation
                and r["version"] == version
                and datetime.fromisoformat(r["known"]) < now
                and datetime.fromisoformat(r["departure"]) >= now - RETENTION
            ]
        )

    def forget(self, key):
        """Discard one resident without invalidating other individual forecasts."""
        self.open.pop(key, None)
        # A household snapshot may contain a forgotten resident's proposal.
        for trial in self.open.values():
            for field in ("frame", "first", "earliest", "end", "unattributed"):
                trial.pop(field, None)
        self.queue = deque(
            (record for record in self.queue if record[0] != key), maxlen=4
        )
        self.epoch = self.learning.epoch

    def preempt(self):
        if self.cancel:
            self.cancel.set()

    def reset(self):
        self.preempt()
        self.open.clear()
        self.queue.clear()
        self.epoch = self.learning.epoch
        if self.worker:
            self.worker.cancel()
            self.worker = None

    def observe(self, now):
        from .return_forecast import predict

        manager = self.manager
        if self.epoch != self.learning.epoch or manager.control.mode != "shadow":
            self.reset()
        if not self.learning.people or manager.control.mode != "shadow":
            return
        for key, trial in tuple(self.open.items()):
            observer = self.learning.observers.get(key)
            if not observer or observer.generation != trial["generation"]:
                self.open.pop(key)
                continue
            if observer.pending and observer.pending.departure == trial["departure"]:
                continue
            self.open.pop(key)
            row = next(
                (
                    r
                    for r in self.learning.history.episodes.get(key, ())
                    if r.key == (observer.generation, trial["departure"])
                ),
                None,
            )
            if (
                row
                and row.arrival
                and row.quality == "verified"
                and row.arrival > trial["decision"]
            ):
                self.close(key, trial, row)
        for person, key in self.learning.resident_keys.items():
            observer = self.learning.observers.get(key)
            pending = observer.pending if observer else None
            if (
                not pending
                or not pending.confirmed
                or pending.arrival
                or pending.confirmed > now
            ):
                continue
            dep = pending.departure
            rows = self.learning.history.episodes.get(key, ())
            if key not in self.open:
                day = dep.astimezone(CHICAGO).date()
                value = (
                    manager.returns.config.get("returns", {})
                    .get(person, {})
                    .get(WEEKDAYS[day.weekday()])
                )
                fixed = civil_occurrence(day, value)[0] if value else None
                if fixed and fixed <= now:
                    fixed = None
                estimate = predict(rows, key, observer.generation, dep, now)
                self.open[key] = dict(
                    departure=dep,
                    decision=now,
                    prior=prior_median(rows, observer, dep, now),
                    fixed=fixed,
                    predicted=estimate.deadline,
                    quantiles={
                        q: t.isoformat()
                        for q in ("q10", "q25", "q50")
                        if (t := getattr(estimate, q, None)) is not None
                    },
                    generation=observer.generation,
                    version=self.version(),
                    reason=estimate.reason,
                    weekday=day.weekday(),
                    warmup=len(
                        {
                            r.departure.astimezone(CHICAGO).date()
                            for r in rows
                            if r.known < now
                            and r.generation == observer.generation
                            and r.quality == "verified"
                            and r.weekday == day.weekday()
                        }
                    )
                    < 8,
                    updates=[],
                )
            trial = self.open[key]
            elapsed = int((now - trial["decision"]) / (15 * MINUTE))
            previous = trial["updates"][-1][0] if trial["updates"] else 0
            if previous < elapsed <= 144:
                estimate = predict(rows, key, observer.generation, dep, now)
                trial["updates"].append(
                    (
                        elapsed,
                        now.isoformat(),
                        estimate.deadline.isoformat() if estimate.deadline else None,
                    )
                )
        self.household(now)
        self.schedule(now)

    def household(self, now):
        manager = self.manager
        if not self.open:
            return
        if manager.presence.decision.state != "away":
            # Guests or an unattributed occupancy event must never count as a resident return.
            for trial in self.open.values():
                if "frame" in trial and "end" not in trial:
                    trial["end"] = now
                    trial["unattributed"] = not manager.presence.residents_home
            return
        if any("frame" in t or "end" in t for t in self.open.values()):
            return
        if any(
            self.learning.resident_keys.get(p) not in self.open
            for p in manager.presence.people
        ):
            return
        if any(
            o.pending and o.pending.arrival for o in self.learning.observers.values()
        ):
            return
        dates = [t["fixed"] for t in self.open.values() if t["fixed"]]
        first = min(dates, default=None)
        if first and first <= now:
            return
        proposals = [t["predicted"] for t in self.open.values() if t["predicted"]]
        if proposals and min(proposals) <= now:
            return
        if any(t.get("warmup") for t in self.open.values()):
            return
        frame = capture(manager)
        if frame is None:
            return
        for trial in self.open.values():
            trial.update(
                frame=frame, first=first, earliest=min(proposals, default=None)
            )

    def close(self, key, trial, row):
        frame = trial.pop("frame", None)
        first = trial.pop("first", None)
        ended = trial.pop("end", None)
        unrelated = trial.pop("unattributed", False)
        predicted = trial.pop("earliest", None)
        if frame:
            for other in self.open.values():
                if other.get("frame") is frame:
                    other.setdefault("end", row.arrival)
                    other["unattributed"] = True
        data = outcome(**trial, actual=row.arrival, known=row.known.isoformat())
        # Replay every later decision as an advance-only policy. Score it
        # separately so the first forecast still contributes exactly one vote.
        accepted = min(
            (d for d in (trial["fixed"], trial["predicted"]) if d), default=None
        )
        for _, stamp, due in trial["updates"]:
            at = datetime.fromisoformat(stamp)
            if at >= row.arrival or (accepted and accepted <= at):
                break
            if due:
                proposed = datetime.fromisoformat(due)
                if proposed > at and (accepted is None or proposed < accepted):
                    accepted = proposed
        data["updated_policy"] = timing(accepted or trial["prior"], row.arrival)
        data["alternatives"] = {
            q: timing(datetime.fromisoformat(t), row.arrival)
            for q, t in data.pop("quantiles", {}).items()
        }
        data["thermal"] = {
            "reason": "unattributed_occupancy" if unrelated else "no_matched_vacancy"
        }
        if (
            frame
            and not unrelated
            and (not ended or abs(ended - row.arrival) <= 2 * MINUTE)
        ):
            policy = min((t for t in (first, predicted) if t), default=None)
            data["household"] = {
                "baseline": timing(first, row.arrival),
                "forecast": timing(predicted, row.arrival),
                "policy": timing(policy, row.arrival),
            }
            data["thermal"] = {"reason": "awaiting_settlement"}
            if len(self.queue) == self.queue.maxlen:
                self.queue[0][1]["thermal"] = {"reason": "replay_queue_full"}
            self.queue.append((key, data, frame, first, policy, row.arrival))
        records = self.learning.validation.setdefault(key, [])
        records.append(data)
        del records[:-EPISODE_LIMIT]
        self.learning.dirty()

    def schedule(self, now):
        if self.worker or not self.queue or self.manager.worker is not None:
            return
        key, data, frame, first, policy, actual = self.queue[0]
        if now < frame.captured + 37 * HOUR:
            return
        self.queue.popleft()
        if data not in self.learning.validation.get(key, ()):
            return
        prices = (
            self.manager.experiments.capture()["hourly"]
            if self.manager.experiments
            else ()
        )
        settled = {
            datetime.fromtimestamp(r["hour"], UTC): r["final"]
            for r in prices
            if "final" in r
            and r["hour"] + 3600 <= r.get("final_at", 0) <= now.timestamp()
        }
        self.cancel = Event()
        self.worker = self.manager.entry.async_create_background_task(
            self.manager.hass,
            self.score(
                key, data, frame, first, policy, actual, settled, cancel=self.cancel
            ),
            "Validate one closed Shadow return",
            eager_start=False,
        )

    async def score(self, key, data, *args, cancel=None):
        try:
            try:
                result = await self.manager.hass.async_add_executor_job(
                    paired_thermal, *args, cancel
                )
            except (ValueError, KeyError, ArithmeticError, TypeError):
                result = {"reason": "replay_failed"}
            if not self.manager.closed and data in self.learning.validation.get(
                key, ()
            ):
                if cancel and cancel.is_set():
                    if cancel is self.cancel and len(self.queue) < self.queue.maxlen:
                        self.queue.appendleft((key, data, *args[:-1]))
                    else:
                        data["thermal"] = {"reason": "interrupted"}
                        self.learning.dirty()
                    return
                data["thermal"] = result
                data["scored_at"] = datetime.now(UTC).isoformat()
                self.learning.dirty()
        finally:
            if self.cancel is cancel:
                self.worker = self.cancel = None
