import asyncio
import json
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant import loader
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import frame
from homeassistant.setup import async_setup_component
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
    async_test_home_assistant,
)
from test_presence import report as presence_report
from test_scheduled_recovery import (
    BOUNDS,
    GAS,
    MODEL,
    OCCUPIED,
    SETTINGS,
    cold_return,
)
from test_shadow_prices_and_risk import (
    joint_shadow_evidence,
    search_with_joint_evidence,
)
from test_shadow_staging_sensitivity import ambiguous_staging_replay

from custom_components.hvac_manager import coordinator
from custom_components.hvac_manager.api import view
from custom_components.hvac_manager.const import DEFAULTS, DOMAIN
from custom_components.hvac_manager.coordinator import Manager
from custom_components.hvac_manager.inputs import HOUR, MINUTE
from custom_components.hvac_manager.learning import Learning
from custom_components.hvac_manager.presence import (
    Presence,
    PresenceDecision,
    ReturnPolicy,
)
from custom_components.hvac_manager.rates import Prices
from custom_components.hvac_manager.recovery import search_recovery
from custom_components.hvac_manager.supervisor import Conditions
from custom_components.hvac_manager.types import ControlState, Hold, Peak, Plan

CONFIG = {
    "mode": "phones",
    "people": ["person.synthetic"],
    "recovery_enabled": True,
    "targets": {"heat_occupied": 72, "heat_away": 67},
}


def manager_state():
    manager = Manager.__new__(Manager)
    manager.control = ControlState(
        mode="shadow", intended_mode="heat", ready=cold_return().ready
    )
    manager.conditions = Conditions()
    manager.presence = Presence(CONFIG)
    manager.presence.decision = PresenceDecision(
        "away", "Synthetic phones away", "confirmed"
    )
    manager.returns = ReturnPolicy(CONFIG)
    manager.snapshot = cold_return(1)
    manager.settings = SETTINGS
    manager.model = MODEL
    manager.learning = Learning()
    manager.metrics = SimpleNamespace(action_since=None, last_cooling_end=None, slow=72)
    manager.closed = False
    manager.gas_versions, manager.gas_failures = (), set()
    manager.gas_price, manager.gas_rows = None, []
    manager.shadow = {}
    manager.shadow_key = manager.shadow_safety = None
    manager.shadow_request = manager.shadow_cancel = manager.next_shadow = None
    manager.shadow_observed = None
    manager.shadow_evidence = ((), (), ())
    manager.shadow_revision = 0
    manager.plan_again = False
    manager.plan = None
    manager.last_decision = None
    manager.metrics.archive = Mock()
    manager.queue_evaluation = Mock()
    manager.publish = Mock()
    manager.request_plan = lambda: setattr(manager, "plan_again", True)
    return manager


@pytest.mark.asyncio
async def test_schedule_edit_arrival_and_hold_cancel_and_coalesce_one_worker():
    manager = manager_state()
    pending = asyncio.Event()
    allow_first = asyncio.Event()
    calls, completed = [], []

    async def executor(function, *args):
        if function is coordinator.build_plan:
            return SimpleNamespace(revision=args[0].revision)
        assert function is search_recovery
        calls.append(args)
        if len(calls) == 1:
            pending.set()
            await allow_first.wait()
        result = SimpleNamespace(
            comparison=SimpleNamespace(partial=False, disposition="economic_comparison")
        )
        completed.append(result)
        return result

    manager.hass = SimpleNamespace(async_add_executor_job=executor)
    manager.update_shadow(manager.snapshot)
    task = asyncio.create_task(manager.planning())
    try:
        await asyncio.wait_for(pending.wait(), 3)
        original_revision = manager.shadow_revision
        first_cancel = calls[0][-1]
        manager.returns = ReturnPolicy(
            {**CONFIG, "targets": {"heat_occupied": 72, "heat_away": 68}}
        )
        manager.update_shadow(manager.snapshot)
        assert first_cancel.is_set() and manager.shadow_revision > original_revision
        manager.presence.decision = PresenceDecision(
            "occupied", "Resident arrived", "positive"
        )
        manager.update_shadow(manager.snapshot)
        assert (
            manager.shadow["status"] == "occupied" and manager.shadow["result"] is None
        )
        assert manager.control.ready == cold_return().ready
        manager.presence.decision = PresenceDecision("away", "Away again", "confirmed")
        manager.update_shadow(manager.snapshot)
        manager.control.hold = Hold(71, manager.control.ready.time, "heat")
        manager.snapshot = replace(manager.snapshot, hold=manager.control.hold)
        manager.update_shadow(manager.snapshot)
        assert len(calls) == 1
        allow_first.set()
        await asyncio.wait_for(task, 3)
        assert len(calls) == 2
        assert calls[-1][1] is MODEL
        assert calls[-1][0].hold == manager.control.hold and calls[-1][-2] == 68
        assert manager.shadow["result"] is completed[-1]
        assert manager.plan.revision == manager.snapshot.revision
    finally:
        if not task.done():
            task.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh_before_publication", (True, False))
