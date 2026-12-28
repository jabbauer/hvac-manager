"""Normalize selected Home Assistant observations and provider timestamps."""

import math
from datetime import UTC, datetime, timedelta

from .types import ForecastSlot, Snapshot, Thermostat

HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
UNAVAILABLE = {"unknown", "unavailable", None}
PEAK_SUCCESS = ("last_success", "last_successful_update", "last_fetch_success")
PEAK_HEARTBEAT = "fresh HA report · upstream timestamp unavailable"
WEATHER_RETRIEVAL_LIMIT = HOUR
HUMIDITY_REPORT_LIMIT_MINUTES = 90
ECOBEE_REPORTING = "Ecobee reporting"
ECOBEE_STAGE_MISMATCH = "ecobee and thermostat reports disagree"


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) and not isinstance(value, bool) else None
    except (ValueError, TypeError, OverflowError):
        return None


def timestamp(value):
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        return result.astimezone(UTC) if result.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def hour(value):
    return value.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def fahrenheit(value, unit):
    value = number(value)
    if value is None:
        return None
    if unit in ("°C", "C"):
        return number(value * 1.8 + 32)
    return value if unit in ("°F", "F") else None


def boolean(value):
    if value is True or str(value).lower() in ("true", "on", "1"):
        return True
    if value is False or str(value).lower() in ("false", "off", "0"):
        return False
    return None


def attrs(state):
    return state.attributes if state and state.state not in UNAVAILABLE else {}


def reported(state, keys=(), *, heartbeat=True):
    for key in keys:
        if value := timestamp(attrs(state).get(key)):
            return value
    return getattr(state, "last_reported", None) if heartbeat else None


def freshness(now, state, minutes, keys=(), *, heartbeat=True):
    if state is None or state.state in UNAVAILABLE:
        return "missing"
    stamp = reported(state, keys, heartbeat=heartbeat)
    if stamp is None:
        return "freshness uncertain"
    return "fresh" if -MINUTE <= now - stamp <= minutes * MINUTE else "stale"


def ecobee_stage(now, state, heating):
    quality = freshness(now, state, 10)
    if quality != "fresh":
        return None, quality
    equipment = attrs(state).get("equipment_running")
    if not isinstance(equipment, str):
        return None, "equipment_running unavailable"
    tokens = {token.strip().lower() for token in equipment.split(",")}
    stage = 2 if "auxheat2" in tokens else 1 if "auxheat1" in tokens else None
    if heating != (stage is not None):
        return None, ECOBEE_STAGE_MISMATCH
    return stage, f"Ecobee stage {stage}" if stage else ECOBEE_REPORTING


PJM_STABLE_24 = ("2.4.0", "2.4.1")
PJM_BUDGET_VERSIONS = ("2.3.1", "2.4.0b1", *PJM_STABLE_24)


def is_pjm_v231(data):
    if data.get("integration_version") in PJM_STABLE_24:
        # Stable 2.4 publishes typed flags, a daily budget and aware local times.
        if any(
            type(data.get(k)) is not bool for k in ("peak_hour_active", "high_risk_day")
        ):
            return False
        for field in ("curtailment_minutes_used", "max_daily_curtailment_minutes"):
            if type(data.get(field)) not in (float, int) or number(data[field]) is None:
                return False
        for key in (
            "actual_activation_time",
            "predicted_peak_time",
            "locked_peak_time",
            "active_interval_start",
        ):
            if data.get(key) is not None and timestamp(data[key]) is None:
                return False
    return data.get("integration_version") in PJM_BUDGET_VERSIONS and all(
        key in data
        for key in ("peak_hour_active", "high_risk_day", "actual_activation_time")
    )


def pjm_activation_budget(data, now):
    """Return the cap in minutes and any reason that bars a new declaration."""
    cap = number(data.get("max_daily_curtailment_minutes"))
    used = number(data.get("curtailment_minutes_used", 0))
    if cap is None or not 0 < cap <= 24 * 60 or used is None or used < 0:
        return None, "malformed PJM Sensor activation budget"
    if used >= cap:
        return cap, "PJM Sensor daily activation budget exhausted"
    if boolean(data.get("peak_hour_active")):
        activation = timestamp(data.get("actual_activation_time"))
        if activation is None or activation > now:
            return cap, "invalid PJM Sensor activation timestamp"
        if now - activation >= cap * MINUTE:
            return cap, "PJM Sensor continuous activation budget exhausted"
    return cap, None


