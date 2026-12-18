"""Exercise the learning adapter and household evaluator with the same reports."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_presence import NOW, report

from custom_components.hvac_manager.inputs import HOUR, MINUTE
from custom_components.hvac_manager.presence import Presence
from custom_components.hvac_manager.return_learning_ha import ReturnLearning


@pytest.mark.parametrize("hours,expected", [(8, 1), (13, 0)])
async def test_workday_with_indoor_activity(monkeypatch, hours, expected):
    class States(dict):
        def async_all(self, domain):
            return [self["zone.work"]]

    states = States(
        {
            "zone.work": SimpleNamespace(
                name="Office", state="1", entity_id="zone.work"
            ),
            "person.test": report(
                "home",
                device_trackers=["device_tracker.phone", "device_tracker.tablet"],
            ),
            "device_tracker.tablet": report("home"),
            "device_tracker.phone": report("home"),
            "binary_sensor.indoor": report("on"),
        }
    )
    config = {
        "mode": "guarded",
        "people": ["person.test"],
        "occupancy": ["binary_sensor.indoor"],
        "exclusions": {"person.test": ["device_tracker.tablet"]},
    }
    for state in states.values():
        state.last_updated = state.last_changed = NOW
    household = Presence(config)
    for fn in ("async_track_state_change_event", "async_track_state_report_event"):
        monkeypatch.setattr(
            "custom_components.hvac_manager.return_learning_ha." + fn, Mock()
        )
    monkeypatch.setattr(
        "custom_components.hvac_manager.return_learning_ha.return_learning_store",
        Mock(),
    )
    learning = ReturnLearning(
        SimpleNamespace(states=states),
        "demo",
        {"enabled": True, "people": ["person.test"], "work_zones": ["zone.work"]},
        config,
    )
    learning.store = Mock()
    learning.started = NOW

    def sample(offset, label=None):
        key = "device_tracker.phone"
        now = NOW + offset
        if label:
            old = states[key]
            states[key] = report(label)
            states[key].last_updated = states[key].last_changed = states[
                key
            ].last_reported = now
            learning.state_changed(
                SimpleNamespace(
                    time_fired=now,
                    data={"entity_id": key, "new_state": states[key], "old_state": old},
                )
            )
        learning.refresh(now)
        household.update(states, now)
        assert household.decision.state == "occupied"

    sample(0 * MINUTE)
    sample(5 * MINUTE)
    sample(10 * MINUTE, "not_home")
    sample(25 * MINUTE, "Office")
    sample(4 * HOUR)
    sample(hours * HOUR, "not_home")
    sample(hours * HOUR + 10 * MINUTE, "home")
    sample(hours * HOUR + 15 * MINUTE)
    key = learning.resident_keys["person.test"]
    rows = learning.history.episodes[key]
    assert len(rows) == 1
    assert sum(r.quality == "verified" for r in rows) == expected
    assert "Office" not in repr(learning.payload())
    assert "device_tracker" not in repr(learning.payload())