async def test_indoor_change_rejects_inflight_72_degree_result(
    refresh_before_publication,
):
    manager = manager_state()
    manager.snapshot = cold_return(5)
    manager.control.ready = manager.snapshot.ready
    started, complete_first = asyncio.Event(), asyncio.Event()
    requests, published = [], []

    async def executor(function, *args):
        if function is coordinator.build_plan:
            return SimpleNamespace(revision=args[0].revision)
        requests.append(args)
        if len(requests) == 1:
            started.set()
            await complete_first.wait()
        return SimpleNamespace(
            comparison=SimpleNamespace(
                partial=False, disposition="economic_comparison"
            ),
            indoor=args[0].indoor,
        )

    manager.hass = SimpleNamespace(async_add_executor_job=executor)
    manager.publish = lambda: published.append(
        getattr(manager.shadow.get("result"), "indoor", None)
    )
    manager.update_shadow(manager.snapshot)
    task = asyncio.create_task(manager.planning())
    try:
        await asyncio.wait_for(started.wait(), 3)
        manager.snapshot = replace(
            manager.snapshot, now=manager.snapshot.now + MINUTE, indoor=64
        )
        if refresh_before_publication:
            manager.update_shadow(manager.snapshot)
        cancelled_on_refresh = requests[0][-1].is_set()
        complete_first.set()
        await asyncio.wait_for(task, 3)
        print(
            f"Indoor change: explicit refresh={refresh_before_publication}; cancelled before publication={cancelled_on_refresh}; "
            f"requested {[args[0].indoor for args in requests]}; published {published}"
        )
        assert not refresh_before_publication or cancelled_on_refresh
        assert [args[0].indoor for args in requests] == [72, 64]
        assert 72 not in published and 64 in published
    finally:
        if not task.done():
            task.cancel()


def test_displayed_result_changes_on_material_inputs_but_not_provider_timestamps():
    manager = manager_state()
    manager.update_shadow(manager.snapshot)
    result = object()
    manager.shadow.update(status="evaluated", result=result)
    revision, cancel = manager.shadow_revision, manager.shadow_cancel
    later = replace(manager.snapshot, now=manager.snapshot.now + MINUTE)
    refreshed = replace(
        later,
        forecasts=tuple(
            replace(slot, weather_issue=later.now, condition="updated metadata")
            for slot in later.forecasts
        ),
    )
    manager.update_shadow(refreshed)
    assert manager.shadow_revision == revision and not cancel.is_set()
    assert manager.shadow["result"] is result
    manager.update_shadow(replace(refreshed, indoor=64))
    assert manager.shadow_revision > revision and cancel.is_set()
    assert (
        manager.shadow["status"] == "pending_search"
        and manager.shadow["result"] is None
    )


def test_freeze_does_not_delay_proposal_and_provider_loss_invalidates_it():
    manager = manager_state()
    manager.update_shadow(manager.snapshot)
    result = SimpleNamespace(
        comparison=SimpleNamespace(horizon=manager.snapshot.now + 24 * HOUR)
    )
    manager.shadow["result"] = result
    manager.presence.decision = PresenceDecision(
        "frozen", "Negative evidence uncertain", "uncertain"
    )
    manager.update_shadow(manager.snapshot)
    assert manager.shadow["status"] == "frozen" and manager.shadow["result"] is result
    assert manager.shadow_request is None
    manager.update_shadow(replace(manager.snapshot, quality={"weather": "stale"}))
    assert (
        manager.shadow["status"] == "unavailable" and manager.shadow["result"] is None
    )
    manager.update_shadow(
        replace(
            manager.snapshot,
            quality={"weather": "available"},
            peaks=(),
            thermostat=replace(
                manager.snapshot.thermostat, action="heating", heating_stage=2
            ),
        )
    )
    assert manager.shadow["status"] == "frozen" and manager.shadow["result"] is None