def peak_report(now, state):
    """Use an HA report only for the inspected PJM Sensor provider contract."""
    data = attrs(state)
    if (
        "integration_version" in data
        and data["integration_version"] not in PJM_BUDGET_VERSIONS
    ):
        return "unsupported PJM Sensor version"
    if data.get("integration_version") in PJM_BUDGET_VERSIONS and not is_pjm_v231(data):
        return "invalid or malformed PJM Sensor report"
    heartbeat = is_pjm_v231(data) and not any(key in data for key in PEAK_SUCCESS)
    quality = freshness(now, state, 30, PEAK_SUCCESS, heartbeat=heartbeat)
    if heartbeat and quality == "fresh":
        quality = PEAK_HEARTBEAT
    if any(key in data for key in PEAK_SUCCESS) and not any(
        timestamp(data.get(key)) for key in PEAK_SUCCESS
    ):
        return "invalid upstream success timestamp"
    if quality in ("fresh", PEAK_HEARTBEAT) and is_pjm_v231(data):
        _, issue = pjm_activation_budget(data, now)
        if issue:
            return issue
    return quality


def weather_slot_usable(slot, now):
    if slot is None or slot.temperature is None:
        return False
    if slot.weather_observed is not None:
        return timedelta() <= now - slot.weather_observed <= 30 * MINUTE
    if slot.weather_issue is not None:
        return timedelta() <= now - slot.weather_issue <= 6 * HOUR
    return slot.weather_retrieved is not None and (
        timedelta() <= now - slot.weather_retrieved <= WEATHER_RETRIEVAL_LIMIT
    )


def weather_slots(rows, units, issue, *, retrieved=None):
    result = []
    for row in rows:
        start = timestamp(row.get("datetime"))
        if start is None:
            continue
        result.append(
            ForecastSlot(
                start,
                start + HOUR,
                fahrenheit(row.get("temperature"), units.get("temperature_unit")),
                number(row.get("humidity")),
                fahrenheit(row.get("dew_point"), units.get("temperature_unit")),
                row.get("condition"),
                number(row.get("precipitation_probability")),
                number(row.get("wind_speed")),
                weather_issue=issue,
                weather_retrieved=retrieved,
            )
        )
    return tuple(sorted(result, key=lambda slot: slot.start))


def selected_weather_slots(response, entity, state, now):
    payload = response.get(entity) if isinstance(response, dict) else None
    rows = payload.get("forecast") if isinstance(payload, dict) else None
    if (
        not isinstance(rows, (tuple, list))
        or not rows
        or not all(isinstance(row, dict) for row in rows)
    ):
        raise ValueError("invalid hourly action response")
    data = attrs(state)
    raw_issue = payload.get("issued_at")
    if raw_issue is None:
        raw_issue = data.get("forecast_issued_at")
    issue = timestamp(raw_issue)
    if raw_issue is not None and issue is None:
        raise ValueError("invalid forecast issue timestamp")
    indexed = {}
    for row in rows:
        parsed = weather_slots((row,), data, issue, retrieved=now)
        if (
            not parsed
            or parsed[0].start != hour(parsed[0].start)
            or parsed[0].temperature is None
        ):
            raise ValueError("invalid hourly timestamp or temperature")
        slot = parsed[0]
        if indexed.setdefault(slot.start, slot) != slot:
            raise ValueError("conflicting hourly forecasts")
    slots = tuple(indexed[stamp] for stamp in sorted(indexed) if stamp + HOUR > now)
    if any(second.start != first.end for first, second in zip(slots, slots[1:])):
        raise ValueError("gap in selected hourly forecast")
    if not slots or slots[0].start > hour(now) + HOUR:
        raise ValueError("missing current or next hourly forecast")
    return slots


def current_weather_slot(now, state, forecasts):
    """Bridge the remainder of this hour when HA's hourly curve starts next hour."""
    start = hour(now)
    if (
        not forecasts
        or forecasts[0].start != start + HOUR
        or not weather_slot_usable(forecasts[0], now)
        or freshness(now, state, 30) != "fresh"
    ):
        return forecasts
    data = attrs(state)
    slot = ForecastSlot(
        start,
        start + HOUR,
        fahrenheit(data.get("temperature"), data.get("temperature_unit")),
        number(data.get("humidity")),
        fahrenheit(data.get("dew_point"), data.get("temperature_unit")),
        state.state,
        wind=number(data.get("wind_speed")),
        weather_observed=reported(state),
    )
    return (slot, *forecasts) if slot.temperature is not None else forecasts


