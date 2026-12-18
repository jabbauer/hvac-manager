"""Consume already-combined prices. Raw supply identifies coverage only."""

from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from statistics import median

from .const import CHICAGO
from .inputs import HOUR, MINUTE, hour, number, timestamp
from .types import ForecastSlot


def dollars(cents):
    value = number(cents)
    return value / 100 if value is not None else None


def electricity_cost(kwh, price):
    return 0.0 if kwh == 0 else kwh * price if None not in (kwh, price) else None


def corrected_combined(configured_combined, matching_supply, final_supply):
    return configured_combined - matching_supply + final_supply


SUPPLY_FIELDS = ("configured_combined", "matching_supply", "final_supply")
FINALIZED_SUPPLY = "finalized supply · configured combined rate"
CONFLICTING_SUPPLY = "conflicting finalized supply revisions"


def aligned_supply_values(start, values, component_hours):
    values = tuple(number(value) for value in values)
    if None in values or any(
        stamp is not None and timestamp(stamp) != start for stamp in component_hours
    ):
        return None
    return values


def valid_correction(row):
    return isinstance(row, dict) and all(
        number(row.get(key)) is not None for key in SUPPLY_FIELDS
    )


def correction_order(row):
    published = timestamp(row.get("published_at"))
    revision = row.get("revision", 0)
    return (
        (1, published.timestamp())
        if published is not None
        else (0, revision if type(revision) is int and revision >= 0 else 0)
    )


def correction_price(row):
    if row.get("conflict"):
        return None, CONFLICTING_SUPPLY
    return corrected_combined(
        *(number(row[key]) for key in SUPPLY_FIELDS)
    ), FINALIZED_SUPPLY


def select_correction(first, second):
    """Resolve persisted replicas by provenance, never by Store load order."""
    if not valid_correction(first):
        return second if valid_correction(second) else None
    if not valid_correction(second) or first == second:
        return first
    a, b = correction_order(first), correction_order(second)
    originals_match = all(first[key] == second[key] for key in SUPPLY_FIELDS[:2])
    conflict = not originals_match or (
        a == b
        and (
            first["final_supply"] != second["final_supply"]
            or first.get("conflict")
            or second.get("conflict")
        )
    )
    if a == b:
        # Keep the same representative regardless of which Store was loaded first.
        winner = min(
            (first, second),
            key=lambda row: tuple(number(row[key]) for key in SUPPLY_FIELDS),
        )
    else:
        winner = first if a > b else second
    seen = set(first.get("seen", ())) | set(second.get("seen", ()))
    seen.update((first["final_supply"], second["final_supply"]))
    return {
        **winner,
        "seen": sorted(seen),
        "conflict": bool(conflict or winner.get("conflict")),
    }


def day_ahead(now, combined, raw, combined_report=None, raw_report=None):
    """Decode an explicitly dated curve, or an hN curve with dated provenance."""
    local_day = now.astimezone(CHICAGO).date()

    def dated_rows(data):
        for key in ("forecast", "prices", "data", "hourly_prices"):
            if isinstance(data.get(key), (list, tuple)):
                return {
                    hour(start): number(
                        row.get("price", row.get("lmp", row.get("value")))
                    )
                    for row in data[key]
                    if isinstance(row, dict)
                    and (
                        start := timestamp(
                            row.get("start_utc")
                            or row.get("start")
                            or row.get("datetime")
                            or row.get("interval_start")
                        )
                    )
                    is not None
                }
        return {}

    def curve_day(data, report):
        for key in ("date", "delivery_date", "forecast_date"):
            if key in data:
                try:
                    return date.fromisoformat(data[key])
                except (TypeError, ValueError):
                    return None
        return report.astimezone(CHICAGO).date() if report else None

    combined_dated, raw_dated = dated_rows(combined), dated_rows(raw)
    combined_day, raw_day = (
        curve_day(combined, combined_report),
        curve_day(raw, raw_report),
    )
    result, masked = {}, False
    for index in range(-hour(now).astimezone(CHICAGO).hour - 2, 37):
        start = hour(now) + index * HOUR
        local = start.astimezone(CHICAGO)
        h = local.hour
        ambiguous = (
            local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset()
        )
        price = combined_dated.get(start)
        if (
            not ambiguous
            and start not in combined_dated
            and local.date() == combined_day == local_day
        ):
            price = number(combined.get(f"h{h}"))
        if price is None:
            continue
        if raw_dated or (raw and raw_day == local.date()):
            supply = (
                raw_dated.get(start)
                if raw_dated
                else number(raw.get(str(h), raw.get(f"h{h}")))
            )
            if supply is None:
                masked = True
                continue
        result[start] = dollars(price)
    return result, masked


