"""Equipment thresholds from the Home Assistant ecobee cache and manual overrides."""

from collections.abc import Mapping
from math import isfinite

from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry

from .providers import paired

THRESHOLDS = (
    "heat_stage_2_temp_delta",
    "heat_stage_1_max_runtime",
    "heat_differential",
    "cool_differential",
    "heat_min_on_time",
    "compressor_min_on_time",
    "compressor_min_cycle_off_time",
    "heat_dissipation_time",
    "cool_dissipation_time",
    "heat_cool_min_delta",
)

STAGING_FIELDS = {
    "temperature": "heat_stage_2_temp_delta",
    "runtime": "heat_stage_1_max_runtime",
}

# Ecobee temperatures are tenths of a degree Fahrenheit; timers here are seconds.
# The stage differential API fields do not reliably match the thermostat screen.
IMPORTED_THRESHOLDS = {
    "compressor_min_cycle_off_time": ("compressorProtectionMinTime", 1, 900),
    "heat_dissipation_time": ("stage1HeatingDissipationTime", 1, 900),
    "cool_dissipation_time": ("stage1CoolingDissipationTime", 1, 900),
    "heat_cool_min_delta": ("heatCoolMinDelta", 10, 10),
}

GENERIC_FALLBACKS = {
    "heat_differential": "deadband",
    "cool_differential": "deadband",
    "heat_min_on_time": "cycle_minutes",
    "compressor_min_on_time": "cycle_minutes",
    "compressor_min_cycle_off_time": "off_minutes",
    "heat_dissipation_time": "run_on_minutes",
    "heat_cool_min_delta": "separation",
}


def ecobee_entity(hass, settings):
    registry = entity_registry.async_get(hass)
    control = registry.async_get(settings.get("thermostat") or "")
    source = registry.async_get(settings.get("stage_source") or "")
    if source is None or source.platform != "ecobee" or source.domain != "climate":
        return None
    if getattr(source, "disabled_by", None) is not None:
        return None
    return source if paired(hass, control, source) else None


def imported_thresholds(hass, entity):
    """Read only supported fields for the selected thermostat, without cloud calls."""
    entry = (
        hass.config_entries.async_get_entry(entity.config_entry_id)
        if entity and entity.config_entry_id
        else None
    )
    if (
        entry is None
        or entry.domain != "ecobee"
        or entry.state != ConfigEntryState.LOADED
    ):
        return {}
    client = getattr(getattr(entry, "runtime_data", None), "ecobee", None)
    thermostats = getattr(client, "thermostats", None)
    if not isinstance(thermostats, (list, tuple)):
        return {}
    for thermostat in thermostats:
        if (
            not isinstance(thermostat, Mapping)
            or thermostat.get("identifier") != entity.unique_id
        ):
            continue
        raw = thermostat.get("settings")
        if not isinstance(raw, Mapping):
            return {}
        return {
            name: value / divisor
            for name, (key, divisor, maximum) in IMPORTED_THRESHOLDS.items()
            if type(value := raw.get(key)) in (int, float)
            and 0 <= value <= maximum * divisor
        }
    return {}


def manual_thresholds(settings, entity):
    if entity and settings.get("ecobee_threshold_source") == entity.entity_id:
        return settings.get("ecobee_thresholds", {})
    return {}


def equipment_settings(configured, entity, automatic):
    """Combine integration data with optional settings for this thermostat."""
    settings = dict(configured)
    settings.pop("ecobee_thresholds", None)
    if entity is not None and not configured.get("stage_source"):
        # Direct consumers may supply a previously verified entity. Runtime
        # discovery never passes an entity without an explicit selection.
        settings["stage_source"] = entity.entity_id
    native, provenance = {}, {}
    for field in (*THRESHOLDS, "staging_rule", "reverse_staging"):
        fallback = GENERIC_FALLBACKS.get(field)
        provenance[field] = (
            "generic"
            if fallback and configured.get(fallback) is not None
            else "default"
            if field
            in (
                "heat_differential",
                "cool_differential",
                "heat_min_on_time",
                "compressor_min_on_time",
                "compressor_min_cycle_off_time",
            )
            else "unknown"
        )
    manual = manual_thresholds(configured, entity)
    for source, values in (
        ("imported", automatic if entity else {}),
        ("manual", manual),
    ):
        for field, value in values.items():
            if (
                field in THRESHOLDS
                and type(value) in (int, float)
                and isfinite(value)
                and value >= 0
                or source == "manual"
                and (
                    field == "staging_rule"
                    and value in (*STAGING_FIELDS, "unverified")
                    or field == "reverse_staging"
                    and value in ("on", "off", "unverified")
                )
            ):
                native[field], provenance[field] = value, source
    settings["equipment_provenance"] = provenance
    if native:
        settings["ecobee_thresholds"] = native
    if "heat_min_on_time" in native or "compressor_min_on_time" in native:
        minimums = minimum_on_times(settings)
        settings["cycle_minutes"] = max(minimums.values())
        settings["minimum_on_times"] = minimums
    if "heat_cool_min_delta" in native:
        separation = max(settings["separation"], native["heat_cool_min_delta"])
        if separation < settings["normal_high"] - settings["normal_low"] - 2:
            settings["separation"] = separation
    return settings


def heat_run_on(settings):
    native = settings.get("ecobee_thresholds") or {}
    if "heat_dissipation_time" in native:
        return native["heat_dissipation_time"] / 60
    return settings.get("run_on_minutes") or 0


def minimum_on_times(settings):
    if "minimum_on_times" in settings:
        return settings["minimum_on_times"]
    generic = settings.get("cycle_minutes") or 0
    native = settings.get("ecobee_thresholds") or {}
    return {
        "heating": native.get("heat_min_on_time", generic),
        "cooling": native.get("compressor_min_on_time", generic),
    }


def peak_run_on(settings, fallback):
    """A dissipation setting can extend, but cannot verify, a maximum."""
    native = settings.get("ecobee_thresholds") or {}
    verified = settings.get("run_on_minutes")
    return max(
        fallback if verified is None else verified,
        native.get("heat_dissipation_time", 0) / 60,
        native.get("cool_dissipation_time", 0) / 60,
    )