def test_tracker_link_changes_replace_both_subscriptions(monkeypatch):
    manager = manager_state()
    previous = ("person.synthetic", "device_tracker.old")
    manager.presence_entities = previous
    old_unsubs = manager.presence_unsub = [Mock(), Mock()]
    manager.hass = SimpleNamespace(
        states={
            "person.synthetic": presence_report(
                "home", device_trackers=["device_tracker.new"]
            ),
            "device_tracker.new": presence_report("home"),
        }
    )
    callbacks = [Mock(), Mock()]
    monkeypatch.setattr(coordinator, "async_track_state_change_event", callbacks[0])
    monkeypatch.setattr(coordinator, "async_track_state_report_event", callbacks[1])
    manager.refresh_presence(manager.snapshot.now)
    expected = ("person.synthetic", "device_tracker.new")
    assert manager.presence_entities == expected
    assert manager.presence.decision.state == "occupied"
    for old, subscribe in zip(old_unsubs, callbacks, strict=True):
        old.assert_called_once_with()
        subscribe.assert_called_once_with(
            manager.hass, expected, manager.presence_changed
        )


def test_shadow_api_diagnostics_for_all_recovery_outcomes():
    manager = manager_state()
    manager.snapshot = cold_return(12)
    add_view_inputs(manager)
    snap = manager.snapshot

    def diagnostics(status):
        payload = view(manager)
        json.dumps(payload, default=str, allow_nan=False)
        assert payload["actual"]["thermostat"]["target"] == 72
        assert payload["shadow_recovery"]["status"] == status
        return payload["shadow_recovery"]

    check_diagnostic_states(manager, snap, diagnostics)


def test_shadow_api_exposes_staging_alternatives_without_a_recovery_proposal():
    manager = manager_state()
    add_view_inputs(manager)
    manager.snapshot, settings = ambiguous_staging_replay()
    manager.shadow = {
        "status": "evaluated",
        "result": search_recovery(
            manager.snapshot, MODEL, settings, GAS, BOUNDS, OCCUPIED, 71
        ),
    }
    payload = view(manager)
    recovery = payload["shadow_recovery"]
    assert recovery["result"]["selected"] is None
    assert recovery["result"]["comparison"]["chosen"] == "reference"
    assert (
        not recovery["economic_valid"]
        and "Plausible staging rules disagree" in recovery["suppression_reason"]
    )
    assert (
        payload["shadow_experiments"]["staging"]["outcomes"][1]["chosen"]
        == "recovery-9"
    )
    assert payload["shadow_experiments"]["risk"]["reason"] == "staging_sensitivity"


def test_shadow_api_exposes_active_risk_with_inactive_learned_prices():
    manager = manager_state()
    add_view_inputs(manager)
    manager.snapshot = cold_return(5)
    manager.shadow = {
        "status": "evaluated",
        "result": search_with_joint_evidence(
            joint_shadow_evidence(13), snap=manager.snapshot
        ),
    }
    payload = view(manager)
    json.dumps(payload, default=str, allow_nan=False)
    recovery = payload["shadow_recovery"]["result"]
    prices, risk = (payload["shadow_experiments"][key] for key in ("prices", "risk"))
    assert prices["status"] == "inactive" and prices["matched_mature_days"] == 13
    assert prices["reason"] == "insufficient_matched_simulation_days"
    assert risk["status"] == "active" and risk["blocks"] == 80
    assert risk["holdout_start"] is not None and risk["price_training_cutoff"] is None
    assert risk["candidates"]["reference"]["successes"] == risk["completed"] == 20
    assert risk["candidates"]["recovery-152"]["successes"] == 8
    assert risk["selected"] == recovery["comparison"]["chosen"] == "reference"
    assert (
        recovery["selected"] is None and payload["actual"]["thermostat"]["target"] == 72
    )
    reason = payload["shadow_recovery"]["suppression_reason"]
    assert reason == "Scenario risk favors the occupied reference."


