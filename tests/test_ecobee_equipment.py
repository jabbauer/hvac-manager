from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from homeassistant.config_entries import ConfigEntryState

from custom_components.hvac_manager.config_flow import HVACOptions
from custom_components.hvac_manager.const import DEFAULTS, POLICY
from custom_components.hvac_manager.ecobee import (
    entity_registry,
    equipment_settings,
    heat_run_on,
    imported_thresholds,
    minimum_on_times,
    peak_run_on,
)
from custom_components.hvac_manager.inputs import HOUR, MINUTE
from custom_components.hvac_manager.model import Model, stage_label
from custom_components.hvac_manager.planner import action_for, simulate
from custom_components.hvac_manager.types import (
    Demand,
    ForecastSlot,
    Snapshot,
    Thermostat,
)


@pytest.mark.asyncio
async def test_equipment_flow_detects_configured_ecobee_and_retains_generic_options(
    monkeypatch,
):
    entities = {
        entity: SimpleNamespace(
            entity_id=entity,
            domain="climate",
            platform=platform,
            config_entry_id="account",
            unique_id=entity,
            device_id="paired" if entity != "climate.other" else "unpaired",
        )
        for entity, platform in (
            ("climate.control", "homekit_controller"),
            ("climate.stage", "ecobee"),
            ("climate.other", "ecobee"),
        )
    }
    monkeypatch.setattr(
        entity_registry, "async_get", lambda _: SimpleNamespace(async_get=entities.get)
    )
    monkeypatch.setattr(
        "custom_components.hvac_manager.providers.device_registry.async_get",
        lambda _: SimpleNamespace(async_get=lambda _: None),
    )

    class Flow(HVACOptions):
        @property
        def config_entry(self):
            return self.entry

    flow = Flow()
    account = ecobee_account(
        ("climate.stage", {"heatCoolMinDelta": 50, "stage1HeatingDissipationTime": 60})
    )
    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_get_entry={"account": account}.get)
    )
    flow.entry = SimpleNamespace(
        data={"thermostat": "climate.control"},
        options={"heat1_kw": 0.24, "deadband": 0.75, "run_on_minutes": 6},
    )
    generic = await flow.async_step_equipment()
    assert generic["step_id"] == "equipment"
    flow.entry.options["stage_source"] = "climate.stage"
    form = await flow.async_step_equipment()
    assert form["step_id"] == "ecobee_equipment"
    assert form["description_placeholders"]["heat_cool_min_delta"] == "5"
    assert form["description_placeholders"]["heat_dissipation_time"] == "60"
    empty = await flow.async_step_ecobee_equipment(form["data_schema"]({}))
    assert empty["data"]["ecobee_thresholds"] == {}
    ecobee = form["data_schema"](
        {
            "staging_rule": "temperature",
            "reverse_staging": "off",
            "heat_stage_2_temp_delta": 4,
            "heat_stage_1_max_runtime": 120,
            "heat_dissipation_time": 60,
            "compressor_min_cycle_off_time": 300,
            "heat1_kw": 0.24,
            "run_on_minutes": 6,
        }
    )
    combined = {**ecobee, "staging_rule": "temperature_or_runtime"}
    for key in ("heat_stage_1_max_runtime", "heat_stage_2_temp_delta"):
        invalid = {k: v for k, v in combined.items() if k != key}
        result = await flow.async_step_ecobee_equipment(invalid)
        assert result["errors"]["staging_rule"] == "combined_thresholds"
    both = (await flow.async_step_ecobee_equipment(combined))["data"]
    assert both["ecobee_thresholds"]["staging_rule"] == "temperature_or_runtime"
    saved = (await flow.async_step_ecobee_equipment(ecobee))["data"]
    assert saved["ecobee_threshold_source"] == "climate.stage"
    assert saved["ecobee_thresholds"]["heat_stage_1_max_runtime"] == 120
    assert "heat_cool_min_delta" not in saved["ecobee_thresholds"]
    assert saved["deadband"] == 0.75
    assert saved["heat1_kw"] == 0.24
    flow.entry.options = saved
    form = await flow.async_step_equipment()
    fields = {field.schema: field for field in form["data_schema"].schema}
    assert fields["heat_dissipation_time"].description["suggested_value"] == 60
    flow.entry.options["stage_source"] = "climate.other"
    other = await flow.async_step_equipment()
    assert other["step_id"] == "equipment"


def ecobee_account(*rows):
    return SimpleNamespace(
        domain="ecobee",
        state=ConfigEntryState.LOADED,
        runtime_data=SimpleNamespace(
            ecobee=SimpleNamespace(
                thermostats=[
                    {"identifier": identifier, "settings": raw}
                    for identifier, raw in rows
                ]
            )
        ),
    )