@dataclass
class Prices:
    publication: object = None
    residual: float | None = None
    realtime: float | None = None
    expected: float | None = None
    final_hour: object = None
    final_value: float | None = None
    final_count: int = 0
    final_publication: object = None
    count: int | None = None
    running_hour: object = None
    error: float | None = None
    history: dict = field(default_factory=dict)
    supply_components: dict = field(default_factory=dict)
    first_expectation: float | None = None

    def finalize_supply(
        self,
        start,
        configured_combined,
        matching_supply,
        corrected_supply,
        *,
        combined_hour=None,
        supply_hour=None,
        final_hour=None,
        published_at=None,
    ):
        """Apply a finalized supply correction only to a known aligned combined hour."""
        start = timestamp(start)
        published = timestamp(published_at)
        values = aligned_supply_values(
            start,
            (configured_combined, matching_supply, corrected_supply),
            (combined_hour, supply_hour, final_hour),
        )
        if (
            start is None
            or start != hour(start)
            or values is None
            or published_at is not None
            and published is None
        ):
            return False
        return self._accept_supply(start, published, {values})

    def _accept_supply(self, start, published, candidates):
        # Candidates in one publication group are peers. A cached copy of one
        # candidate cannot give the other candidates a newer publication.
        conflict = len(candidates) > 1
        original = self.supply_components.get(start)
        original = original if valid_correction(original) else {}
        current = timestamp(original.get("published_at"))
        if current is not None and (published is None or published < current):
            return False
        if original:
            basis = tuple(original[key] for key in SUPPLY_FIELDS[:2])
            candidates = {
                candidate for candidate in candidates if candidate[:2] == basis
            }
            if not candidates:
                return False
        combined, matching, final = min(candidates)
        finals = {candidate[2] for candidate in candidates}
        seen = set(original.get("seen", ()))
        if original and current == published:
            if not conflict and original["final_supply"] == final:
                return True
            if conflict and original.get("conflict") and finals <= seen:
                return True
        if (
            published is None
            and original
            and not conflict
            and (original.get("conflict") or final in seen)
        ):
            return False
        if original:
            seen.add(original["final_supply"])
        row = {
            "configured_combined": combined,
            "matching_supply": matching,
            "final_supply": final,
            "revision": original.get("revision", 0) + 1,
            "published_at": published.isoformat() if published is not None else None,
            "seen": sorted(seen | finals),
            "conflict": conflict,
        }
        if current is not None and published == current:
            row = select_correction(original, row)
        self.set_correction(start, row)
        return True

    def set_correction(self, start, row):
        self.supply_components[start] = row
        value, provenance = correction_price(row)
        if value is None:
            self.history.pop(start, None)
        else:
            self.history[start] = value, provenance

    def ingest_supply_corrections(self, now, reports):
        """Apply one provider snapshot without letting array order settle conflicts."""
        batches = {}
        for report in reports if isinstance(reports, (list, tuple)) else ():
            if not isinstance(report, dict):
                continue
            start = timestamp(report.get("interval_start"))
            if (
                start is None
                or start != hour(start)
                or not HOUR <= now - start <= timedelta(days=30)
            ):
                continue
            raw_publication = report.get("published_at")
            published = timestamp(raw_publication)
            if raw_publication is not None and (
                published is None or not start + HOUR <= published <= now
            ):
                continue
            values = aligned_supply_values(
                start,
                (
                    dollars(report.get("configured_combined_cents")),
                    dollars(report.get("matching_supply_cents")),
                    dollars(report.get("final_supply_cents")),
                ),
                (
                    report.get("combined_interval_start"),
                    report.get("matching_supply_interval_start"),
                    report.get("final_supply_interval_start"),
                ),
            )
            if values is not None:
                batches.setdefault(start, {}).setdefault(published, set()).add(values)

        updated = []
        for start, versions in batches.items():
            for published in sorted(
                versions, key=lambda value: (value is not None, value)
            ):
                self._accept_supply(start, published, versions[published])
            if self.supply_components.get(start) is not None:
                updated.append(start)
        return updated

    def update(self, now, da, running, publication, count, weather):
        this_hour = hour(now)
        if self.running_hour != this_hour:
            if self.running_hour and self.realtime is not None:
                saved = (
                    self.realtime,
                    "observed 12 slots · provisional combined"
                    if self.count == 12
                    else "partial · provisional combined",
                )
                if not self.history.get(self.running_hour, ("", ""))[1].startswith(
                    "finalized supply"
                ):
                    self.history[self.running_hour] = saved
                if self.count == 12:
                    self.final_hour, self.final_value = self.running_hour, self.realtime
                    self.final_publication = self.publication
                    self.final_count = 12
                    if self.first_expectation is not None:
                        absolute = abs(self.realtime - self.first_expectation)
                        self.error = (
                            absolute
                            if self.error is None
                            else (self.error + absolute) / 2
                        )
            self.running_hour = this_hour
            self.realtime = self.expected = self.first_expectation = None
            self.count = None
        self.history = {
            t: value
            for t, value in self.history.items()
            if t >= this_hour - timedelta(days=30)
        }
        self.supply_components = {
            t: value
            for t, value in self.supply_components.items()
            if t >= this_hour - timedelta(days=30)
        }
        for start, value in da.items():
            if start < this_hour:
                self.history.setdefault(start, (value, "day-ahead historical"))
        day = da.get(this_hour)
        live = running is not None
        if live:
            if publication is not None and publication != self.publication:
                self.publication = publication
                if day is not None and count is not None:
                    difference = running - day
                    self.residual = (
                        difference
                        if self.residual is None
                        else (difference + self.residual) / 2
                    )
            self.realtime, self.count = running, count
        else:
            self.residual = None

        revised = (
            live and day is not None and self.residual is not None and count is not None
        )
        current = (
            (count * running + (12 - count) * (day + self.residual)) / 12
            if revised
            else (running if live else day)
        )
        self.expected = current
        if live and self.first_expectation is None:
            self.first_expectation = current

        by_time = {slot.start: slot for slot in weather}
        same_class = {}
        for t, (value, _) in self.history.items():
            local = t.astimezone(CHICAGO)
            same_class.setdefault((local.hour, local.weekday() >= 5), []).append(value)
        slots = []
        for index in range(37):
            start = this_hour + index * HOUR
            base = by_time.get(start, ForecastSlot(start, start + HOUR))
            day = da.get(start)
            if index == 0 and current is not None:
                price = current
                quality = (
                    "reconciled provisional"
                    if revised
                    else ("running provisional" if live else "day-ahead only")
                )
            elif day is not None:
                correct = self.residual is not None and index <= 4
                price = day + self.residual * 2**-index if correct else day
                quality = "revised day-ahead" if correct else "day-ahead"
            elif index == 0:
                price, quality = None, "missing"
            else:
                local = start.astimezone(CHICAGO)
                history = same_class.get((local.hour, local.weekday() >= 5))
                price = median(history) if history else None
                quality = "historical estimate" if history else "missing"
            slots.append(replace(base, price=price, da=day, price_quality=quality))
        return tuple(slots)


