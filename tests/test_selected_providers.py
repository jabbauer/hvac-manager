from dataclasses import asdict
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.hvac_manager import coordinator, providers
from custom_components.hvac_manager.config_flow import suggested_inputs
from custom_components.hvac_manager.coordinator import Manager
from custom_components.hvac_manager.ecobee import ecobee_entity
from custom_components.hvac_manager.inputs import (
    HOUR,
    MINUTE,
    PEAK_HEARTBEAT,
    current_weather_slot,
    peak_report,
    selected_weather_slots,
    weather_quality,
)
from custom_components.hvac_manager.rates import Prices
from custom_components.hvac_manager.storage import control_from
from custom_components.hvac_manager.supervisor import (
    peak_declarations,
    refresh_peaks,
    usable_peaks,
)
from custom_components.hvac_manager.types import ControlState

NOW = datetime(2032, 7, 1, 20, 15, tzinfo=UTC)
START = NOW.replace(minute=0)
WEATHER = "weather.selected"


def weather(last_reported=NOW):
    return SimpleNamespace(
        state="sunny",
        last_reported=last_reported,
        attributes={
            "supported_features": 2,
            "temperature": 24,
            "temperature_unit": "°C",
        },
    )


def response(*hours, issue=None):
    payload = {
        "forecast": [
            {"datetime": (START + i * HOUR).isoformat(), "temperature": 24 + i}
            for i in hours
        ]
    }
    if issue is not None:
        payload["issued_at"] = issue.isoformat()
    return {WEATHER: payload}


def test_forecast_validates_shape_conflicting_rows_utc_and_contiguity():
    good = response(0, 1, 1, 2, issue=NOW)
    slots = selected_weather_slots(good, WEATHER, weather(), NOW)
    assert len(slots) == 3 and slots[0].temperature == pytest.approx(75.2)
    bad = response(0, 1, 1)
    bad[WEATHER]["forecast"][-1]["temperature"] = 0
    for payload in (
        None,
        {WEATHER: []},
        {WEATHER: {"forecast": [1]}},
        bad,
        response(0, 2),
        {
            WEATHER: {
                "forecast": [{"datetime": "2032-07-01T20:00:00", "temperature": 24}]
            }
        },
        {
            WEATHER: {
                "forecast": [{"datetime": START.isoformat(), "temperature": "NaN"}]
            }
        },
    ):
        with pytest.raises(ValueError):
            selected_weather_slots(payload, WEATHER, weather(), NOW)


@pytest.mark.parametrize("offset,valid", [(6 * HOUR, True), (6 * HOUR + MINUTE, False)])
def test_explicit_issue_age_boundary(offset, valid):
    feed = selected_weather_slots(
        response(0, 1, issue=NOW - offset), WEATHER, weather(), NOW
    )
    assert (
        weather_quality(NOW, weather(NOW - HOUR), feed, False).startswith("available")
        == valid
    )


def test_receipt_and_heartbeat_expire_independently_and_next_hour_is_required():
    received = NOW - HOUR
    feed = selected_weather_slots(response(-1, 0, 1, 2), WEATHER, weather(), received)
    state = weather(NOW - 30 * MINUTE)
    assert weather_quality(NOW, state, feed, False).startswith("available")
    assert not weather_quality(
        NOW + MINUTE, weather(NOW + MINUTE), feed, False
    ).startswith("available")
    assert not weather_quality(NOW, weather(NOW - 31 * MINUTE), feed, False).startswith(
        "available"
    )
    next_only = selected_weather_slots(response(1), WEATHER, weather(), NOW)
    bridged = current_weather_slot(NOW, state, next_only)
    assert bridged[0].weather_observed == state.last_reported
    assert weather_quality(NOW, state, bridged, False).startswith("available")
    assert not weather_quality(NOW, state, bridged[:1], False).startswith("available")