def test_ecobee_cache_matches_selected_device_and_only_imports_known_fields():
    account = ecobee_account(
        ("downstairs", {"heatCoolMinDelta": 30, "compressorProtectionMinTime": 180}),
        (
            "upstairs",
            {
                "heatCoolMinDelta": 50,
                "compressorProtectionMinTime": 300,
                "stage1HeatingDissipationTime": 60,
                "stage1CoolingDissipationTime": 45,
                "stage1HeatingDifferentialTemp": 10,
                "stage1CoolingDifferentialTemp": 5,
            },
        ),
    )
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_get_entry={"account": account}.get)
    )
    stage_source = SimpleNamespace(
        entity_id="climate.stage", config_entry_id="account", unique_id="upstairs"
    )
    automatic = imported_thresholds(hass, stage_source)
    assert automatic == {
        "heat_cool_min_delta": 5,
        "compressor_min_cycle_off_time": 300,
        "heat_dissipation_time": 60,
        "cool_dissipation_time": 45,
    }
    defaults = {**POLICY, "thermostat": "climate.control"}
    assert (
        equipment_settings(defaults, stage_source, automatic)["ecobee_thresholds"]
        == automatic
    )
    configured = {
        **defaults,
        "ecobee_threshold_source": "climate.stage",
        "ecobee_thresholds": {
            "heat_dissipation_time": 90,
            "heat_stage_2_temp_delta": 4,
        },
    }
    raw = account.runtime_data.ecobee.thermostats[1]["settings"]
    raw.update(
        compressorProtectionMinTime=360,
        stage1HeatingDissipationTime=75,
        stage1CoolingDissipationTime=-1,
        heatCoolMinDelta=True,
    )
    automatic = imported_thresholds(hass, stage_source)
    resolved = equipment_settings(configured, stage_source, automatic)
    assert resolved["stage_source"] == "climate.stage"
    assert resolved["ecobee_thresholds"] == {
        "compressor_min_cycle_off_time": 360,
        "heat_dissipation_time": 90,
        "heat_stage_2_temp_delta": 4,
    }
    assert heat_run_on(resolved) == 1.5
    assert peak_run_on(resolved, 8) == 8
    account.state = ConfigEntryState.NOT_LOADED
    assert imported_thresholds(hass, stage_source) == {}
    assert (
        equipment_settings(configured, stage_source, {})["ecobee_thresholds"]
        == configured["ecobee_thresholds"]
    )


def test_ecobee_uses_selected_staging_trigger_and_holds_stage_two_until_call_ends():
    native = {
        "staging_rule": "temperature",
        "reverse_staging": "off",
        "heat_stage_2_temp_delta": 4,
        "heat_stage_1_max_runtime": 120,
        "heat_differential": 1,
    }
    settings = {"ecobee_thresholds": native}
    assert stage_label(3.9, 130, settings)[1] == 1
    assert stage_label(4, 0, settings)[1] == 2
    assert stage_label(1, 15, settings, previous_stage=2)[1] == 2
    native["reverse_staging"] = "on"
    assert stage_label(1, 15, settings, previous_stage=2)[1] == 1
    native["staging_rule"] = "runtime"
    assert stage_label(5, 119, settings)[1] == 1
    assert stage_label(5, 120, settings)[1] == 2
    native["staging_rule"] = "unverified"
    assert stage_label(5, 130, settings)[1] is None
    assert stage_label(3.9, 130, {"stage_delta": 4, "stage_minutes": 120})[1] == 2


def test_differentials_and_dissipation_do_not_replace_generic_peak_maximum():
    native = {
        "heat_differential": 1,
        "cool_differential": 0.5,
        "heat_dissipation_time": 60,
    }
    heat, cool = Demand("heat", 70), Demand("cool", 75)
    assert action_for(heat, 69.4, "idle", 0.5, native)[0] == "idle"
    assert action_for(heat, 69, "idle", 0.5, native)[0] == "heating"
    assert action_for(heat, 70, "heating", 0.5, native)[0] == "idle"
    assert action_for(cool, 75.5, "idle", 0.5, native)[0] == "cooling"
    assert action_for(cool, 75, "cooling", 0.5, native)[0] == "idle"
    assert action_for(heat, 70, "heating", 0.5)[0] == "heating"
    settings = {"ecobee_thresholds": native}
    assert heat_run_on(settings) == 1
    assert peak_run_on(settings, 8) == 8
    assert peak_run_on({**settings, "run_on_minutes": 6}, 8) == 6


