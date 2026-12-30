"""Bounded, prospective Shadow scoring. Never used for training or control."""

import hashlib
import json
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite

from .const import CHICAGO, EQUIPMENT, POLICY
from .door_replay import TRACKS, Trial, add, exchange, report, valid
from .inputs import ECOBEE_REPORTING, ECOBEE_STAGE_MISMATCH

THERMAL_KEYS = (
    "thermostat",
    "stage_source",
    "indoor",
    "humidity",
    "weather",
    "door_1",
    "door_2",
    "ecobee_thresholds",
    "minimum_on_times",
    "separation",
    *EQUIPMENT,
)
SCORE_KEYS = ("score_days", "score_origins", "door_days")


def _scope(settings):
    encoded = json.dumps(settings, sort_keys=True, default=str).encode()
    return hashlib.sha256(encoded).hexdigest()[:16]


def _interrupt(rows_by_day):
    for rows in rows_by_day.values():
        for row in rows.values():
            for track in TRACKS:
                if count := row.pop(track + "_pending", 0):
                    add(row, track + "_restart", count)
            if count := row.pop("pending", 0):
                row["gap"] = row.get("gap", 0) + count


HORIZONS = (30, 60, 180)
QUARTER = 900
MAX_GAP = 120
TARGET_DELAY = 60
MATCH_SECONDS = 60
KEEP_DAYS = 30


def reading(snap):
    """Return an equipment state, keeping unknown stages explicit."""
    action = snap.thermostat.action
    if action == "heating":
        stage = snap.thermostat.heating_stage
        if (
            stage in (1, 2)
            and snap.quality.get("Heating stage") == f"Ecobee stage {stage}"
        ):
            return f"heat{stage}"
        return "unverified"
    if action in ("cooling", "fan", "off", "idle"):
        return action
    return "missing"


def segments(step):
    """Split only the modeled blower tail. Each boundary is an exclusive end."""
    start, end = step.start.timestamp(), step.end.timestamp()
    tail = min(end, start + step.fan_tail_minutes * 60)
    if tail > start:
        yield tail, "fan"
    if end > tail:
        action = step.action
        if action == "heating":
            action = (
                f"heat{step.heating_stage}"
                if step.heating_stage in (1, 2)
                else "unverified"
            )
        yield end, action or "missing"


@dataclass
class Window:
    day: str
    horizon: int
    initial: float
    predicted: float
    due: float
    path: deque
    mismatch: float = 0
    unknown: bool = False
    gap: bool = False
    active: bool = False
    trial: Trial | None = None

    def advance(self, start, stop, action):
        stop = min(stop, self.due)
        while start < stop and self.path:
            end, expected = self.path[0]
            duration = min(end, stop) - start
            if self.trial and duration > 0:
                self.trial.record(action, expected, duration)
            if "missing" in (action, expected):
                self.gap = True
            elif "unverified" in (action, expected):
                self.unknown = True
            elif expected != action:
                self.mismatch += duration
            elif action in ("heat1", "heat2", "cooling") and duration > 0:
                self.active = True
            if end <= stop:
                self.path.popleft()
            start = end

    def outcome(self, now, actual):
        if (
            self.gap
            or now - self.due > TARGET_DELAY
            or actual is None
            or not isfinite(actual)
        ):
            return "gap"
        if self.mismatch > MATCH_SECONDS:
            return "different"
        if self.unknown:
            return "unverified"
        return "matched"


