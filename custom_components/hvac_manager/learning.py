"""Bounded preference episodes and local ready-by evidence."""

from datetime import datetime, timedelta
from statistics import median
from uuid import uuid4

from .const import CHICAGO
from .inputs import HOUR, timestamp
from .types import Ready


def context(snap, occupancy="unknown"):
    local = snap.now.astimezone(CHICAGO)
    return f"{snap.intended_mode}/{int(local.weekday() >= 5)}/{local.hour // 2}/{occupancy}/{snap.tier}"


class Learning:
    def __init__(self, data=None):
        data = data or {}
        self.episodes = data.get("episodes", [])
        self.preferences = data.get("preferences", {})
        self.changes = data.get("changes", [])[-100:]
        self.pending = data.get("pending")
        self.version = data.get("version", 0)
        self.updated = data.get("updated", {})

    def view(self):
        return dict(
            episodes=self.episodes,
            preferences=self.preferences,
            changes=self.changes,
            pending=self.pending,
            version=self.version,
            updated=self.updated,
        )

    def observe(self, snap, hold, *, excluded, added_cost=None):
        if excluded or hold.tag != "learn" or hold.mode not in ("heat", "cool"):
            self.pending = None
            return
        local = (hold.started or snap.now).astimezone(CHICAGO)
        if (
            self.pending
            and self.pending["time"] == local.isoformat()
            and added_cost is None
        ):
            added_cost = self.pending.get("added_cost")
        self.pending = {
            "time": local.isoformat(),
            "end": hold.end.isoformat(),
            "target": hold.target,
            "key": self.pending["key"]
            if self.pending and self.pending["time"] == local.isoformat()
            else context(snap),
            "minutes": local.hour * 60 + local.minute,
            "day": local.date().isoformat(),
            "added_cost": added_cost,
        }

    def finish(self, now, settings):
        if not self.pending:
            return
        episode = self.pending
        self.pending = None
        cutoff = now - 14 * 24 * HOUR
        self.episodes = [e for e in self.episodes if timestamp(e["time"]) >= cutoff]
        self.episodes.append(episode)
        self.episodes = self.episodes[-300:]
        key = episode["key"]
        matches = {
            e["day"]: e
            for e in self.episodes
            if e["key"] == key and abs(e["target"] - episode["target"]) <= 1
        }
        evidence = list(matches.values())
        if len(evidence) < 3:
            return
        targets = [e["target"] for e in evidence]
        midpoint = median(targets)
        evidence = [e for e in evidence if abs(e["target"] - midpoint) <= 1]
        if len(evidence) < 3:
            return
        old = self.preferences.get(key)
        last = timestamp(self.updated.get(key))
        if last and now - last < 24 * HOUR:
            return
        mode, _, _, _, tier = key.split("/")
        band = "extreme" if tier == "extreme" else "normal"
        low, high = settings[f"{band}_low"], settings[f"{band}_high"]
        if mode == "heat":
            prior = old["boundary"] if old else low
            boundary = min(
                prior + 1, max(prior, midpoint - 1), high - settings["separation"] - 2
            )
        else:
            prior = old["boundary"] if old else high
            boundary = max(
                prior - 1, min(prior, midpoint + 1), low + settings["separation"] + 2
            )
        timed = []
        for start in sorted(e["minutes"] for e in evidence):
            in_span = [
                e["minutes"] for e in evidence if start <= e["minutes"] <= start + 30
            ]
            if len(in_span) > len(timed):
                timed = in_span
        ready = (
            int(median(timed))
            if len(timed) >= 3
            else old.get("ready_minute")
            if old
            else None
        )
        new = {
            "boundary": boundary,
            "target": min(high, max(low, midpoint)),
            "ready_minute": ready,
            "at": now.isoformat(),
            "evidence": evidence,
            "added_cost": episode["added_cost"],
        }
        if old and (boundary, new["target"], ready) == (
            old["boundary"],
            old["target"],
            old.get("ready_minute"),
        ):
            return
        self.version += 1
        self.updated[key] = now.isoformat()
        self.preferences[key] = new
        self.changes = (
            self.changes
            + [
                {"id": uuid4().hex, "key": key, "prior": old, "at": now.isoformat()},
            ]
        )[-100:]

    def undo(self, change_id):
        if change_id == "reset":
            self.preferences.clear()
            self.changes.clear()
            self.episodes.clear()
            self.pending = None
            self.version += 1
            return True
        for change in reversed(self.changes):
            if change["id"] != change_id:
                continue
            key = change["key"]
            if self.preferences.get(key, {}).get("at") != change["at"]:
                return False
            if change["prior"] is None:
                self.preferences.pop(key)
            else:
                self.preferences[key] = change["prior"]
            self.changes.remove(change)
            self.version += 1
            return True
        return False

    def boundary(self, snap):
        item = self.preferences.get(context(snap))
        return item["boundary"] if item else None

    def ready(self, snap):
        """Return the existing learned preference without changing explicit deadlines."""
        now = snap.now.astimezone(CHICAGO)
        mode, _, _, occupancy, tier = context(snap).split("/")
        matches = []
        for key, pref in self.preferences.items():
            learned_mode, weekend, _, learned_occupancy, learned_tier = key.split("/")
            minute = pref["ready_minute"]
            if (learned_mode, learned_occupancy, learned_tier) != (
                mode,
                occupancy,
                tier,
            ) or minute is None:
                continue
            for days in (0, 1):
                day = now.date() + timedelta(days=days)
                if int(day.weekday() >= 5) == int(weekend):
                    due = datetime(
                        day.year,
                        day.month,
                        day.day,
                        minute // 60,
                        minute % 60,
                        tzinfo=CHICAGO,
                    )
                    if due > now:
                        matches.append(Ready(pref["target"], timestamp(due), mode))
        return min(matches, key=lambda item: item.time, default=None)