def publication_slots(now, records):
    """Read distinct interval keys. ComEd millis denotes interval end."""
    found = set()
    for row in records:
        if not isinstance(row, dict):
            continue
        stamp = timestamp(row.get("interval_start"))
        if stamp is None and (millis := number(row.get("millisUTC"))) is not None:
            from datetime import UTC, datetime

            try:
                stamp = datetime.fromtimestamp(millis / 1000, UTC) - 5 * MINUTE
            except (ValueError, OverflowError, OSError):
                continue
        if (
            stamp is not None
            and hour(stamp) == hour(now)
            and stamp <= now
            and stamp.minute % 5 == 0
            and stamp.second == 0
            and stamp.microsecond == 0
        ):
            found.add(stamp)
    return len(found) or None, max(found, default=None)


@dataclass
class PriceTier:
    name: str = "normal"
    publication: object = None
    highs: int = 0
    exit_since: object = None

    def update(self, now, expectation, valid_live, pub, settings):
        if not valid_live or expectation is None:
            self.name, self.highs, self.exit_since = "normal", 0, None
            return self.name
        cents = expectation * 100
        if pub is not None and pub != self.publication:
            self.publication = pub
            self.highs = self.highs + 1 if cents >= settings["high_enter"] else 0
        if cents >= settings["extreme_enter"]:
            self.name, self.exit_since = "extreme", None
        elif self.name == "normal" and self.highs >= 2:
            self.name = "high"
        if self.name != "normal" and cents < settings[f"{self.name}_exit"]:
            self.exit_since = self.exit_since or now
            if now - self.exit_since >= 15 * MINUTE:
                self.name = (
                    "high"
                    if self.name == "extreme"
                    and (self.highs >= 2 or cents >= settings["high_exit"])
                    else "normal"
                )
                self.exit_since = None
        else:
            self.exit_since = None
        return self.name
