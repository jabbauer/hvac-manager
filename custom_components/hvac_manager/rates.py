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
    first_expectation: float | None = None

    def finalize_supply(
        self, start, configured_combined, matching_supply, corrected_supply
    ):
        """Apply a finalized supply correction only to a known aligned combined hour."""
        if None in (configured_combined, matching_supply, corrected_supply):
            return False
        self.history[start] = (
            configured_combined - matching_supply + corrected_supply,
            "finalized supply · configured combined rate",
        )
        return True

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