def weather_quality(now, state, forecasts, failed):
    if not attrs(state):
        return "missing"
    if failed:
        return failed if isinstance(failed, str) else "refresh failed"
    if not forecasts:
        return "missing"
    current = next((slot for slot in forecasts if slot.start <= now < slot.end), None)
    if not weather_slot_usable(current, now):
        return "stale or current hour unavailable"
    upcoming = next(
        (slot for slot in forecasts if slot.start == hour(now) + HOUR), None
    )
    if weather_slot_usable(upcoming, now) and upcoming.weather_issue is not None:
        return "available · provider issue time"
    # HA may return a cached curve. Its current-state heartbeat is independent
    # evidence that the weather entity is still reporting.
    if freshness(now, state, 30) != "fresh":
        return "stale weather entity report"
    if not weather_slot_usable(upcoming, now):
        return "stale or missing hourly forecast"
    return "available · recently retrieved from HA; upstream issue time unknown"


def read_snapshot(hass, settings, now, revision, forecasts=(), *, weather_failed=False):
    def state(key):
        return hass.states.get(settings.get(key, ""))

    climate = state("thermostat")
    ca = attrs(climate)
    unit = hass.config.units.temperature_unit
    ctx = climate.context if climate else None
    heating_stage, stage_quality = (
        ecobee_stage(now, state("stage_source"), ca.get("hvac_action") == "heating")
        if settings.get("stage_source") and not settings.get("_stage_unpaired")
        else (None, "selected ecobee identity unavailable or mismatched")
        if settings.get("stage_source")
        else (None, "No stage source selected · using staging rules when configured")
    )
    thermostat = Thermostat(
        climate.state if ca else "unavailable",
        ca.get("hvac_action"),
        fahrenheit(ca.get("temperature"), unit),
        fahrenheit(ca.get("target_temp_low"), unit),
        fahrenheit(ca.get("target_temp_high"), unit),
        ca.get("fan_mode"),
        (number(ca.get("target_temp_step")) or (0.5 if unit == "°C" else 1.0))
        * (1.8 if unit == "°C" else 1.0),
        fahrenheit(ca.get("min_temp"), unit) or 45.0,
        fahrenheit(ca.get("max_temp"), unit) or 95.0,
        tuple(ca.get("hvac_modes", ())),
        tuple(ca.get("fan_modes", ())),
        ctx.id if ctx else None,
        ctx.parent_id if ctx else None,
        ctx.user_id if ctx else None,
        heating_stage,
    )
    weather_state = None if settings.get("_weather_unavailable") else state("weather")
    forecasts = current_weather_slot(now, weather_state, forecasts)
    weather_status = weather_quality(now, weather_state, forecasts, weather_failed)
    if not weather_status.startswith("available"):
        forecasts = ()
    quality = {
        "thermostat": "available" if ca else "missing",
        "Heating stage": stage_quality,
        "indoor": freshness(now, state("indoor"), 15),
        "humidity": freshness(now, state("humidity"), HUMIDITY_REPORT_LIMIT_MINUTES),
        "running": freshness(
            now, state("running"), 15, ("interval_updated_at", "last_success")
        ),
        "day_ahead": "available" if attrs(state("day_ahead")) else "missing",
        "weather": weather_status,
    }
    for key in ("pjm", "comed"):
        quality[key] = peak_report(now, state(key))
    indoor = state("indoor")
    humidity = state("humidity")
    weather = attrs(weather_state)
    rh_unit = attrs(humidity).get("unit_of_measurement")
    rh = number(humidity.state) if humidity and quality["humidity"] == "fresh" else None
    measured = (
        fahrenheit(indoor.state, attrs(indoor).get("unit_of_measurement"))
        if (indoor and quality["indoor"] == "fresh")
        else None
    )
    if quality["indoor"] == "fresh" and (measured is None or not 35 <= measured <= 125):
        quality["indoor"] = "invalid temperature or unit"
    for index, key in enumerate(("door_1", "door_2"), 1):
        contact = state(key)
        quality[f"door_{index}"] = (
            "available" if contact and boolean(contact.state) is not None else "missing"
        )
    return Snapshot(
        now,
        revision,
        thermostat,
        measured if measured is not None and 35 <= measured <= 125 else None,
        rh if rh is not None and 0 <= rh <= 100 and rh_unit in ("%", None) else None,
        fahrenheit(weather.get("temperature"), weather.get("temperature_unit")),
        number(weather.get("humidity")),
        tuple(
            boolean(contact.state) if (contact := state(key)) else None
            for key in ("door_1", "door_2")
        ),
        forecasts,
        quality=quality,
    )
