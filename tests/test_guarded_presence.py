"""Household vacancy must account for occupants without a selected phone."""

from types import SimpleNamespace

import pytest
from test_presence import MINUTE, NOW, report
from test_recovery_coordinator import manager_state

from custom_components.hvac_manager.config_flow import HVACOptions
from custom_components.hvac_manager.presence import Presence

CONFIG = {
    "mode": "guarded",
    "people": ["person.one", "person.two"],
    "occupancy": ["binary_sensor.hall"],
    "motion": ["binary_sensor.motion"],
    "guests": "input_boolean.guests",
}


def clear():
    return {
        k: report("work" if k.startswith("person.") else "off")
        for k in Presence(CONFIG).entities({})
    }


@pytest.mark.parametrize(
    "source",
    (
        "binary_sensor.hall",
        "binary_sensor.motion",
        "input_boolean.guests",
        "person.one",
    ),
)
def test_activity_cancels_search_and_restarts_grace(source):
    manager = manager_state()
    p = manager.presence = Presence(CONFIG)
    states = clear()
    p.update(states, NOW)
    p.update(states, NOW + 15 * MINUTE)
    assert p.decision.state == "away"
    manager.update_shadow(manager.snapshot)
    cancel = manager.shadow_cancel
    assert cancel and not cancel.is_set()
    states[source] = report(
        "home" if source.startswith("person.") else "on", minutes_ago=400
    )
    p.update(states, NOW + 16 * MINUTE)
    manager.update_shadow(manager.snapshot)
    assert p.decision.state == "occupied"
    assert bool(p.residents_home) == source.startswith("person.")
    assert cancel.is_set() and manager.shadow["result"] is None
    assert manager.shadow["status"] == "occupied"
    for minute, state in ((17, "uncertain"), (31, "uncertain"), (32, "away")):
        p.update(clear(), NOW + minute * MINUTE)
        assert p.decision.state == state


@pytest.mark.parametrize("source", tuple(clear()))
def test_interruption_requires_full_reconfirmation(source):
    p = Presence(CONFIG)
    states = clear()
    p.update(states, NOW)
    p.update(states, NOW + 15 * MINUTE)
    states[source] = report("unavailable")
    p.update(states, NOW + 16 * MINUTE)
    assert p.decision.state == "frozen"
    p.update(clear(), NOW + 17 * MINUTE)
    assert p.decision.state == "uncertain"
    p.update(clear(), NOW + 32 * MINUTE)
    assert p.decision.state == "away"


def test_clear_rooms_cannot_replace_phone_evidence():
    states = clear()
    states["person.two"] = report("work", minutes_ago=200)
    for mode, expected in (("guarded", "uncertain"), ("either", "away")):
        p = Presence({**CONFIG, "mode": mode})
        p.update(states, NOW)
        p.update(states, NOW + 15 * MINUTE)
        assert p.decision.state == expected
    states["binary_sensor.hall"] = report("on")
    p = Presence(CONFIG)
    p.update(states, NOW)
    assert p.decision.reason == "Indoor occupancy detected"
    assert not p.residents_home


@pytest.mark.asyncio
async def test_guarded_options_require_both_sources():
    class Flow(HVACOptions):
        @property
        def config_entry(self):
            return SimpleNamespace(options={})

    flow = Flow()
    flow.hass = SimpleNamespace(states={})
    form = await flow.async_step_presence({"mode": "guarded"})
    assert set(form["errors"]) == {"people", "occupancy"}
    result = await flow.async_step_presence(form["data_schema"](CONFIG))
    assert result["data"]["presence"]["mode"] == "guarded"
