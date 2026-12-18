"""Read-only display data. Nothing here is an input to training or control."""

import logging
from datetime import timedelta

from homeassistant.helpers import entity_registry as er

from .inputs import attrs, fahrenheit, number, reported
from .model import linear, thermal_features

_LOGGER = logging.getLogger(__name__)


def rain_source(hass, weather):
    """Only accept the rolling hour sensor paired with this WeatherFlow device."""
    registry = er.async_get(hass)
    station = registry.async_get(weather) if weather else None
    if not station or station.platform != "weatherflow_cloud" or not station.device_id:
        return None
    matches = [
        e.entity_id
        for e in er.async_entries_for_device(registry, station.device_id)
        if e.platform == station.platform
        and e.config_entry_id == station.config_entry_id
        and e.translation_key == "precip_accum_last_1hr"
        and e.domain == "sensor"
    ]
    return matches[0] if len(matches) == 1 else None


def speed(value, unit):
    factor = {
        "mph": 1,
        "mi/h": 1,
        "km/h": 1 / 1.609344,
        "m/s": 2.23693629,
        "kn": 1.15077945,
        "kt": 1.15077945,
    }.get(unit)
    v = number(value)
    return round(v * factor, 3) if factor and v is not None and v >= 0 else None


def reading(key, state):
    a = attrs(state)
    if not a and key != "rh":
        return None
    if key == "action":
        value = a.get("hvac_action")
        return (
            value
            if value
            in ("heating", "cooling", "idle", "off", "fan", "drying", "defrosting")
            else None
        )
    if key == "wind":
        return speed(a.get("wind_speed"), a.get("wind_speed_unit"))
    unit = a.get("unit_of_measurement")
    if key == "air":
        v = fahrenheit(state.state, unit)
        return v if v is not None and 35 <= v <= 125 else None
    v = number(getattr(state, "state", None))
    if key == "rh":
        return v if unit in ("%", None) and v is not None and 0 <= v <= 100 else None
    factor = {"mm": 1, "in": 25.4}.get(unit)
    return round(v * factor, 3) if factor and v is not None and v >= 0 else None


def loss_points(history, now):
    """One point per continuous idle period, excluding the first five minutes."""
    rows = history.get("observations", ())
    cutoff = now - 30 * 86400
    span = []
    dots = []

    def end():
        if len(span) < 4:
            return
        last = span[-1]
        first = next(r for r in span[1:] if last["time"] - r["time"] <= 3600)
        seconds = last["time"] - first["time"]
        if seconds >= 600:
            dots.append(
                [
                    round(first["outdoor"], 2),
                    round((first["air"] - last["air"]) * 3600 / seconds, 3),
                    round(first["air"], 2),
                ]
            )

    for r in rows:
        if r["time"] < cutoff:
            continue
        if span and (
            not 240 <= r["time"] - span[-1]["time"] <= 360
            or r.get("source") != span[-1].get("source")
        ):
            end()
            span = []
        if (
            r.get("valid")
            and r.get("action") == "idle"
            and all(r.get(k) == 0 for k in ("small", "large", "cool"))
            and r.get("outdoor") is not None
            and r.get("air") is not None
        ):
            span.append(r)
        else:
            end()
            span = []
    end()
    return dots[-400:]


def history_samples(hass, sources, now):
    from homeassistant.components.recorder.history import get_significant_states

    rows = get_significant_states(
        hass,
        now - timedelta(hours=26),
        now,
        list(sources.values()),
        significant_changes_only=False,
    )
    data = {}
    for key, entity in sources.items():
        series = []
        for state in rows.get(entity, ()):
            v = reading(key, state)
            if not series or v != series[-1][1]:
                series.append([state.last_updated.timestamp(), v])
        data[key] = series[-1800:]
    return data


class Dashboard:
    def __init__(self, hass, settings):
        self.hass = hass
        self.sources = {
            key: settings[role]
            for key, role in (
                ("action", "thermostat"),
                ("air", "indoor"),
                ("rh", "humidity"),
                ("wind", "weather"),
            )
            if settings.get(role)
        }
        if rain := rain_source(hass, settings.get("weather")):
            self.sources["rain"] = rain
        self.series = {k: [] for k in self.sources}
        self.last = {}
        self.cache = None
        self.points = []
        self.quotes = {}
        self.last_update = None

    async def load(self, now):
        """One bounded Recorder read, independent of the supervisor."""
        if "recorder" not in self.hass.config.components or not self.sources:
            return
        try:
            from homeassistant.components.recorder import get_instance

            data = await get_instance(self.hass).async_add_executor_job(
                history_samples, self.hass, self.sources, now
            )
            for key, old in data.items():
                live = self.series[key]
                if live:
                    old = [row for row in old if row[0] < live[0][0]]
                self.series[key] = (old + live)[-1800:]
        except Exception:
            _LOGGER.warning(
                "Dashboard history unavailable, collecting from current readings",
                exc_info=True,
            )

    def observe(self, snap, day_ahead):
        now = snap.now.timestamp()
        cutoff = now - 26 * 3600
        for key, entity in self.sources.items():
            state = self.hass.states.get(entity)
            value = reading(key, state)
            stamp = reported(state) or getattr(state, "last_updated", None)
            series = self.series[key]
            if value is not None and stamp:
                self.last[key] = [stamp.timestamp(), value]
            if not series or value != series[-1][1]:
                series.append([now, value])
            while len(series) > 1 and (series[1][0] < cutoff or len(series) > 1800):
                series.pop(0)
        if self.last_update is not None and now - self.last_update > 120:
            series = self.series.get("action", [])
            if series:
                series[:] = [r for r in series if r[0] < now] + [
                    [self.last_update, None],
                    [now, series[-1][1]],
                ]
        self.last_update = now
        # Retain previously observed delivery hours, never an invalidated future quote.
        self.quotes = {t: v for t, v in self.quotes.items() if cutoff <= t < now - 3600}
        self.quotes.update(
            {
                t.timestamp(): value
                for t, value in day_ahead.items()
                if value is not None and t.timestamp() >= cutoff
            }
        )

    def view(self, manager):
        now = manager.snapshot.now.timestamp()
        records = manager.records.history
        rows = records.get("observations", ())
        revision = rows[-1]["time"] if rows else None
        if self.cache != revision:
            self.points = loss_points(records, now)
            self.cache = revision
        model = manager.model
        curves = {}
        if self.points and model.supports("heat"):
            low = min(r[0] for r in self.points)
            high = max(r[0] for r in self.points)
            for air in (67, 69, 71):
                curves[str(air)] = [
                    [
                        out,
                        round(
                            -linear(
                                model.thermal, thermal_features(air, air, out, 0, 0, 0)
                            ),
                            3,
                        ),
                    ]
                    for out in (low, high)
                ]
        last = dict(self.last)
        for k, series in self.series.items():
            if k not in last:
                last[k] = next((v for v in reversed(series) if v[1] is not None), None)
        station = self.hass.states.get(self.sources.get("wind", ""))
        return {
            "series": self.series,
            "last": last,
            "loss": self.points,
            "curves": curves,
            "quotes": list(self.quotes.items()),
            "wind_unit": attrs(station).get("wind_speed_unit"),
        }