def add_view_inputs(manager):
    manager.entry = SimpleNamespace(entry_id="synthetic")
    manager.status = "Shadow"
    manager.masked_price = False
    manager.prices = Prices()
    manager.records = SimpleNamespace(history={}, heating_backfill={})
    manager.metrics.totals = lambda *_: {}
    manager.metrics.stage_recovery = SimpleNamespace(summary=lambda _: {})
    manager.provider_status = {"weather": {"provenance": "weatherflow_cloud"}}


def check_diagnostic_states(manager, snap, diagnostics):
    for state, quality, status in (
        ("occupied", "positive", "occupied"),
        ("uncertain", "pending", "pending_vacancy"),
        ("away", "confirmed", "unknown_return"),
    ):
        manager.control.ready = None
        manager.presence.decision = PresenceDecision(
            state, "Synthetic evidence", quality
        )
        manager.update_shadow(snap)
        assert diagnostics(status)["presence"]["quality"] == quality

    manager.returns = ReturnPolicy(
        {**CONFIG, "returns": {"person.synthetic": {"tue": "22:00"}}}
    )
    manager.snapshot = replace(snap, ready=None)
    manager.update_shadow(manager.snapshot)
    assert diagnostics("pending_search")["deadline"]["source"] == "scheduled"
    assert manager.shadow_request[1].ready.time == snap.ready.time
    assert view(manager)["actual"]["ready"] is None and manager.control.ready is None
    manager.returns = ReturnPolicy(CONFIG)
    manager.snapshot = snap

    manager.control.shadow_return["occupied_until"] = (snap.now + HOUR).isoformat()
    manager.update_shadow(snap)
    assert diagnostics("missed_return")["result"] is None
    manager.control.shadow_return.clear()
    manager.control.ready = snap.ready
    manager.update_shadow(replace(snap, quality={"weather": "stale"}))
    assert (
        diagnostics("unavailable")["provenance"]["weather"]["provenance"]
        == "weatherflow_cloud"
    )
    peak = Peak(
        "synthetic",
        snap.ready.time,
        snap.ready.time + HOUR,
        snap.ready.time,
        ("PJM",),
        snap.now,
    )
    manager.update_shadow(replace(snap, peaks=(peak,)))
    assert diagnostics("constrained")["constraints"] == ("peak_at_deadline",)
    manager.control.ready = replace(snap.ready, mode="cool")
    manager.update_shadow(snap)
    assert diagnostics("constrained")["constraints"] == ("explicit_mode_conflict",)
    assert manager.control.ready.mode == "cool"
    manager.control.ready = snap.ready
    manager.update_shadow(snap)
    assert diagnostics("pending_search")["deadline"]["source"] == "explicit"

    def finish(result, status):
        manager.shadow.update(status=status, result=result)
        payload = diagnostics(status)["result"]["comparison"]
        return payload, next(
            (row for row in payload["candidates"] if row["name"] == payload["chosen"]),
            None,
        )

    partial, chosen = finish(
        search_recovery(snap, MODEL, SETTINGS, GAS, BOUNDS, OCCUPIED, 67, budget=0),
        "partial_search",
    )
    assert partial["evaluated"] == 0 < partial["eligible"] and chosen is None
    result = search_recovery(snap, MODEL, SETTINGS, GAS, BOUNDS, OCCUPIED, 67)
    full, chosen = finish(result, "evaluated")
    assert full["evaluated"] == full["eligible"] and len(full["candidates"]) == 2
    assert chosen["savings"] > 0 and all(chosen["arrival_temperatures"])
    assert chosen["nominal_ready"] and chosen["conservative_ready"]
    assert (
        chosen["energy"]["gas_cost"] is not None
        and chosen["energy"]["electric_cost"] is not None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "loss", ("forecast", "electricity", "signed_reprice", "future_gas", "all")
)
async def test_frozen_comparison_withdraws_unpriced_savings_until_vacancy_recovers(
    monkeypatch, loss
):
    await replay_frozen_provider_loss(monkeypatch, loss)