def test_compressor_off_time_applies_only_to_cooling_in_plan():
    now = datetime(2026, 12, 14, 18, tzinfo=UTC)
    slot = ForecastSlot(now, now + HOUR, temperature=72, price=0.1)
    snap = Snapshot(now, 1, Thermostat("cool", "idle"), 72, 45, 72, 45, (), (slot,))
    grid = now, now + 10 * MINUTE
    settings = {
        "ecobee_thresholds": {"compressor_min_cycle_off_time": 300},
        "last_cooling_end": now,
    }
    cool = simulate(snap, grid, [Demand("cool", 70)], Model(), settings, {}, (65, 84))
    heat = simulate(snap, grid, [Demand("heat", 74)], Model(), settings, {}, (65, 84))
    assert [step.runtime for step in cool.steps] == [0, 5]
    assert [step.runtime for step in heat.steps] == [5, 5]


@pytest.mark.parametrize(
    ("mode", "action", "target", "expected"),
    [
        ("heat", "heating", 69, [5, 0, 0]),
        ("cool", "cooling", 75, [5, 5, 0]),
    ],
)
def test_furnace_and_compressor_use_separate_minimum_on_times(
    mode, action, target, expected
):
    now = datetime(2026, 12, 14, 18, tzinfo=UTC)
    slot = ForecastSlot(now, now + HOUR, temperature=72, price=0.1)
    snap = Snapshot(now, 1, Thermostat(mode, action), 72, 45, 72, 45, (), (slot,))
    result = simulate(
        snap,
        (now, now + 15 * MINUTE),
        [Demand(mode, target)],
        Model(),
        {"ecobee_thresholds": {"heat_min_on_time": 5, "compressor_min_on_time": 10}},
        {},
        (65, 84),
    )
    assert [step.runtime for step in result.steps] == expected


def test_partial_ecobee_import_preserves_generic_run_on_and_inferred_staging():
    entity = SimpleNamespace(entity_id="climate.synthetic")
    configured = {
        **DEFAULTS,
        **POLICY,
        "run_on_minutes": 2,
        "stage_delta": 3,
        "stage_minutes": 12,
    }
    resolved = equipment_settings(
        configured, entity, {"compressor_min_cycle_off_time": 300}
    )
    assert heat_run_on(resolved) == 2
    assert stage_label(4, 0, resolved) == stage_label(4, 0, configured)
    assert resolved["equipment_provenance"]["heat_dissipation_time"] == "generic"
    assert (
        resolved["equipment_provenance"]["compressor_min_cycle_off_time"] == "imported"
    )


def test_threshold_precedence_with_zero_and_disappearing_cache():
    entity = SimpleNamespace(entity_id="climate.synthetic")
    configured = {
        **DEFAULTS,
        **POLICY,
        "run_on_minutes": 2,
        "cycle_minutes": 4,
        "ecobee_threshold_source": entity.entity_id,
        "ecobee_thresholds": {"heat_dissipation_time": 0, "heat_min_on_time": 0},
    }
    imported = {
        "compressor_min_cycle_off_time": 300,
        "compressor_min_on_time": 6,
        "heat_dissipation_time": 60,
        "cool_dissipation_time": 0,
        "heat_cool_min_delta": 6,
    }
    available, absent, restored = (
        equipment_settings(configured, entity, raw) for raw in (imported, {}, imported)
    )
    assert available == restored
    assert heat_run_on(available) == heat_run_on(absent) == 0
    assert peak_run_on(available, 8) == 2
    assert minimum_on_times(available) == {"heating": 0, "cooling": 6}
    assert minimum_on_times(absent) == {"heating": 0, "cooling": 4}
    assert available["equipment_provenance"]["heat_dissipation_time"] == "manual"
    assert absent["equipment_provenance"]["compressor_min_on_time"] == "generic"
    assert absent["equipment_provenance"]["cool_dissipation_time"] == "unknown"
    assert available["ecobee_thresholds"]["cool_dissipation_time"] == 0
    assert available["separation"] == 6 and absent["separation"] == POLICY["separation"]


def test_partial_differential_keeps_generic_hysteresis_for_other_mode():
    native = {"heat_differential": 0}
    assert action_for(Demand("heat", 72), 72, "idle", 1, native)[0] == "heating"
    assert action_for(Demand("cool", 72), 71.5, "cooling", 1, native)[0] == "cooling"
    assert action_for(Demand("cool", 72), 73, "idle", 1, native)[0] == "idle"