class Performance:
    """One frozen origin per UTC quarter. Only daily aggregates survive restarts."""

    def __init__(self, history, settings=None):
        self.history = history
        self.startup = None
        self.pending = []
        self.recovery_pending = []
        self.recovery = {}
        self.previous = None
        self.day = None
        self.last_slot = history.get("score_slot", -1)
        _interrupt(history.get("score_days", {}))
        self.configure(settings or {})

    def configure(self, settings):
        # Match legacy scores only to their exact original settings. If ecobee
        # loads late, its earlier cohort can be resumed once thresholds arrive.
        h = self.history
        self.settings = dict(settings)
        thermal = {k: settings[k] for k in THERMAL_KEYS if k in settings}
        for key in ("door_width", "door_height", "door_efficiency"):
            if self.settings.get(key, POLICY[key]) != POLICY[key]:
                thermal[key] = self.settings[key]
        scope = "thermal:" + _scope(thermal)
        legacy = _scope({k: v for k, v in settings.items() if not k.startswith("_")})
        old = h.get("score_scope")
        if old in (scope, legacy):
            h["score_scope"] = scope
            return
        self.pending.clear()
        self.recovery_pending.clear()
        self.recovery.clear()
        self.previous = self.day = None
        self.startup = None
        _interrupt(h.get("score_days", {}))
        archive = h.setdefault("score_cohorts", {})
        previous = {key: h.pop(key, {}) for key in SCORE_KEYS}
        if old and any(previous.values()):
            archive[old] = previous
        restored = archive.pop(scope, None)
        if restored is None:
            restored = archive.pop(legacy, None)
        if restored:
            h.update(restored)
        h["score_scope"] = scope

    def archived_counts(self):
        return [
            sum(len(slots) for slots in cohort.get("score_origins", {}).values())
            for cohort in self.history.get("score_cohorts", {}).values()
        ]

    def bucket(self, window):
        days = self.history.setdefault("score_days", {})
        return days.setdefault(window.day, {}).setdefault(str(window.horizon), {})

    def issue(self, snap, plan, model=None, slow=None):
        """Freeze only the accepted plan, excluding late or superseded results."""
        if self.previous is None or not plan.steps or snap.indoor is None:
            return
        origin = snap.now.timestamp()
        slot = int(origin // QUARTER)
        if (
            slot <= self.last_slot
            or plan.revision != snap.revision
            or plan.created != snap.now
            or self.previous[0] != origin
            or plan.valid_until <= snap.now
            or not isfinite(snap.indoor)
        ):
            return
        path = []
        end = origin
        available = {}
        for step in plan.steps:
            if step.start.timestamp() != end or step.end <= step.start:
                break
            end = step.end.timestamp()
            path.extend(segments(step))
            minutes = (end - origin) / 60
            if step.temperature is not None and isfinite(step.temperature):
                for horizon in HORIZONS:
                    delta = abs(minutes - horizon)
                    if delta <= 2.5 and (
                        horizon not in available or delta < available[horizon][0]
                    ):
                        available[horizon] = (
                            delta,
                            Window(
                                self.day,
                                horizon,
                                snap.indoor,
                                step.temperature,
                                end,
                                deque(path),
                            ),
                        )
            if minutes >= HORIZONS[-1] + 2.5:
                break
        if not available:
            return
        origins = self.history["score_origins"][self.day]
        origins[str(slot)] = snap.model_version
        self.last_slot = self.history["score_slot"] = slot
        for _, window in available.values():
            row = self.bucket(window)
            if model is not None:
                from .adaptive import profile

                monitor = self.history.get("adaptation", {})
                response = profile(monitor, origin)
                window.trial = Trial.freeze(snap, model, slow, self.settings)
                window.trial.seed(snap, response, monitor.get("boundary"))
                for track in TRACKS:
                    add(row, track + "_pending")
            row["pending"] = row.get("pending", 0) + 1
            self.pending.append(window)

    def issue_recovery(self, snap, steps):
        """Keep only the first accepted path for the current occurrence."""
        if (
            not steps
            or not self.previous
            or not snap.ready
            or snap.indoor is None
            or self.previous[0] != snap.now.timestamp()
        ):
            return
        due = snap.ready.time.timestamp()
        if due <= self.previous[0] or self.recovery.get("due") == due:
            return
        pending = []
        path = []
        end = snap.now.timestamp()
        for step in steps:
            if step.start.timestamp() != end or step.end.timestamp() <= end:
                return
            end = step.end.timestamp()
            path.extend(segments(step))
            if end in (due, due + 900):
                if step.temperature is None or not isfinite(step.temperature):
                    return
                pending.append(
                    Window(
                        self.day,
                        int((end - due) / 60),
                        snap.indoor,
                        step.temperature,
                        end,
                        deque(path),
                    )
                )
        if len(pending) == 2:
            self.recovery_pending = pending
            self.recovery = {
                "due": due,
                "0": {"status": "pending"},
                "15": {"status": "pending"},
            }

    def check_deadline(self, now, deadline):
        if (
            self.recovery_pending
            and now.timestamp() < self.recovery["due"]
            and (not deadline or deadline.time.timestamp() != self.recovery["due"])
        ):
            self.recovery_pending.clear()
            self.recovery.clear()

    def diagnostics(self):
        reports = {track: [] for track in TRACKS}
        for horizon in HORIZONS:
            totals = Counter()
            for rows in self.history.get("score_days", {}).values():
                totals.update(rows.get(str(horizon), {}))
            for track in TRACKS:
                reports[track].append(report(totals, track, horizon))
        reports["doors"] = {
            **self.history.get("door_days", {}).get(self.day, {}),
            "width": self.settings.get("door_width", 12),
            "height": self.settings.get("door_height", 80),
            "efficiency": self.settings.get("door_efficiency", 95),
        }
        reports["adaptation"] = self.history.get("adaptation", {}).get("fit", {})
        return reports

    def account_doors(self, start, now):
        # One ledger across overlapping windows. Split on Chicago midnight.
        s = self.sample
        count = sum(x is True for x in s.doors)
        while start < now:
            local = datetime.fromtimestamp(start, CHICAGO)
            stop = min(
                now,
                (
                    local.replace(hour=0, minute=0, second=0, microsecond=0)
                    + timedelta(days=1)
                ).timestamp(),
            )
            row = self.history.setdefault("door_days", {}).setdefault(
                local.date().isoformat(), {}
            )
            if any(x is None for x in s.doors):
                add(row, "unknown", stop - start)
            elif count:
                seconds = (stop - start) * count
                add(row, "seconds", seconds)
                if (
                    self.fresh
                    and valid(s.indoor, 35, 125)
                    and valid(s.outdoor, -120, 160)
                ):
                    sensible, latent = exchange(
                        s.indoor,
                        s.outdoor,
                        s.humidity,
                        s.outdoor_rh,
                        seconds,
                        self.settings.get("door_width", 12),
                        self.settings.get("door_height", 80),
                    )
                    add(row, "loss" if sensible < 0 else "gain", abs(sensible))
                    if latent is not None:
                        add(row, "latent", latent)
                    else:
                        add(row, "missing_rh", seconds)
                else:
                    add(row, "unpriced", seconds)
            start = stop

    def observe(self, snap, shadow, outdoor_fresh=True):
        now = snap.now.timestamp()
        if self.previous and now < self.previous[0]:
            return
        day = snap.now.astimezone(CHICAGO).date()
        if self.day != day.isoformat():
            self.day = day.isoformat()
            oldest = (day - timedelta(days=KEEP_DAYS - 1)).isoformat()
            archive = self.history.get("score_cohorts", {})
            for cohort in (self.history, *archive.values()):
                for section in SCORE_KEYS:
                    days = cohort.get(section, {})
                    for key in list(days):
                        if key < oldest:
                            del days[key]
            for name, cohort in list(archive.items()):
                if not any(cohort.get(k) for k in SCORE_KEYS):
                    del archive[name]
        slot = int(now // QUARTER)
        if (
            shadow
            and slot > self.last_slot
            and snap.indoor is not None
            and isfinite(snap.indoor)
        ):
            self.history.setdefault("score_origins", {}).setdefault(
                self.day, {}
            ).setdefault(str(slot), None)
        current = reading(snap)
        if self.previous:
            start, action, invalid = self.previous
            # Provisional until a same-call, timely Stage 1 confirmation. Never
            # infer a late transition, a Stage 2 startup or a missing provider.
            pending = (
                current == "unverified"
                and snap.quality.get("Heating stage") == ECOBEE_STAGE_MISMATCH
            )
            startup = self.startup if shadow and now - start <= MAX_GAP else None
            confirmed = (
                startup is not None and now - startup <= 300 and current == "heat1"
            )
            if not pending or startup is None or now - startup > 300:
                self.startup = None
            if (
                shadow
                and self.settings.get("stage_source")
                and now - start <= MAX_GAP
                and pending
                and action in ("idle", "off", "fan")
                and self.sample.quality.get("Heating stage") == ECOBEE_REPORTING
            ):
                self.startup = now
            if shadow and now - start <= MAX_GAP:
                self.account_doors(start, now)
            remaining = []
            recovering = []
            for window in self.pending + self.recovery_pending:
                is_recovery = window.horizon in (0, 15)
                if not is_recovery and window.day not in self.history.get(
                    "score_days", {}
                ):
                    continue
                window.gap |= (
                    invalid
                    or now - start > MAX_GAP
                    or not shadow
                    or any(door is not False for door in snap.doors)
                )
                if trial := window.trial:
                    if now - start > MAX_GAP:
                        trial.reason = "sampling"
                    elif any(x is None for x in snap.doors):
                        trial.reason = "contact"
                    else:
                        trial.estimated = (
                            action == "unverified"
                            and startup is not None
                            and (
                                confirmed
                                or self.startup is not None
                                and now < window.due
                            )
                        )
                        if trial.estimated and now > start:
                            trial.inferred = True
                        trial.step(
                            self.sample,
                            "heat1" if trial.estimated else action,
                            min(now, window.due) - start,
                            self.fresh,
                        )
                window.advance(start, now, action)
                if shadow and now < window.due:
                    (recovering if is_recovery else remaining).append(window)
                    continue
                outcome = window.outcome(now, snap.indoor)
                if is_recovery:
                    result = {"status": outcome}
                    if outcome == "matched":
                        result.update(predicted=window.predicted, actual=snap.indoor)
                    self.recovery[str(window.horizon)] = result
                    continue
                row = self.bucket(window)
                if window.trial:
                    window.trial.finish(row, window, now, snap.indoor, shadow)
                row["pending"] -= 1
                row[outcome] = row.get(outcome, 0) + 1
                if outcome == "matched":
                    kind = "active" if window.active else "passive"
                    row[kind] = row.get(kind, 0) + 1
                    error = window.predicted - snap.indoor
                    for metric, value in (
                        ("absolute", abs(error)),
                        ("signed", error),
                        ("persistence", abs(window.initial - snap.indoor)),
                    ):
                        row[metric] = row.get(metric, 0) + value
            self.pending = remaining
            self.recovery_pending = recovering
        if not shadow or now - self.recovery.get("due", now) > 86400:
            self.recovery.clear()
            self.recovery_pending.clear()
        if not shadow:
            self.startup = None
        self.sample = snap
        self.fresh = outdoor_fresh
        self.previous = (
            (now, reading(snap), any(d is not False for d in snap.doors))
            if shadow
            else None
        )

    def summary(self, season=None):
        def period(day):
            return ("winter", "spring", "summer", "fall")[int(day[5:7]) % 12 // 3]

        origins = self.history.get("score_origins", {})
        dates = [day for day in origins if not season or period(day) == season]
        eligible = sum(len(origins[d]) for d in dates)
        results = []
        for minutes in HORIZONS:
            totals = Counter()
            for day, rows in self.history.get("score_days", {}).items():
                if not season or period(day) == season:
                    totals.update(rows.get(str(minutes), {}))
            count = totals["matched"]
            results.append(
                {
                    "minutes": minutes,
                    "eligible": eligible,
                    "unissued": eligible
                    - sum(
                        totals[k]
                        for k in (
                            "matched",
                            "different",
                            "unverified",
                            "gap",
                            "pending",
                        )
                    ),
                    **{
                        key: totals[key]
                        for key in (
                            "matched",
                            "active",
                            "passive",
                            "different",
                            "unverified",
                            "gap",
                            "pending",
                        )
                    },
                    **{
                        key: round(totals[key] / count, 3) if count else None
                        for key in ("absolute", "signed", "persistence")
                    },
                }
            )
        return results