async def replay_frozen_provider_loss(monkeypatch, loss):
    manager = manager_state()
    snap = cold_return(5)
    snap = replace(
        snap,
        forecasts=tuple(
            replace(slot, price=slot.price * 0.61) for slot in snap.forecasts
        ),
    )
    gas = {day: price * 0.61 for day, price in GAS.items()}
    monkeypatch.setattr(coordinator, "select_rates", lambda day, *_: day)
    monkeypatch.setattr(coordinator, "marginal", gas.get)
    manager.snapshot = snap
    manager.control.ready = snap.ready
    add_view_inputs(manager)

    async def executor(function, *args):
        if function is coordinator.build_plan:
            return Plan(args[0].revision, args[0].now, args[0].now + MINUTE)
        return await asyncio.to_thread(function, *args)

    def report(label):
        payload = view(manager)
        shadow = payload["shadow_recovery"]
        comp = (shadow["result"] or {}).get("comparison")
        row = (
            next(
                (row for row in comp["candidates"] if row["name"] == comp["chosen"]), {}
            )
            if comp
            else {}
        )
        print(
            f"Frozen provider replay ({loss}/{label}): {shadow['status']}, "
            f"savings {row.get('savings')}, reason {shadow.get('suppression_reason')}"
        )
        return payload, row.get("savings")

    manager.hass = SimpleNamespace(async_add_executor_job=executor)
    manager.update_shadow(snap)
    await manager.planning()
    assert report("completed")[1] > 0
    manager.presence.decision = PresenceDecision(
        "frozen", "Lost vacancy heartbeat", "uncertain"
    )
    manager.snapshot = replace(snap, now=snap.now + MINUTE)
    manager.update_shadow(manager.snapshot)
    assert report("held")[1] > 0
    before_loss = view(manager)
    assert before_loss["shadow_recovery"]["economic_valid"]
    forecasts = snap.forecasts[:2] if loss in ("forecast", "all") else snap.forecasts
    if loss in ("electricity", "all"):
        forecasts = tuple(replace(slot, price=None) for slot in forecasts)
    if loss == "signed_reprice":
        forecasts = tuple(replace(slot, price=-slot.price) for slot in forecasts)
    if loss in ("future_gas", "all"):
        gas.pop(max(gas))
    manager.snapshot = replace(manager.snapshot, forecasts=forecasts)
    manager.update_shadow(manager.snapshot)
    blocked, savings = report("blocked")
    shadow = blocked["shadow_recovery"]
    assert (
        savings is None
        and not shadow["economic_valid"]
        and shadow["suppression_reason"]
    )
    if loss in ("forecast", "all"):
        assert shadow["result"] is None
    else:
        assert (
            shadow["result"]["selected"]
            == before_loss["shadow_recovery"]["result"]["selected"]
        )
        assert shadow["result"]["comparison"]["disposition"] == "cost_unverified"
        assert all(
            row["cost"] is None
            and row["energy"]["gas_cost"] is None
            and row["energy"]["electric_cost"] is None
            for row in shadow["result"]["comparison"]["candidates"]
        )
    assert manager.shadow_request is None

    gas.update({day: price * 0.61 for day, price in GAS.items()})
    manager.snapshot = replace(manager.snapshot, forecasts=snap.forecasts)
    manager.update_shadow(manager.snapshot)
    assert (
        report("sources back while frozen")[1] is None
        and manager.shadow_request is None
    )
    manager.presence.decision = PresenceDecision(
        "away", "Vacancy confirmed", "confirmed"
    )
    manager.update_shadow(manager.snapshot)
    await manager.planning()
    after_recovery, savings = report("recomputed")
    assert savings > 0 and after_recovery["shadow_recovery"]["status"] == "evaluated"
    assert after_recovery["shadow_recovery"]["economic_valid"]
    return before_loss, blocked, after_recovery


