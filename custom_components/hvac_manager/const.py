"""HVAC Manager input selections and defaults."""

from zoneinfo import ZoneInfo

DOMAIN = "hvac_manager"
CHICAGO = ZoneInfo("America/Chicago")
MODES = ("disabled", "shadow", "automatic")
PROVIDER_PLATFORMS = {
    "thermostat": frozenset({"homekit_controller"}),
    "stage_source": frozenset({"ecobee"}),
    "weather": frozenset({"weatherflow", "weatherflow_cloud"}),
    "pjm": frozenset({"pjm"}),
    "comed": frozenset({"pjm"}),
}
DEFAULTS = {
    "thermostat": "climate.thermostat",
    "indoor": "sensor.thermostat_current_temperature",
    "humidity": "sensor.thermostat_current_humidity",
    "weather": "",
    "nws": "",
    "day_ahead": "sensor.ac_da_all_in_today",
    "running": "sensor.net_hourly_average",
    "door_1": "",
    "door_2": "",
    "pjm": "sensor.coincident_peak_prediction_pjm_rto",
    "comed": "sensor.coincident_peak_prediction_comed",
    "raw_rt": "sensor.comed_five_minute_price",
    "raw_da": "sensor.comed_day_ahead_hourly_lmp",
    "stage_source": "",
}
ENTITY_DOMAINS = dict(
    zip(
        DEFAULTS,
        (
            "climate",
            "sensor",
            "sensor",
            "weather",
            "weather",
            "sensor",
            "sensor",
            "binary_sensor",
            "binary_sensor",
            "sensor",
            "sensor",
            "sensor",
            "sensor",
            "climate",
        ),
        strict=True,
    )
)
POLICY = {
    "door_width": 12.0,
    "door_height": 80.0,
    "door_efficiency": 95.0,
    "normal_low": 67.0,
    "normal_high": 84.0,
    "extreme_low": 65.0,
    "extreme_high": 86.0,
    "high_enter": 25.0,
    "high_exit": 22.0,
    "extreme_enter": 50.0,
    "extreme_exit": 45.0,
    "hold_hours": 2.0,
    "separation": 5.0,
    "pjm_hour_ending": True,
    "comed_hour_ending": False,
}
EQUIPMENT_RATINGS = (
    "ac_kw",
    "heat1_kw",
    "heat2_kw",
    "heat1_btuh",
    "heat2_btuh",
)
EQUIPMENT = (
    *EQUIPMENT_RATINGS,
    "stage_delta",
    "stage_minutes",
    "run_on_minutes",
    "cycle_minutes",
    "off_minutes",
    "deadband",
)
ASSET = "/hvac_manager_assets/hvac-manager.js"
ASSET_MODULE = f"{ASSET}?v=0.5.0b7"
SIGNAL_SNAPSHOT = f"{DOMAIN}_snapshot"
