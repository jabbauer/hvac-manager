"""Synthetic cases for observation, privacy, HA subscriptions, and Recorder replay."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
)
from test_scheduled_recovery import cold_return

from custom_components.hvac_manager.api import return_learning, view
from custom_components.hvac_manager.const import DEFAULTS, DOMAIN
from custom_components.hvac_manager.coordinator import Manager
from custom_components.hvac_manager.presence import Presence
from custom_components.hvac_manager.return_learning import (
    Pending,
    Report,
    ResidentObservation,
    ReturnHistory,
    episode,
    replay_episodes,
)
from custom_components.hvac_manager.return_learning_ha import ReturnLearning
from custom_components.hvac_manager.supervisor import Conditions
from custom_components.hvac_manager.types import ControlState, Hold

BASE = datetime(2026, 11, 2, 13, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
RESIDENT = "person.synthetic_a"
OTHER = "person.synthetic_b"
PHONE = "device_tracker.synthetic_a"
SECOND = "device_tracker.synthetic_b"
TABLET = "device_tracker.synthetic_tablet"
GUEST = "input_boolean.synthetic_guest"
ZONE = "zone.synthetic_work"
WORK = "Synthetic place"
PRESENCE = {
    "mode": "phones",
    "people": [RESIDENT, OTHER],
    "exclusions": {RESIDENT: [TABLET]},
    "guests": GUEST,
    "tracker_age_minutes": 180,
}
LEARNING = {"enabled": True, "people": [RESIDENT, OTHER], "work_zones": [ZONE]}
OBSERVE = {"mode": "observe", "people": [RESIDENT, OTHER], "work_zones": [ZONE]}


def observe(start=BASE):
    model = ResidentObservation("resident", 1, start, 180 * MINUTE)

    def update(minute, state, stamp=None, entry=False):
        now = start + minute * MINUTE
        return model.update(
            now,
            {
                "phone": Report(
                    state, start + (minute if stamp is None else stamp) * MINUTE
                )
            },
            work_entry="phone" if entry else None,
        )

    return model, update


def leave(update, work=False):
    update(0, "home")
    update(5, "home", 0)
    update(10, "work" if work else "away", entry=work)
    update(25, "work" if work else "away", 10)


@pytest.mark.parametrize(
    ("minute", "middle", "second_stamp", "expected"),
    [
        (490, "work", None, None),
        (490, "away", None, "tracker_report_stale"),
        (731, "work", None, "work_exception_expired"),
        (731, "work", 670, "work_exception_expired"),
    ],
)
def test_freshness_and_stationary_work(minute, middle, second_stamp, expected):
    model, update = observe()
    leave(update, work=middle == "work")
    if second_stamp:
        update(second_stamp, middle)
        assert model.work_expiry["phone"] == BASE + 730 * MINUTE
    row = update(minute, "home")
    if expected:
        assert row.quality == "rejected" and row.reason == expected
        assert update(minute + 5, "home", minute) is None
    else:
        assert row is None
        row = update(minute + 5, "home", minute)
        assert row.quality == "verified"
        assert row.departure == BASE + 10 * MINUTE
        assert row.arrival == BASE + minute * MINUTE
        assert row.known == BASE + (minute + 5) * MINUTE
    assert model.pending is None


def test_exit_lost_availability_and_startup_in_work():
    model, update = observe()
    update(0, "work", -30)
    update(5, "work")
    assert model.pending is None and not model.work_expiry
    leave_model, update = observe()
    leave(update, work=True)
    update(300, "work", 10)
    assert leave_model.evidence.reason == "unchanged_at_work"
    update(380, "away")
    assert not leave_model.work_expiry
    assert update(381, "missing").reason == "tracker_unavailable"
    assert update(400, "home") is None
    assert update(410, "home") is None


def test_brief_gps_bounce_same_day_second_departure_and_deduplication():
    model, update = observe()
    leave(update)
    assert update(60, "home") is None
    rejected = update(62, "away")
    assert rejected.reason == "brief_home" and rejected.quality == "rejected"
    assert update(80, "away") is None
    update(100, "home")
    update(105, "home", 100)
    rows = ReturnHistory([rejected])
    for departure, arrival in ((110, 140), (155, 200)):
        update(departure, "away")
        update(departure + 15, "away", departure)
        update(arrival, "home")
        row = update(arrival + 5, "home", arrival)
        assert rows.add(row)
        assert not rows.add(row)
        assert update(arrival + 5, "home", arrival) is None
    assert [row.quality for row in rows.episodes[model.resident]] == [
        "rejected",
        "verified",
        "verified",
    ]


@pytest.mark.parametrize(
    ("start", "expected_leave", "expected_return"),
    [
        (datetime(2026, 3, 8, 7, 35, tzinfo=UTC), "01:45 -0600", "03:15 -0500"),
        (datetime(2026, 11, 1, 6, 35, tzinfo=UTC), "01:45 -0500", "01:15 -0600"),
    ],
)
def test_dst_reports_keep_utc_order_and_chicago_weekday(
    start, expected_leave, expected_return
):
    from custom_components.hvac_manager.const import CHICAGO

    _, update = observe(start)
    leave(update)
    update(40, "home")
    result = update(45, "home", 40)
    assert result.departure.astimezone(CHICAGO).strftime("%H:%M %z") == expected_leave
    assert result.arrival.astimezone(CHICAGO).strftime("%H:%M %z") == expected_return
    assert result.weekday == 6 and result.arrival - result.departure == 30 * MINUTE


def test_provisional_replay_respects_unknown_and_live_overlap_and_retention():
    def at(minute):
        return BASE + minute * MINUTE

    rows = list(
        replay_episodes(
            "resident",
            1,
            {
                PHONE: [
                    (at(t), s)
                    for t, s in (
                        (0, "home"),
                        (10, "away"),
                        (30, "home"),
                        (32, "away"),
                        (75, "missing"),
                        (90, "home"),
                        (100, "away"),
                        (140, "home"),
                        (160, "away"),
                        (200, "missing"),
                        (210, "home"),
                    )
                ],
            },
            at(300),
        )
    )
    assert [row.departure for row in rows] == [at(100)]
    assert rows[0].quality == "provisional" and rows[0].known == at(300)
    history = ReturnHistory(rows)
    actual = episode("resident", 1, at(101), at(139), at(145), "verified")
    assert history.add(actual)
    assert not history.add(rows[0])
    assert history.episodes["resident"] == [actual]
    for minute in range(550):
        history.add(
            episode(
                "resident",
                1,
                at(400 + minute),
                None,
                at(401 + minute),
                "rejected",
                "tracker_unavailable",
            )
        )
    assert len(history.episodes["resident"]) == 500
    history.prune(BASE + timedelta(days=181))
    assert history.episodes == {}


def set_at(hass, minute, entity, state, **attrs):
    # Set the HA State's report and change timestamps without waiting in real time.
    when = BASE + minute * MINUTE
    hass.states.async_set_internal(
        entity, state, attrs, False, None, None, when.timestamp()
    )


async def set_home_fixture(hass):
    set_at(hass, -10, RESIDENT, "home", device_trackers=[PHONE, TABLET, PHONE])
    set_at(hass, -10, OTHER, "home", device_trackers=[SECOND])
    set_at(hass, -10, GUEST, "off")
    set_at(hass, -10, ZONE, "0", friendly_name=WORK)
    set_at(hass, -10, TABLET, "home")
    set_at(hass, -10, PHONE, "home", latitude=1.25)
    set_at(hass, -10, SECOND, "home")
    await hass.async_block_till_done()


async def set_report(hass, minute, entity, state, **attrs):
    set_at(hass, minute, entity, state, **attrs)
    await hass.async_block_till_done()


async def test_ha_safe_subscription_independent_returns_guest_and_source_change(hass):
    await set_home_fixture(hass)
    learning = ReturnLearning(hass, "r1_subscriptions", LEARNING, PRESENCE)
    await learning.start(BASE)
    learning.refresh(BASE)
    await set_report(hass, 0, PHONE, "home", latitude=1.25)
    await set_report(hass, 0, SECOND, "home")
    learning.refresh(BASE + 5 * MINUTE)
    # A person update can be dispatched ahead of the linked tracker update.
    set_at(hass, 10, RESIDENT, WORK, device_trackers=[PHONE, TABLET, PHONE])
    set_at(hass, 10, PHONE, WORK, latitude=2.5)
    await hass.async_block_till_done()
    await set_report(hass, 20, SECOND, "not_home")
    learning.refresh(BASE + 35 * MINUTE)
    await set_report(hass, 80, GUEST, "on")
    await set_report(hass, 85, SECOND, "home")
    learning.refresh(BASE + 90 * MINUTE)
    learning.refresh(BASE + 200 * MINUTE)
    a, b = (learning.resident_keys[person] for person in [RESIDENT, OTHER])
    assert learning.observers[a].evidence.reason == "unchanged_at_work"
    assert learning.history.episodes[b][0].arrival == BASE + 85 * MINUTE
    assert a not in learning.history.episodes
    household = Presence(PRESENCE)
    assert TABLET not in learning.entities
    await set_report(hass, 201, SECOND, "not_home")
    await set_report(hass, 201, GUEST, "off")
    # The work exception cannot count as a vacancy report, even as collection continues.
    household.update(hass.states, BASE + 202 * MINUTE)
    assert household.decision.state == "uncertain"
    await set_report(hass, 490, PHONE, "home", latitude=1.25)
    learning.refresh(BASE + 495 * MINUTE)
    assert learning.history.episodes[a][0].arrival == BASE + 490 * MINUTE
    assert len(learning.history.episodes[a]) == 1
    # Residence links can change during collection and are rebound without stale evidence.
    await set_report(hass, 500, RESIDENT, "home", device_trackers=[SECOND, TABLET])
    assert PHONE not in learning.entities
    assert learning.observers[a].generation == 2
    assert learning.observers[b].evidence.reason == "shared_tracker"
    assert learning.summary()["residents"][0]["eligible"] == 0
    payload = json.dumps(learning.payload())
    for excluded in (PHONE, SECOND, RESIDENT, WORK, "latitude", GUEST):
        assert excluded not in payload
    learning.close(BASE + 510 * MINUTE)
    await learning.save()


async def test_ha_store_restart_forget_reset_and_default_off(hass):
    await set_home_fixture(hass)
    off = ReturnLearning(hass, "r1_default", {}, PRESENCE)
    await off.start(BASE)
    off.refresh(BASE)
    assert not off.entities and not off.seed
    first = ReturnLearning(hass, "r1_restart", LEARNING, PRESENCE)
    await first.start(BASE)
    first.refresh(BASE)
    await set_report(hass, 0, PHONE, "home")
    first.refresh(BASE + 5 * MINUTE)
    await set_report(hass, 10, PHONE, "not_home")
    first.refresh(BASE + 25 * MINUTE)
    await first.save()
    key = first.resident_keys[RESIDENT]
    assert first.payload()["pending"][0][0] == key
    first.unsubscribe()  # Simulate an interruption without a clean shutdown.
    second = ReturnLearning(hass, "r1_restart", LEARNING, PRESENCE)
    await second.start(BASE + 30 * MINUTE)
    second.refresh(BASE + 30 * MINUTE)
    assert second.history.episodes[key][0].reason == "restart"
    assert second.observers[key].pending is None
    assert second.observers[key].evidence.reason == "awaiting_fresh_report"
    await set_report(hass, 45, PHONE, "home")
    second.refresh(BASE + 50 * MINUTE)
    assert [row.quality for row in second.history.episodes[key]] == ["rejected"]
    await second.forget(BASE + 50 * MINUTE, key)
    assert key not in second.history.episodes
    assert key not in json.dumps(await second.store.async_load())
    await second.forget(BASE + 50 * MINUTE)
    assert not second.metadata and second.seed is None
    second.close(BASE + 50 * MINUTE)


async def test_recorder_explicit_once_and_queries_only_sanitized_changes(hass):
    await set_home_fixture(hass)
    learning = ReturnLearning(hass, "r1_replay", LEARNING, PRESENCE)
    await learning.start(BASE)
    learning.refresh(BASE)
    hass.config.components.add("recorder")
    historical = [
        SimpleNamespace(state=state, last_changed=BASE + minute * MINUTE)
        for minute, state in [(-200, "home"), (-150, WORK), (-60, "home")]
    ]

    async def executor(callback, *args):
        return callback(*args)

    instance = SimpleNamespace(async_add_executor_job=executor)
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
        patch(
            "homeassistant.components.recorder.is_entity_recorded", return_value=True
        ),
        patch(
            "homeassistant.components.recorder.history.state_changes_during_period",
            side_effect=lambda *args, **kwargs: {args[3]: historical},
        ) as query,
    ):
        await learning.replay(BASE)
        assert {call.args[3] for call in query.call_args_list} == {PHONE, SECOND}
        assert all(
            call.kwargs["no_attributes"] and not call.kwargs["include_start_time_state"]
            for call in query.call_args_list
        )
        with pytest.raises(HomeAssistantError, match="already requested"):
            await learning.replay(BASE)
        await learning.forget(BASE)
        assert WORK not in json.dumps(learning.payload())
        assert learning.replayed
    learning.close(BASE)


async def test_learning_options_and_api_maintain_control_isolation(
    hass, enable_custom_integrations, monkeypatch
):
    monkeypatch.setattr(Manager, "refresh_weather", AsyncMock())
    monkeypatch.setattr(Manager, "schedule_gas", Mock())
    monkeypatch.setattr(Manager, "schedule_realtime", Mock())
    hass.states.async_set(
        DEFAULTS["thermostat"], "heat", {"hvac_modes": ["heat", "off"]}
    )
    entry = MockConfigEntry(
        domain=DOMAIN, data=DEFAULTS, options={"presence": PRESENCE}
    )
    entry.add_to_hass(hass)
    with patch(
        "homeassistant.components.http.HomeAssistantHTTP.start", new_callable=AsyncMock
    ):
        assert await async_setup_component(hass, DOMAIN, {})
    if entry.state != ConfigEntryState.LOADED:
        assert await hass.config_entries.async_setup(entry.entry_id)
    assert not entry.runtime_data.return_learning.people
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "return_learning"}
    )
    assert result["step_id"] == "return_learning"
    invalid = await hass.config_entries.options.async_configure(
        result["flow_id"], {**OBSERVE, "people": ["person.unselected"]}
    )
    assert invalid["errors"] == {"people": "return_learning_people_required"}
    before = view(entry.runtime_data)
    commands = {
        name: async_mock_service(hass, "climate", name)
        for name in ("set_temperature", "set_hvac_mode", "set_fan_mode", "turn_off")
    }

    async def demands(manager):
        original = {
            field: getattr(manager, field)
            for field in ("settings", "control", "conditions", "snapshot", "plan")
        }
        with (
            patch.object(manager, "save_control", AsyncMock()),
            patch.object(manager, "save_learning", AsyncMock()),
            patch.object(manager.actuator, "evaluate", AsyncMock()) as evaluate,
        ):
            try:
                manager.settings = {
                    **manager.settings,
                    "ownership_verified": True,
                    "peak_verified": True,
                }
                manager.control = ControlState(mode="automatic", intended_mode="heat")
                manager.conditions, manager.plan = Conditions(), None
                snap = cold_return()
                for row in (
                    snap,
                    replace(snap, indoor=64),
                    replace(snap, hold=Hold(68, snap.ready.time, "heat")),
                ):
                    manager.snapshot = row
                    manager.control.hold = row.hold
                    manager.evaluate_again = True
                    await manager.evaluate()
                return [call.args[1] for call in evaluate.await_args_list]
            finally:
                for field, value in original.items():
                    setattr(manager, field, value)

    control_demands = await demands(entry.runtime_data)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], OBSERVE
    )
    assert result["data"]["return_learning"] == {
        **OBSERVE,
        "enabled": True,
        "approvals": {},
        "approval_bindings": {},
    }
    await hass.async_block_till_done()
    assert entry.runtime_data.return_learning.people == (RESIDENT, OTHER)
    assert all(not calls for calls in commands.values())
    after = view(entry.runtime_data)
    for field in ("mode", "presence"):
        assert before[field] == after[field]
    for field in ("status", "deadline", "result", "away_target", "occupied_target"):
        assert before["shadow_recovery"].get(field) == after["shadow_recovery"].get(
            field
        )
    assert any(demand is not None for demand in control_demands)
    assert control_demands == await demands(entry.runtime_data)
    connection = Mock()
    connection.user.is_admin = False
    msg = {"id": 42, "entry_id": entry.entry_id, "action": "status"}
    with pytest.raises(Unauthorized):
        return_learning(hass, connection, msg)
    connection.user.is_admin = True
    return_learning(hass, connection, msg)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert connection.send_result.call_args.args[1]["enabled"]

    manager = entry.runtime_data
    assert manager.return_learning.mode == "observe"
    assert "return_learning" not in view(manager)
    hass.states.async_set(RESIDENT, "not_home", {"device_trackers": [PHONE]})
    hass.states.async_set(OTHER, "not_home", {"device_trackers": [SECOND]})
    await hass.async_block_till_done()
    learning = manager.return_learning
    key = learning.resident_keys[RESIDENT]
    other_key = learning.resident_keys[OTHER]
    observer = learning.observers[key]
    now = datetime.now(UTC)
    observer.pending = Pending(now - 30 * MINUTE, now - 15 * MINUTE)
    pending = observer.pending
    other_trial = {"other": "ongoing"}

    async def request(action, **kwargs):
        connection.reset_mock()
        payload = {**msg, "action": action, **kwargs}
        return_learning(hass, connection, payload)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert not connection.async_handle_exception.called
        assert entry.runtime_data is manager
        return connection.send_result.call_args.args[1]

    assert (await request("mode", mode="suggest"))["mode"] == "suggest"
    assert observer.pending is pending
    summary = {
        "eligible": True,
        "reason": None,
        "samples": 9,
        "coverage": 0.89,
        "loss": 5,
        "baseline_loss": 12,
    }
    monkeypatch.setattr(
        manager.return_validation, "summary", Mock(return_value=summary)
    )
    weekday = "mon"
    await request("approve", resident=key, weekday=weekday)
    assert learning.approved(RESIDENT, weekday)
    assert observer.pending is pending
    assert entry.options["return_learning"]["approvals"] == {RESIDENT: [weekday]}
    assert entry.options["return_learning"]["approval_bindings"][
        RESIDENT
    ] == learning.binding(RESIDENT)
    old_binding = learning.binding(RESIDENT)
    learning.metadata[learning.fingerprint("resident", RESIDENT)]["generation"] += 1
    assert learning.binding(RESIDENT) != old_binding
    assert not learning.approved(RESIDENT, weekday)
    learning.metadata[learning.fingerprint("resident", RESIDENT)]["generation"] -= 1
    manager.return_validation.open[other_key] = other_trial
    await request("ignore", resident=key, weekday=weekday)
    assert not learning.approved(RESIDENT, weekday)
    assert observer.pending is pending
    assert manager.return_validation.open[other_key] is other_trial
    learning.validation[key] = [{"departure": now.isoformat(), "sample": 1}]
    assert (await request("outcomes", resident=key))["outcomes"][0]["sample"] == 1
    await request("forget", resident=key)
    assert key not in learning.validation and key not in learning.observers
    assert manager.return_validation.open[other_key] is other_trial
    assert (await request("pause"))["mode"] == "off"
    assert not learning.people and not learning.entities
    assert (await request("reset"))["residents"] == []
    assert all(not calls for calls in commands.values())


@pytest.mark.parametrize("scope,other_hours", [([RESIDENT], 12), ([], 13)])
async def test_work_hours_resident_scope(hass, scope, other_hours):
    await set_home_fixture(hass)
    settings = {**LEARNING, "work_hours": 13, "work_hours_people": scope}
    learning = ReturnLearning(hass, "work_scope", settings, PRESENCE)
    await learning.start(BASE)
    try:
        learning.refresh(BASE)
        for person, hours in ((RESIDENT, 13), (OTHER, other_hours)):
            observer = learning.observers[learning.resident_keys[person]]
            assert observer.work_limit == hours * 60 * MINUTE
    finally:
        learning.close(BASE)


async def test_primary_does_not_lose_departure_to_unknown_watch(hass):
    await set_home_fixture(hass)
    await set_report(hass, -1, TABLET, "unknown")
    cfg = {**PRESENCE, "exclusions": {}, "primary_trackers": {RESIDENT: PHONE}}
    learning = ReturnLearning(hass, "primary_test", LEARNING, cfg)
    await learning.start(BASE)
    try:
        learning.refresh(BASE)
        await set_report(hass, 0, PHONE, "home", latitude=1.25)
        learning.refresh(BASE + 5 * MINUTE)
        await set_report(hass, 10, PHONE, "not_home")
        learning.refresh(BASE + 26 * MINUTE)
        assert learning.sources[RESIDENT] == (PHONE,)
        key = learning.resident_keys[RESIDENT]
        assert learning.observers[key].evidence.reason == "fresh_away"
        await set_report(hass, 45, PHONE, "home")
        learning.refresh(BASE + 51 * MINUTE)
        assert learning.history.episodes[key][0].arrival == BASE + 45 * MINUTE
    finally:
        learning.close(BASE + 52 * MINUTE)