@pytest.mark.asyncio
async def test_weather_failure_retries_only_selected_source_and_nws_is_metadata_only(
    monkeypatch,
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return NOW

    entries = {
        WEATHER: SimpleNamespace(platform="weatherflow_cloud", domain="weather"),
        "weather.metadata": SimpleNamespace(platform="nws", domain="weather"),
    }
    monkeypatch.setattr(coordinator, "datetime", Clock)
    monkeypatch.setattr(
        coordinator.entity_registry,
        "async_get",
        lambda _: SimpleNamespace(async_get=entries.get),
    )
    good = response(0, 1)
    calls = AsyncMock(
        side_effect=[
            response(0, 2),
            good,
            {
                "weather.metadata": {
                    "forecast": [
                        {
                            "datetime": START.isoformat(),
                            "temperature": -40,
                            "condition": "rainy",
                        },
                        {
                            "datetime": (START + 2 * HOUR).isoformat(),
                            "temperature": -40,
                        },
                    ]
                }
            },
        ]
    )
    manager = SimpleNamespace(
        hass=SimpleNamespace(
            states=SimpleNamespace(get=lambda _: weather()),
            services=SimpleNamespace(async_call=calls),
        ),
        settings={"weather": WEATHER, "nws": "weather.metadata"},
        refresh=Mock(),
    )
    await Manager.fetch_weather(manager, WEATHER)
    assert manager.weather_failed and manager.forecast == () and calls.await_count == 1
    await Manager.fetch_weather(manager, WEATHER)
    assert not manager.weather_failed
    assert [call.args[2]["entity_id"] for call in calls.await_args_list] == [
        WEATHER,
        WEATHER,
        "weather.metadata",
    ]
    assert manager.forecast[0].temperature == pytest.approx(75.2)
    assert manager.forecast[0].condition == "rainy" and len(manager.forecast) == 2


def test_registry_suggestions_keep_saved_value_and_validate_ecobee_identity(
    monkeypatch,
):
    entries = {}
    states = {WEATHER: weather()}
    devices = {"control": SimpleNamespace(serial_number="PAIR")}

    def add(key, platform, device_id):
        entries[key] = SimpleNamespace(
            entity_id=key,
            platform=platform,
            domain=key.split(".")[0],
            unique_id=device_id,
            device_id=device_id,
        )

    monkeypatch.setattr(
        providers.entity_registry,
        "async_get",
        lambda _: SimpleNamespace(
            entities=entries,
            async_get=entries.get,
        ),
    )
    monkeypatch.setattr(
        providers.device_registry,
        "async_get",
        lambda _: SimpleNamespace(async_get=devices.get),
    )
    hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
    settings = {"thermostat": "climate.control", "stage_source": "climate.stage"}
    assert ecobee_entity(hass, settings) is None
    add("climate.control", "homekit_controller", "control")
    add("climate.stage", "ecobee", "PAIR")
    add("climate.wrong", "ecobee", "wrong")
    add(WEATHER, "weatherflow_cloud", "weather")
    assert ecobee_entity(hass, settings).entity_id == "climate.stage"
    assert ecobee_entity(hass, {**settings, "stage_source": "climate.wrong"}) is None
    assert suggested_inputs(hass, {})["stage_source"] == "climate.stage"
    assert suggested_inputs(hass, {"weather": ""})["weather"] == ""
    add("climate.other_control", "homekit_controller", "other")
    assert suggested_inputs(hass, {})["thermostat"] == ""
    assert suggested_inputs(hass, settings)["thermostat"] == "climate.control"
    health = providers.provider_status(
        hass,
        {**settings, "weather": WEATHER, "_disabled_roles": ("pjm",)},
        NOW,
        {"weather": "available"},
    )
    assert health["weather"]["provenance"] == "weatherflow_cloud"
    assert health["weather"]["state"] == health["stage_source"]["state"] == "selected"
    assert health["pjm"]["state"] == "disabled" and health["comed"]["state"] == "absent"
    add("sensor.peak_pjm", "pjm", "pjm")
    add("sensor.peak_comed", "pjm", "comed")
    add("sensor.nonpeak_pjm", "pjm", "other")
    for name in ("sensor.peak_pjm", "sensor.peak_comed"):
        states[name] = SimpleNamespace(
            state="ok", attributes=peak_payload(), last_reported=NOW
        )
    found = suggested_inputs(hass, settings)
    assert (found["pjm"], found["comed"]) == ("sensor.peak_pjm", "sensor.peak_comed")
    assert not providers.supports(
        "pjm", entries[found["comed"]], states[found["comed"]]
    )


def peak_payload():
    return {
        "integration_version": "2.3.1",
        "peak_hour_active": True,
        "high_risk_day": False,
        "actual_activation_time": NOW.isoformat(),
        "max_daily_curtailment_minutes": 120,
        "forecast_window": {
            "start": START.isoformat(),
            "end": (START + 2 * HOUR).isoformat(),
        },
    }


@pytest.mark.parametrize(
    "budget",
    [
        {"max_daily_curtailment_minutes": -1},
        {"curtailment_minutes_used": "oops"},
        {"curtailment_minutes_used": 120},
    ],
)
@pytest.mark.parametrize("locked", [False, True])
def test_invalid_or_exhausted_pjm_budget_cannot_authorize_predictions(budget, locked):
    peak_time = (NOW + 5 * MINUTE).isoformat()
    report = {
        **peak_payload(),
        **budget,
        "high_risk_day": True,
        "predicted_peak_time": peak_time,
        "prediction_time_locked": locked,
        "locked_peak_time": peak_time if locked else None,
    }
    assert not peak_declarations(
        NOW, [("pjm", report, True)], 10 * MINUTE, report_times={"pjm": NOW}
    )
    state = SimpleNamespace(state="ok", attributes=report, last_reported=NOW)
    issue = peak_report(NOW, state)
    assert (
        "exhausted" if budget.get("curtailment_minutes_used") == 120 else "malformed"
    ) in issue


@pytest.mark.parametrize("locked", [False, True])
def test_pre_activation_pjm_prediction_remains_valid_until_budget_is_exhausted(locked):
    when = START + HOUR
    payload = {
        **peak_payload(),
        "high_risk_day": True,
        "peak_hour_active": False,
        "actual_activation_time": None,
        "predicted_peak_time": when.isoformat(),
        "prediction_time_locked": locked,
        "locked_peak_time": when.isoformat() if locked else None,
        "curtailment_minutes_used": 0,
    }
    proposed = peak_declarations(
        NOW, [("pjm", payload, True)], MINUTE, report_times={"pjm": NOW}
    )
    assert len(proposed) == 1 and proposed[0].start == when
    assert proposed[0].sources == ("pjm: locked" if locked else "pjm: predicted",)
    latched = control_from(asdict(ControlState(peaks=proposed)))
    exhausted = {**payload, "curtailment_minutes_used": 120}
    assert not peak_declarations(
        NOW, [("pjm", exhausted, True)], MINUTE, report_times={"pjm": NOW}
    )
    assert refresh_peaks(when, latched.peaks, (), set()) == proposed
    assert not refresh_peaks(when + HOUR, latched.peaks, (), set())


def test_active_flag_past_its_activation_window_cannot_authorize_a_new_prediction():
    later = NOW + 2 * HOUR
    report = {
        **peak_payload(),
        "high_risk_day": True,
        "predicted_peak_time": (later + 5 * MINUTE).isoformat(),
    }
    state = SimpleNamespace(state="ok", attributes=report, last_reported=later)
    assert not peak_declarations(
        later, [("pjm", report, True)], 10 * MINUTE, report_times={"pjm": later}
    )
    assert "exhausted" in peak_report(later, state)


def test_retail_prices_remain_independent_when_weather_and_pjm_are_unavailable():
    prices = Prices()
    slots = prices.update(NOW, {START: 0.12}, -0.03, NOW, 3, ())
    assert slots[0].temperature is None and slots[0].price is not None
    assert prices.realtime == -0.03
    assert peak_report(NOW, None) == "missing"


def test_pjm_heartbeat_cannot_extend_cached_commitment_but_new_attributed_hour_can():
    payload = peak_payload()
    state = SimpleNamespace(state="ok", attributes=payload, last_reported=NOW)
    assert peak_report(NOW, state) == PEAK_HEARTBEAT
    assert peak_report(NOW + 31 * MINUTE, state) == "stale"
    initial = peak_declarations(
        NOW, [("pjm", payload, True)], 10 * MINUTE, report_times={"pjm": NOW}
    )
    assert len(initial) == 1
    loaded = control_from(asdict(ControlState(peaks=initial)))
    assert refresh_peaks(NOW + MINUTE, loaded.peaks, (), set()) == initial
    later = START + HOUR + MINUTE
    assert not peak_declarations(
        later, [("pjm", payload, True)], 10 * MINUTE, report_times={"pjm": later}
    )
    real = {**payload, "active_interval_start": (START + HOUR).isoformat()}
    extra = peak_declarations(
        later, [("comed", real, True)], 10 * MINUTE, report_times={"comed": later}
    )
    assert len(extra) == 1 and extra[0].start == START + HOUR
    loaded.peaks += extra
    assert len(usable_peaks(loaded, NOW)) == 1
    assert refresh_peaks(later, loaded.peaks, (), set()) == extra
    for malformed in (
        {"forecast_window": [0]},
        {"max_daily_curtailment_minutes": -1},
        {"actual_activation_time": "invalid"},
    ):
        assert not peak_declarations(
            NOW,
            [("pjm", {**payload, **malformed}, True)],
            10 * MINUTE,
            report_times={"pjm": NOW},
        )
