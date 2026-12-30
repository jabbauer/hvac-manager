"""Use Home Assistant's standard custom-integration fixture."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

from homeassistant import loader
from homeassistant.components.websocket_api.messages import message_to_json_bytes
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.helpers import frame
from homeassistant.setup import async_setup_component
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
    async_test_home_assistant,
)

from custom_components.hvac_manager import coordinator
from custom_components.hvac_manager.api import subscribe, view
from custom_components.hvac_manager.const import CHICAGO, DEFAULTS, DOMAIN
from custom_components.hvac_manager.coordinator import Manager
from custom_components.hvac_manager.model import Model
from custom_components.hvac_manager.types import Demand, Plan, PlanStep


async def test_t13_entry_load_unload(hass, enable_custom_integrations, monkeypatch):
    monkeypatch.setattr(Manager, "refresh_weather", AsyncMock())
    monkeypatch.setattr(Manager, "schedule_gas", Mock())
    monkeypatch.setattr(Manager, "schedule_realtime", Mock())
    hass.config.units = US_CUSTOMARY_SYSTEM
    hass.states.async_set("climate.thermostat", "heat", {"hvac_modes": ["heat", "off"]})
    hass.states.async_set(DEFAULTS["indoor"], 70, {"unit_of_measurement": "°F"})
    entry = MockConfigEntry(domain=DOMAIN, data=DEFAULTS)
    entry.add_to_hass(hass)
    with patch(
        "homeassistant.components.http.HomeAssistantHTTP.start", new_callable=AsyncMock
    ):
        assert await async_setup_component(hass, DOMAIN, {})
    if entry.state != ConfigEntryState.LOADED:
        assert await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state == ConfigEntryState.LOADED
    manager = entry.runtime_data
    assert manager.snapshot.indoor == 70
    assert manager.control.mode == "shadow"
    await hass.async_block_till_done()
    payload = json.loads(message_to_json_bytes(view(manager)))
    assert payload["performance"][0]["eligible"] == 1
    assert len(payload["performance_seasons"]) == 1
    # Seasonal summary generation must not replace the Conditions time series.
    stamp = manager.snapshot.now.timestamp()
    sample = {"time": stamp, "outdoor": 41.0, "outdoor_rh": 75.0, "target": 67.0}
    with patch.dict(manager.records.history, {"observations": [sample]}):
        chart = json.loads(message_to_json_bytes(view(manager)))
        assert chart["performance_seasons"] == payload["performance_seasons"]
        assert len(chart["history"]) == 1
        assert sample.items() <= chart["history"][0].items()
    assert manager.plan is not None

    def frozen_plan(snap, *_args):
        return Plan(
            snap.revision,
            snap.now,
            snap.now + timedelta(minutes=5),
            (
                PlanStep(
                    snap.now,
                    snap.now + timedelta(minutes=30),
                    Demand("heat"),
                    69,
                    40,
                    action="idle",
                ),
            ),
        )

    with patch.object(coordinator, "build_plan", frozen_plan):
        manager.request_plan()
        await manager.worker
        manager.request_plan()
        await manager.worker
    payload = json.loads(message_to_json_bytes(view(manager)))
    assert payload["performance"][0]["pending"] == 1
    for track in ("replay", "practical"):
        assert payload["shadow_accuracy"][track][0]["pending"] == 1
    assert payload["performance"][1]["unissued"] == 1
    assert len(manager.performance.pending) == 1
    calls = async_mock_service(hass, "climate", "set_temperature")
    await hass.services.async_call(DOMAIN, "set_hold", {"target": 72}, blocking=True)
    assert view(manager)["actual"]["hold"]["target"] == 72
    assert calls == []
    client = Mock()
    client.subscriptions = {}
    client.user.permissions.check_entity.return_value = True
    msg = {"id": 1, "type": "hvac_manager/subscribe", "entry_id": entry.entry_id}
    subscribe(hass, client, msg)
    assert client.send_event.call_args.args[1]["actual"]["indoor"] == 70
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert manager.closed
    assert client.send_event.call_args.args[1]["unavailable"]
    assert not manager.listeners
    hass.states.async_set(DEFAULTS["indoor"], 72, {"unit_of_measurement": "°F"})
    await hass.async_block_till_done()
    assert manager.snapshot.indoor == 70
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert (
        entry.runtime_data is not manager and entry.runtime_data.snapshot.indoor == 72
    )
    assert client.send_event.call_args.args[1]["actual"]["indoor"] == 72
    client.send_event.reset_mock()
    hass.states.async_set(DEFAULTS["indoor"], 73, {"unit_of_measurement": "°F"})
    await hass.async_block_till_done()
    reports = [
        call.args[1]["actual"]["indoor"] for call in client.send_event.call_args_list
    ]
    assert reports == [73]
    client.subscriptions.pop(1)()
    client.send_event.reset_mock()
    entry.runtime_data.publish_dashboard()
    client.send_event.assert_not_called()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.config_entries.async_remove(entry.entry_id)
    assert hass.config_entries.async_get_entry(entry.entry_id) is None


async def test_real_shutdown_restores_history_and_model(tmp_path, monkeypatch):
    monkeypatch.setattr(Manager, "refresh_weather", AsyncMock())
    monkeypatch.setattr(Manager, "schedule_gas", Mock())
    monkeypatch.setattr(Manager, "schedule_realtime", Mock())
    trained = Model(version=3, thermal={"small": 4.5}, errors={"heat": 0.2})
    monkeypatch.setattr(coordinator, "train", Mock(return_value=trained))
    pref = {"boundary": 68, "target": 69, "ready_minute": None, "at": "committed"}
    key = "heat/0/7/unknown/normal"
    entry = MockConfigEntry(domain=DOMAIN, data=DEFAULTS)

    async def start(hass, config_entry):
        hass.data.pop(loader.DATA_CUSTOM_COMPONENTS)
        frame.async_setup(hass)
        hass.config.units = US_CUSTOMARY_SYSTEM
        hass.states.async_set(
            "climate.thermostat", "heat", {"hvac_modes": ["heat", "off"]}
        )
        hass.states.async_set(DEFAULTS["indoor"], 70, {"unit_of_measurement": "°F"})
        config_entry.add_to_hass(hass)
        with patch(
            "homeassistant.components.http.HomeAssistantHTTP.start",
            new_callable=AsyncMock,
        ):
            assert await async_setup_component(hass, DOMAIN, {})
        if config_entry.state != ConfigEntryState.LOADED:
            assert await hass.config_entries.async_setup(config_entry.entry_id)
        return config_entry.runtime_data

    def saved():
        return json.loads(
            (tmp_path / ".storage" / f"{DOMAIN}.{entry.entry_id}.history").read_text()
        )["data"]

    async with async_test_home_assistant(config_dir=str(tmp_path)) as hass:
        manager = await start(hass, entry)
        calls = [
            async_mock_service(hass, "climate", service)
            for service in ("set_temperature", "set_hvac_mode", "set_fan_mode")
        ]
        await manager.fit()
        assert saved()["model"]["version"] == 3 and saved()["last_fit"]
        first_fit = saved()["last_fit"]
        manager.learning.preferences[key] = pref
        manager.learning.version = 1
        manager.learning.changes.append(
            {"id": "test-change", "key": key, "prior": None, "at": pref["at"]}
        )
        await hass.services.async_call(
            DOMAIN, "undo_learning", {"change_id": "test-change"}, blocking=True
        )
        assert (
            saved()["learning"]["preferences"] == {}
            and saved()["learning"]["version"] == 2
        )

        # Simulate state accumulated after the most recent checkpoint.
        manager.learning.preferences[key] = pref
        manager.learning.version = 3
        observation = {"time": datetime.now(UTC).timestamp(), "air": 70, "valid": False}
        manager.records.history.setdefault("observations", []).append(observation)
        # Keep the fixture inside the detail retention window.
        recent_day = (datetime.now(CHICAGO).date() - timedelta(days=1)).isoformat()
        manager.records.history["summaries"] = {recent_day: {"minutes": {"heating": 5}}}
        assert observation not in saved().get("observations", [])
        final_write = Mock()
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_FINAL_WRITE, final_write)
        await hass.async_stop()
        final_write.assert_called_once()
        assert manager.stopped and manager.shutdown_unsub is None
        assert calls == [[], [], []]
        watermark = manager.metrics.accounted_through
        assert saved()["accounted_through"] == watermark.isoformat()
        assert not saved().get("pending_heating")
        await manager.stop()

    async with async_test_home_assistant(config_dir=str(tmp_path)) as hass:
        recovered_entry = MockConfigEntry(
            domain=DOMAIN, data=DEFAULTS, entry_id=entry.entry_id
        )
        recovered = await start(hass, recovered_entry)
        assert recovered.model == trained
        assert recovered.metrics.accounted_through >= watermark
        assert recovered.records.history["last_fit"] == first_fit
        assert (
            recovered.learning.version == 3
            and recovered.learning.preferences[key] == pref
        )
        assert observation in recovered.records.history["observations"]
        assert (
            recovered.records.history["summaries"][recent_day]["minutes"]["heating"]
            == 5
        )
        assert recovered.control.mode == "shadow"
        assert await hass.config_entries.async_unload(recovered_entry.entry_id)
        assert recovered.shutdown_unsub is None
        await hass.async_stop()
