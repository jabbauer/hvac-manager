"""Install and switch release packages against one isolated Home Assistant backup."""

import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import loader
from homeassistant.components import frontend
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import frame
from homeassistant.setup import async_setup_component
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
    async_test_home_assistant,
)

ROOT = Path(__file__).resolve().parents[1]
DOMAIN = "hvac_manager"
INTEGRATION = Path("custom_components") / DOMAIN
SOURCES = {
    "thermostat": "climate.release_thermostat",
    "indoor": "sensor.release_indoor",
}


def install(source, config):
    target = config / INTEGRATION
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))


def test_install_upgrade_migration_reload_and_rollback(tmp_path):
    ref = os.environ.get("HVAC_MANAGER_LEGACY_REF")
    if not ref:
        pytest.skip("Set HVAC_MANAGER_LEGACY_REF=v0.1.5 with the public tag present")
    archive = subprocess.check_output(
        ["git", "archive", "--format=zip", ref, "--", str(INTEGRATION.as_posix())],
        cwd=ROOT,
    )
    previous = tmp_path / "previous"
    with zipfile.ZipFile(io.BytesIO(archive)) as package:
        package.extractall(previous)
    legacy = previous / INTEGRATION
    assert manifest_version(legacy) == "0.1.5"

    def run(phase, config):
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join(
            path
            for path in env.get("PYTHONPATH", "").split(os.pathsep)
            if path and Path(path).resolve() not in (ROOT, ROOT / "tests")
        )
        result = subprocess.run(
            [sys.executable, __file__, phase, str(config)],
            cwd=config,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        print(result.stdout.strip())

    config = tmp_path / "config"
    install(ROOT / INTEGRATION, config)
    run("fresh", config)
    config = tmp_path / "upgrade"
    install(legacy, config)
    run("previous", config)
    backup = tmp_path / "backup"
    shutil.copytree(config / ".storage", backup)
    install(ROOT / INTEGRATION, config)
    run("upgrade", config)
    run("restart", config)
    install(legacy, config)
    shutil.rmtree(config / ".storage")
    shutil.copytree(backup, config / ".storage")
    run("rollback", config)


def manifest_version(package):
    return json.loads((package / "manifest.json").read_text(encoding="utf-8"))[
        "version"
    ]


async def exercise(phase, config):
    old = phase in ("previous", "rollback")
    fresh = phase in ("fresh", "previous")
    version = manifest_version(config / INTEGRATION)
    assert version == ("0.1.5" if old else "0.5.0b5")
    async with async_test_home_assistant(config_dir=str(config)) as hass:
        del hass.data[loader.DATA_CUSTOM_COMPONENTS]
        frame.async_setup(hass)
        await hass.config_entries.async_initialize()
        hass.config.units = US_CUSTOMARY_SYSTEM
        hass.states.async_set(
            SOURCES["thermostat"], "heat", {"hvac_modes": ["heat", "off"]}
        )
        hass.states.async_set(SOURCES["indoor"], 70, {"unit_of_measurement": "°F"})
        # Resolve the implementation from the installed custom component directory.
        integration = await loader.async_get_integration(hass, DOMAIN)
        module = await integration.async_get_component()
        assert (
            Path(module.__file__).resolve().parent == (config / INTEGRATION).resolve()
        )
        from custom_components.hvac_manager.const import ASSET_MODULE
        from custom_components.hvac_manager.coordinator import Manager

        if fresh:
            entry = MockConfigEntry(domain=DOMAIN, data=SOURCES)
            entry.add_to_hass(hass)
            hass.config_entries.async_update_entry(
                entry, title="Synthetic HVAC release"
            )
        else:
            (entry,) = hass.config_entries.async_entries(DOMAIN)
            assert entry.title == "Synthetic HVAC release" and entry.data == SOURCES
        climate_calls = {
            service: async_mock_service(hass, "climate", service)
            for service in ("set_temperature", "set_hvac_mode", "set_fan_mode")
        }
        with (
            patch.object(Manager, "refresh_weather", new_callable=AsyncMock),
            patch.object(Manager, "schedule_gas"),
            patch.object(Manager, "schedule_realtime"),
            patch(
                "homeassistant.components.http.HomeAssistantHTTP.start",
                new_callable=AsyncMock,
            ),
        ):
            assert await async_setup_component(hass, DOMAIN, {})
            if entry.state != ConfigEntryState.LOADED:
                assert await hass.config_entries.async_setup(entry.entry_id)
            first = entry.runtime_data
            assert first.control.mode == "shadow" and first.snapshot.indoor == 70
            assert DOMAIN in hass.data[frontend.DATA_PANELS]
            assert ASSET_MODULE in hass.data[frontend.DATA_EXTRA_MODULE_URL].urls
            storage = config / ".storage"
            history = storage / f"{DOMAIN}.{entry.entry_id}.history"
            control = storage / f"{DOMAIN}.{entry.entry_id}.control"
            rates = storage / f"{DOMAIN}.{entry.entry_id}.rates"
            backfill = storage / f"{DOMAIN}.{entry.entry_id}.heating_backfill"
            day = (datetime.now() - timedelta(days=2)).date().isoformat()
            if phase == "previous":
                first.records.history["summaries"] = {day: {"minutes": {"heating": 17}}}
                await hass.services.async_call(
                    DOMAIN, "set_hold", {"target": 71}, blocking=True
                )
            elif phase != "fresh":
                assert any(
                    row.get("minutes", {}).get("heating") == 17
                    for row in first.records.history["summaries"].values()
                )
                assert first.control.hold and first.control.hold.target == 71
                if phase == "restart":
                    assert first.metrics.accounted_through is not None
                    assert entry.options["normal_low"] == 68
                elif phase == "rollback":
                    assert "normal_low" not in entry.options
            if phase in ("fresh", "upgrade"):
                assert hass.config_entries.async_update_entry(
                    entry, options={"normal_low": 68}
                )
                await hass.async_block_till_done()
                current = entry.runtime_data
                assert (
                    first.closed
                    and first.stopped
                    and not first.unsub
                    and not first.listeners
                )
                assert current is not first and current.settings["normal_low"] == 68
                assert (
                    list(hass.data[frontend.DATA_EXTRA_MODULE_URL].urls).count(
                        ASSET_MODULE
                    )
                    == 1
                )
                assert first.worker is None or first.worker.done()
                hass.states.async_set(
                    SOURCES["indoor"], 72, {"unit_of_measurement": "°F"}
                )
                await hass.async_block_till_done()
                assert first.snapshot.indoor == 70 and current.snapshot.indoor == 72
            if phase == "fresh":
                await entry.runtime_data.save_control()
                await entry.runtime_data.save_history()
                await entry.runtime_data.save_rates()
                await entry.runtime_data.records.backfill.async_save({"sources": {}})
                assert all(
                    path.is_file() for path in (history, control, rates, backfill)
                )
                unrelated = storage / "synthetic_unrelated"
                unrelated.write_text("leave in place", encoding="utf-8")
                assert await hass.config_entries.async_unload(entry.entry_id)
                await hass.config_entries.async_remove(entry.entry_id)
                assert not any(
                    path.exists() for path in (history, control, rates, backfill)
                )
                assert DOMAIN not in hass.data[frontend.DATA_PANELS]
                assert (
                    ASSET_MODULE not in hass.data[frontend.DATA_EXTRA_MODULE_URL].urls
                )
                assert unrelated.read_text(encoding="utf-8") == "leave in place"
                assert hass.states.get(SOURCES["thermostat"]) is not None
            await hass.async_stop()
            assert all(not calls for calls in climate_calls.values())
            if phase in ("previous", "upgrade"):
                saved = json.loads(history.read_text(encoding="utf-8"))["data"]
                assert ("accounted_through" in saved) == (phase == "upgrade")
        print(f"{phase}: {version}, isolated start/stop, zero climate calls")


if __name__ == "__main__":
    asyncio.run(exercise(sys.argv[1], Path(sys.argv[2])))
