"""Validate the deployment's explicitly selected Home Assistant entities."""

from homeassistant.helpers import device_registry, entity_registry

from .const import ENTITY_DOMAINS, PROVIDER_PLATFORMS
from .inputs import PEAK_SUCCESS, attrs, is_pjm_v231, number, reported

HOURLY_WEATHER = 2  # Home Assistant WeatherEntityFeature.FORECAST_HOURLY


def supports(role, entry, state):
    if (
        entry is None
        or entry.platform not in PROVIDER_PLATFORMS[role]
        or entry.domain != ENTITY_DOMAINS[role]
    ):
        return False
    if getattr(entry, "disabled_by", None) is not None:
        return False
    data = attrs(state)
    if role == "weather":
        return bool(int(number(data.get("supported_features")) or 0) & HOURLY_WEATHER)
    if role in ("pjm", "comed"):
        # Target distinct entities that represent the two PJM Sensor regions.
        label = str(
            data.get("region") or f"{entry.entity_id} {getattr(entry, 'unique_id', '')}"
        ).casefold()
        return (role == "comed") == ("comed" in label) and (
            is_pjm_v231(data)
            or ("peak_hour_active" in data and "high_risk_day" in data)
        )
    return True


def provider_candidates(hass, thermostat):
    registry = entity_registry.async_get(hass)
    entries = getattr(registry, "entities", {})
    suggestions = {role: [] for role in PROVIDER_PLATFORMS}
    for entry in entries.values():
        roles = [
            role
            for role, platforms in PROVIDER_PLATFORMS.items()
            if entry.platform in platforms and entry.domain == ENTITY_DOMAINS[role]
        ]
        if not roles:
            continue
        state = hass.states.get(entry.entity_id)
        for role in roles:
            if not supports(role, entry, state):
                continue
            if role == "stage_source" and not paired(
                hass, registry.async_get(thermostat), entry
            ):
                continue
            suggestions[role].append(entry.entity_id)
    return {key: tuple(sorted(values)) for key, values in suggestions.items()}


def paired(hass, control, stage):
    if control is None or stage is None:
        return False
    if control.entity_id == stage.entity_id:
        return True
    control_id, stage_id = (
        getattr(control, "device_id", None),
        getattr(stage, "device_id", None),
    )
    if control_id is not None and control_id == stage_id:
        return True
    if not control_id:
        return False
    devices = device_registry.async_get(hass)
    local = devices.async_get(control_id)
    cloud = devices.async_get(stage_id) if stage_id else None
    serial = getattr(local, "serial_number", None)
    cloud_serial = getattr(cloud, "serial_number", None) or stage.unique_id
    return bool(
        serial
        and cloud_serial
        and serial.strip().casefold() == cloud_serial.strip().casefold()
    )


def provider_status(hass, settings, now, quality):
    registry = entity_registry.async_get(hass)
    suggestions = provider_candidates(hass, settings.get("thermostat") or "")
    rows = {}
    for role, candidates in suggestions.items():
        selected = settings.get(role)
        state = hass.states.get(selected) if selected else None
        entry = registry.async_get(selected) if selected else None
        if not selected:
            status = (
                "disabled"
                if role in settings.get("_disabled_roles", ())
                else "detected"
                if candidates
                else "absent"
            )
        else:
            healthy = supports(role, entry, state)
            if role == "stage_source":
                healthy &= paired(
                    hass, registry.async_get(settings.get("thermostat") or ""), entry
                )
            status = "selected" if healthy else "degraded"
        reason = quality.get("Heating stage" if role == "stage_source" else role)
        if (
            status == "selected"
            and reason
            and not reason.startswith(("available", "fresh", "Ecobee"))
        ):
            status = "degraded"
        stamp = reported(state)
        rows[role] = {
            "state": status,
            "reason": reason
            or ("multiple candidates" if len(candidates) > 1 else None),
            "candidate_count": len(candidates),
            "age_seconds": (now - stamp).total_seconds() if stamp else None,
            "provenance": entry.platform if entry else None,
        }
        if role in ("pjm", "comed"):
            upstream = reported(state, PEAK_SUCCESS, heartbeat=False)
            if upstream is not None:
                rows[role]["upstream_age_seconds"] = (now - upstream).total_seconds()
    return rows
