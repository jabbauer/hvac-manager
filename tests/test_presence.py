from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.hvac_manager.config_flow import HVACOptions
from custom_components.hvac_manager.presence import (
    Presence,
    ReturnPolicy,
    civil_occurrence,
)
from custom_components.hvac_manager.storage import control_from
from custom_components.hvac_manager.types import ControlState, Ready

NOW = datetime(2026, 12, 13, 20, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def report(state, *, minutes_ago=0, **attributes):
    return SimpleNamespace(
        state=state, attributes=attributes, last_reported=NOW - minutes_ago * MINUTE
    )


def test_excluded_tablet_cannot_hold_person_home_or_trigger_arrival():
    presence = Presence(
        {
            "mode": "phones",
            "people": ["person.resident"],
            "exclusions": {"person.resident": ["device_tracker.tablet"]},
        }
    )
    states = {
        "person.resident": report(
            "home",
            source="device_tracker.tablet",
            device_trackers=["device_tracker.tablet", "device_tracker.phone"],
        ),
        "person.other": report("home"),
        "device_tracker.tablet": report("home"),
        "device_tracker.phone": report("not_home"),
    }
    assert presence.entities(states) == ("person.resident", "device_tracker.phone")
    presence.update(states, NOW)
    assert presence.decision.state == "uncertain"
    presence.update(states, NOW + 15 * MINUTE)
    assert presence.decision.state == "away"
    states["device_tracker.phone"] = report("home")
    presence.update(states, NOW + 16 * MINUTE)
    assert presence.decision.state == "occupied"


def test_phone_only_uses_unfiltered_person_and_requires_usable_away_evidence():
    presence = Presence(
        {
            "mode": "phones",
            "people": ["person.resident"],
            "tracker_age_minutes": 30,
        }
    )
    states = {
        "person.resident": report("home"),
    }
    presence.update(states, NOW)
    assert presence.decision.state == "occupied"
    states["person.resident"] = report("work", source="device_tracker.phone")
    assert presence.entities(states) == ("person.resident", "device_tracker.phone")
    states["device_tracker.phone"] = report("work", minutes_ago=31)
    presence.update(states, NOW)
    assert presence.decision.state == "uncertain"
    states["device_tracker.phone"] = report("work")
    presence.update(states, NOW)
    presence.update(states, NOW + 15 * MINUTE)
    assert presence.decision.state == "away"


def test_excluding_every_tracker_keeps_phone_presence_uncertain():
    presence = Presence(
        {
            "mode": "phones",
            "people": ["person.resident"],
            "exclusions": {"person.resident": ["device_tracker.tablet"]},
        }
    )
    presence.update(
        {
            "person.resident": report(
                "home", device_trackers=["device_tracker.tablet"]
            ),
            "device_tracker.tablet": report("home"),
        },
        NOW,
    )
    assert presence.decision.state == "uncertain"


def test_occupancy_only_can_confirm_away_but_silent_motion_cannot():
    presence = Presence(
        {
            "mode": "occupancy",
            "occupancy": ["binary_sensor.room"],
            "motion": ["binary_sensor.motion"],
        }
    )
    states = {"binary_sensor.motion": report("off")}
    presence.update(states, NOW)
    assert presence.decision.state == "uncertain"
    states["binary_sensor.room"] = report("off")
    presence.update(states, NOW)
    presence.update(states, NOW + 15 * MINUTE)
    assert presence.decision.state == "away"
    states["binary_sensor.motion"] = report("on")
    presence.update(states, NOW + 16 * MINUTE)
    assert presence.decision.state == "occupied"


def test_either_mode_accepts_one_source_and_respects_positive_evidence():
    presence = Presence(
        {
            "mode": "either",
            "people": ["person.resident"],
            "occupancy": ["binary_sensor.room"],
            "guests": "input_boolean.guests",
        }
    )
    states = {
        "binary_sensor.room": report("off"),
        "person.resident": report("unavailable"),
    }
    presence.update(states, NOW)
    assert presence.decision.state == "uncertain"
    states["input_boolean.guests"] = report("off")
    presence.update(states, NOW)
    presence.update(states, NOW + 15 * MINUTE)
    assert presence.decision.state == "away"
    states["person.resident"] = report("home")
    presence.update(states, NOW + 16 * MINUTE)
    assert presence.decision.state == "occupied"
    states["person.resident"] = report("not_home")
    states["binary_sensor.room"] = report("unavailable")
    presence.update(states, NOW + 17 * MINUTE)
    presence.update(states, NOW + 32 * MINUTE)
    assert presence.decision.state == "away"
    states["input_boolean.guests"] = report("on")
    presence.update(states, NOW + 33 * MINUTE)
    assert presence.decision.reason == "Guests home override"


@pytest.mark.asyncio
async def test_options_collect_exclusions_separately_for_each_person():
    class Flow(HVACOptions):
        @property
        def config_entry(self):
            return SimpleNamespace(options={"stage_source": "climate.example"})

    flow = Flow()
    flow.hass = SimpleNamespace(
        states={
            "person.a": SimpleNamespace(
                name="Resident A",
                attributes={
                    "device_trackers": [
                        "device_tracker.shared",
                        "device_tracker.a_phone",
                    ],
                },
            ),
            "person.b": SimpleNamespace(
                name="Resident B",
                attributes={
                    "device_trackers": ["device_tracker.shared"],
                },
            ),
        }
    )
    initial = await flow.async_step_presence()
    form = await flow.async_step_presence(
        initial["data_schema"]({"mode": "phones", "people": ["person.a", "person.b"]})
    )
    assert form["description_placeholders"] == {"person": "Resident A"}
    rejected = await flow.async_step_presence_devices(
        {"primary": "device_tracker.shared", "excluded": ["device_tracker.shared"]}
    )
    assert rejected["errors"] == {"primary": "invalid_primary"}
    second = await flow.async_step_presence_devices(
        form["data_schema"](
            {"primary": "device_tracker.a_phone", "excluded": ["device_tracker.shared"]}
        )
    )
    assert second["description_placeholders"] == {"person": "Resident B"}
    result = await flow.async_step_presence_devices(second["data_schema"]({}))
    assert result["data"]["stage_source"] == "climate.example"
    assert result["data"]["presence"]["primary_trackers"] == {
        "person.a": "device_tracker.a_phone"
    }
    assert result["data"]["presence"]["exclusions"] == {
        "person.a": ["device_tracker.shared"],
        "person.b": [],
    }


def test_staggered_departure_and_return_and_uncertainty_freeze():
    state = Presence(
        {
            "mode": "phones",
            "people": ["person.a", "person.b"],
            "guests": "input_boolean.guests",
            "tracker_age_minutes": 30,
        }
    )
    states = {
        "person.a": report("not_home"),
        "person.b": report("home"),
        "input_boolean.guests": report("off"),
    }
    state.update(states, NOW)
    assert state.decision.state == "occupied"
    states["person.b"] = report("not_home")
    state.update(states, NOW + 5 * MINUTE)
    state.update(states, NOW + 19 * MINUTE)
    assert state.decision.quality == "pending"
    state.update(states, NOW + 20 * MINUTE)
    assert state.decision.state == "away"
    del states["input_boolean.guests"]
    state.update(states, NOW + 21 * MINUTE)
    assert state.decision.state == "frozen"
    states["input_boolean.guests"] = report("off")
    state.update(states, NOW + 25 * MINUTE)
    assert state.decision.state == "away"
    states["person.b"] = report("unavailable")
    state.update(states, NOW + 26 * MINUTE)
    state.update(states, NOW + 31 * MINUTE)
    assert state.decision.state == "uncertain" and state.away_since is None
    states["person.a"] = report("home")
    state.update(states, NOW + 32 * MINUTE)
    assert state.decision.state == "occupied"


def test_tracker_age_expires_during_confirmation_and_restart_reconfirms():
    states = {"person.a": report("not_home", minutes_ago=17)}
    config = {"mode": "phones", "people": ["person.a"], "tracker_age_minutes": 30}
    state = Presence(config)
    state.update(states, NOW)
    state.update(states, NOW + 15 * MINUTE)
    assert state.decision.state == "uncertain" and state.away_since is None
    tolerant = Presence({**config, "tracker_age_minutes": 60})
    tolerant.update(states, NOW)
    tolerant.update(states, NOW + 15 * MINUTE)
    assert tolerant.decision.state == "away"
    restarted = Presence(config)
    restarted.update({"person.a": report("not_home")}, NOW + 16 * MINUTE)
    assert restarted.decision.quality == "pending"


@pytest.mark.parametrize(
    "day,clock,utc,adjustment",
    [
        (
            date(2032, 3, 14),
            "02:29:32",
            datetime(2032, 3, 14, 8, tzinfo=UTC),
            "Advanced",
        ),
        (
            date(2032, 11, 7),
            "01:30",
            datetime(2032, 11, 7, 6, 30, tzinfo=UTC),
            "Earlier",
        ),
    ],
)
def test_chicago_dst_occurrence_uses_one_unambiguous_utc_instant(
    day, clock, utc, adjustment
):
    instant, explanation = civil_occurrence(day, clock)
    assert instant == utc and explanation.startswith(adjustment)


def test_explicit_scheduled_and_learned_precedence_and_missed_return_roundtrip():
    config = {
        "mode": "phones",
        "people": ["person.a", "person.b"],
        "recovery_enabled": True,
        "returns": {
            "person.a": {"sun": "15:00", "mon": "00:10"},
            "person.b": {"sun": "15:15"},
        },
    }
    presence, policy = Presence(config), ReturnPolicy(config)
    ctl = ControlState()
    states = {"person.a": report("not_home"), "person.b": report("not_home")}
    presence.update(states, NOW)
    presence.update(states, NOW + 15 * MINUTE)
    explicit = Ready(71, NOW + 2 * 60 * MINUTE, "heat")
    learned = Ready(70, NOW + 50 * MINUTE, "heat")
    chosen, conflicts, missed = policy.update(
        presence, NOW + 15 * MINUTE, ctl.shadow_return, explicit, learned
    )
    assert chosen.source == "explicit" and len(conflicts) == 2 and not missed
    chosen, _, _ = policy.update(
        presence, NOW + 15 * MINUTE, ctl.shadow_return, None, learned
    )
    assert chosen.source == "scheduled" and chosen.time == NOW + 60 * MINUTE
    assert ctl.ready is None
    consumed = chosen.occurrence
    ctl = control_from(asdict(ctl))
    restarted = Presence(config)
    restarted.update(states, NOW + 60 * MINUTE)
    assert policy.update(
        restarted, NOW + 60 * MINUTE, ctl.shadow_return, None, learned
    ) == (None, (), True)
    assert consumed in ctl.shadow_return["consumed"]
    restarted.update(states, NOW + 90 * MINUTE)
    assert policy.update(
        restarted, NOW + 90 * MINUTE, ctl.shadow_return, None, learned
    ) == (None, (), False)
    assert restarted.decision.quality == "pending"
    states["person.a"] = report("home")
    restarted.update(states, NOW + 91 * MINUTE)
    chosen, _, missed = policy.update(
        restarted, NOW + 91 * MINUTE, ctl.shadow_return, None, learned
    )
    assert chosen.source == "learned" and not missed
    chosen, _, _ = policy.update(
        restarted, NOW + 91 * MINUTE, ctl.shadow_return, explicit, learned
    )
    assert chosen.source == "explicit" and ctl.ready is None
    assert policy.upcoming(restarted, NOW + 91 * MINUTE, ctl.shadow_return["consumed"])[
        0
    ].time == datetime(2026, 12, 14, 6, 10, tzinfo=UTC)


@pytest.mark.asyncio
async def test_household_return_options_keep_separate_input_and_equipment_configuration():
    class Flow(HVACOptions):
        @property
        def config_entry(self):
            return SimpleNamespace(
                data={},
                options={
                    "stage_source": "climate.example",
                    "presence": {"mode": "occupancy"},
                },
            )

    flow = Flow()
    flow.hass = SimpleNamespace(states={})
    form = await flow.async_step_recovery()
    schedule = await flow.async_step_recovery(form["data_schema"]({"enabled": True}))
    assert schedule["description_placeholders"] == {"resident": "Household"}
    saved = await flow.async_step_return_schedule({"mon": "17:30", "fri": "16:00"})
    assert saved["data"]["presence"]["returns"]["household"] == {
        "mon": "17:30:00",
        "fri": "16:00:00",
    }
    assert saved["data"]["stage_source"] == "climate.example"


def test_missed_return_reconfirms_vacancy_when_ticking_resumes_after_cooloff():
    config = {
        "mode": "occupancy",
        "occupancy": ["binary_sensor.synthetic"],
        "recovery_enabled": True,
        "returns": {"household": {"sun": "15:00"}},
    }
    state, policy = Presence(config), ReturnPolicy(config)
    states = {"binary_sensor.synthetic": report("off")}
    stored = {}
    state.update(states, NOW)
    state.update(states, NOW + 15 * MINUTE)
    deadline, _, _ = policy.update(state, NOW + 15 * MINUTE, stored, None, None)
    assert deadline.source == "scheduled"
    resumed = deadline.time + 31 * MINUTE
    state.update(states, resumed)
    assert state.decision.state == "away"
    assert policy.update(state, resumed, stored, None, None) == (None, (), False)
    assert state.decision.quality == "pending"
    assert deadline.occurrence in stored["consumed"]


@pytest.mark.parametrize(
    "interruption",
    ("input_boolean.guests", "binary_sensor.motion", "binary_sensor.room"),
)
def test_unattributed_interruption_cancels_without_consuming_household_return(
    interruption,
):
    morning = datetime(2032, 1, 5, 15, tzinfo=UTC)
    config = {
        "mode": "occupancy",
        "occupancy": ["binary_sensor.room"],
        "motion": ["binary_sensor.motion"],
        "guests": "input_boolean.guests",
        "recovery_enabled": True,
        "returns": {"household": {"mon": "17:00", "tue": "17:00"}},
    }
    presence, policy = Presence(config), ReturnPolicy(config)
    stored = {}
    picked = {}
    for minute in range(0, 45, 5):
        now = morning + minute * MINUTE
        states = {
            entity: SimpleNamespace(
                state="on" if entity == interruption and minute == 20 else "off",
                attributes={},
                last_reported=now,
            )
            for entity in (
                "binary_sensor.room",
                "binary_sensor.motion",
                "input_boolean.guests",
            )
        }
        presence.update(states, now)
        deadline, _, _ = policy.update(presence, now, stored, None, None)
        picked[minute] = deadline
        if minute == 20:
            assert presence.decision.state == "occupied" and deadline is None
    print(
        f"Household {interruption}: before {picked[15].occurrence}; after {picked[40].occurrence}; consumed {stored['consumed']}"
    )
    assert picked[15].time == datetime(2032, 1, 5, 23, tzinfo=UTC)
    assert all(picked[minute] is None for minute in (20, 25, 30, 35))
    assert picked[40] == picked[15] and not stored["consumed"]


def test_only_matching_resident_return_consumes_future_occurrence_even_with_explicit_ready():
    config = {
        "mode": "phones",
        "people": ["person.a", "person.b"],
        "recovery_enabled": True,
        "returns": {"person.a": {"sun": "17:00"}, "person.b": {"sun": "18:00"}},
    }
    policy, presence, control = ReturnPolicy(config), Presence(config), ControlState()
    states = {"person.a": report("not_home"), "person.b": report("not_home")}

    def update(minute):
        now = NOW + minute * MINUTE
        presence.update(states, now)
        return policy.update(presence, now, control.shadow_return, control.ready, None)[
            0
        ]

    update(0)
    original = update(15)
    assert original.occurrence.startswith("person.a/")
    states["person.b"] = report("home")
    assert update(20) is None
    states["person.b"] = report("not_home")
    update(25)
    again = update(40)
    print(f"Unrelated resident: before {original.occurrence}; after {again.occurrence}")
    assert again == original and not control.shadow_return["consumed"]
    control.ready = Ready(71, NOW + 5 * 60 * MINUTE, "heat")
    assert update(41).source == "explicit"
    states["person.a"] = report("home")
    assert update(42).source == "explicit"
    assert control.ready.target == 71
    control = control_from(asdict(control))
    presence = Presence(config)
    states["person.a"] = report("not_home")
    assert update(45).source == "explicit"
    control.ready = None
    assert update(60).occurrence.startswith("person.b/")
    assert original.occurrence in control.shadow_return["consumed"]


def test_primary_phone_and_secondary_home_veto():
    phone, watch = "device_tracker.phone", "device_tracker.watch"
    person = "person.resident"
    states = {
        person: report("not_home", device_trackers=[phone, watch]),
        phone: report("not_home"),
        watch: report("unknown"),
    }
    cfg = {"people": [person], "mode": "phones"}
    old = Presence(cfg)
    old.update(states, NOW)
    assert old.away_since is None
    presence = Presence({**cfg, "primary_trackers": {person: phone}})
    presence.update(states, NOW)
    presence.update(states, NOW + 15 * MINUTE)
    assert presence.decision.state == "away"
    states[watch] = report("home")
    presence.update(states, NOW + 16 * MINUTE)
    assert presence.decision.state == "occupied"
    states[watch] = report("not_home")
    for invalid in [report("unavailable"), report("not_home", minutes_ago=181)]:
        states[phone] = invalid
        presence.update(states, NOW + 17 * MINUTE)
        assert presence.away_since is None
    states[person] = report("not_home", device_trackers=[watch])
    presence.update(states, NOW + 18 * MINUTE)
    assert presence.away_since is None


def test_either_quiet_basement_with_stale_phones_and_vetoes():
    basement, room = "binary_sensor.basement", "binary_sensor.room"
    presence = Presence(
        {
            "mode": "either",
            "occupancy": [basement, room],
            "people": ["person.a", "person.b"],
        }
    )
    states = {
        basement: report("off", minutes_ago=770),
        room: report("on"),
        "person.a": report("work", minutes_ago=184),
        "person.b": report("unknown"),
    }

    def check(t, expected):
        presence.update(states, NOW + t * MINUTE)
        assert presence.decision.state == expected

    check(-1, "occupied")
    states[room] = report("off")
    check(0, "uncertain")
    assert presence.away_since == NOW
    check(14, "uncertain")
    check(15, "away")
    states[room] = report("on")
    check(16, "occupied")
    states[room] = report("off")
    check(17, "uncertain")
    states[basement] = report("unavailable")
    check(30, "uncertain")
    assert presence.away_since is None
    states[basement] = report("off", restored=True)
    check(32, "uncertain")
    assert presence.away_since is None
    states[basement] = report("off", minutes_ago=800)
    check(33, "uncertain")
    check(48, "away")
    states["person.a"] = report("home")
    check(49, "occupied")