@pytest.mark.asyncio
async def test_automatic_demand_stream_is_identical_with_recovery_enabled(monkeypatch):
    seen = []

    def planned(snap, model, settings, gas, bounds):
        from custom_components.hvac_manager.planner import plan

        return plan(snap, model, settings, gas, bounds, deadline=0)

    monkeypatch.setattr(coordinator, "build_plan", planned)
    for enabled in (False, True):
        manager = manager_state()
        manager.control = ControlState(mode="automatic", intended_mode="heat")
        manager.settings = {
            **SETTINGS,
            "ownership_verified": True,
            "peak_verified": True,
        }
        manager.returns = ReturnPolicy({**CONFIG, "recovery_enabled": enabled})
        manager.snapshot = cold_return()
        manager.records = SimpleNamespace(history={})
        manager.save_control = AsyncMock()
        manager.save_learning = AsyncMock()
        manager.metrics.archive = Mock()
        received = []
        manager.actuator = SimpleNamespace(
            evaluate=AsyncMock(side_effect=lambda now, demand: received.append(demand))
        )
        manager.hass = SimpleNamespace(
            async_add_executor_job=AsyncMock(side_effect=lambda fn, *a: fn(*a))
        )
        manager.queue_evaluation = lambda: setattr(manager, "evaluate_again", True)
        for snap in (
            cold_return(),
            replace(cold_return(), indoor=64),
            replace(cold_return(), hold=Hold(68, cold_return().ready.time, "heat")),
        ):
            manager.snapshot = snap
            manager.control.hold = snap.hold
            manager.update_shadow(snap)
            assert manager.shadow_request is None
            manager.plan_again = True
            await manager.planning()
            await manager.evaluate()
        seen.append(received)
    assert len(seen[0]) == 3 and any(demand is not None for demand in seen[0])
    assert seen[0] == seen[1]
    print(
        "Automatic demand streams:",
        json.dumps(
            [
                [asdict(demand) if demand else None for demand in stream]
                for stream in seen
            ]
        ),
    )


@pytest.mark.asyncio
async def test_isolated_home_assistant_shadow_recovery_has_zero_climate_calls(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Manager, "refresh_weather", AsyncMock())
    monkeypatch.setattr(Manager, "schedule_gas", Mock())
    monkeypatch.setattr(Manager, "schedule_realtime", Mock())
    entry = MockConfigEntry(domain=DOMAIN, data=DEFAULTS, options={"presence": CONFIG})
    async with async_test_home_assistant(config_dir=str(tmp_path)) as hass:
        hass.data.pop(loader.DATA_CUSTOM_COMPONENTS)
        frame.async_setup(hass)
        hass.config.units = US_CUSTOMARY_SYSTEM
        calls = {
            name: async_mock_service(hass, "climate", name)
            for name in ("set_temperature", "set_hvac_mode", "set_fan_mode")
        }
        hass.states.async_set(
            DEFAULTS["thermostat"], "heat", {"hvac_modes": ["heat", "off"]}
        )
        hass.states.async_set(DEFAULTS["indoor"], 72, {"unit_of_measurement": "°F"})
        entry.add_to_hass(hass)
        with patch(
            "homeassistant.components.http.HomeAssistantHTTP.start",
            new_callable=AsyncMock,
        ):
            assert await async_setup_component(hass, DOMAIN, {})
        if entry.state != ConfigEntryState.LOADED:
            assert await hass.config_entries.async_setup(entry.entry_id)
        manager = entry.runtime_data
        await hass.async_block_till_done()
        manager.model = MODEL
        manager.snapshot = cold_return(0.5)
        manager.control.ready = manager.snapshot.ready
        manager.presence.decision = PresenceDecision(
            "away", "Synthetic vacancy", "confirmed"
        )
        manager.update_shadow(manager.snapshot)
        assert manager.shadow["status"] == "pending_search"
        await asyncio.wait_for(manager.worker, 12)
        report = view(manager)
        assert report["shadow_recovery"]["status"] == "evaluated"
        assert report["shadow_recovery"]["result"]["comparison"]["evaluated"] > 1
        experiments = report["shadow_experiments"]
        assert (
            experiments["calibration"]["status"]
            == experiments["prices"]["status"]
            == "inactive"
        )
        assert experiments["calibration"]["recorded_calls"] == 0
        assert experiments["risk"]["status"] == "unavailable"
        assert report["shadow_recovery"]["result"]["replay"] is None
        assert report["actual"]["ready"]["time"] == manager.control.ready.time
        assert all(entries == [] for entries in calls.values())
        print("Isolated Shadow service trace:", json.dumps(calls))
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_stop()
