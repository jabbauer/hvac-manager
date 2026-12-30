from datetime import UTC, datetime
from math import exp
from types import SimpleNamespace as NS

import pytest

from custom_components.hvac_manager.adaptive import (
    calibrate,
    cycle_fit,
    deliver,
    observe,
    profile,
    switches,
)
from custom_components.hvac_manager.model import Building, Model, advance
from custom_components.hvac_manager.planner import action_for
from custom_components.hvac_manager.types import Demand


@pytest.mark.parametrize("kind", ["tau2", "tau5", "tau8", "delay"])
def test_delivery_energy(kind):
    memory = None
    energy = 0
    for dt, duty in [(30, 1), (150, 1), (120, 0), (45, 0), (300, 0), (20000, 0)]:
        q, memory = deliver(kind, memory, duty, dt)
        energy += dt * q
    assert energy == pytest.approx(180)
    if kind == "tau5":
        assert deliver(kind, None, 1, 300)[0] == pytest.approx(exp(-1))


def test_state_and_cooling_fallback():
    s = Building(70, 70, response=("delay", None, [0, 0, 0, 6]))
    m = Model(thermal={"small": 4, "cool": -3})
    s = advance(m, s, 1 / 12, 30, None, 1)
    assert s.air == 70
    assert advance(m, s, 1 / 12, 30, None).air == 70.5
    assert advance(m, s, 1 / 12, 30, None, cooling=1).air == 69.75
    assert advance(m, s, 1 / 12, 30, None, large=1).response is None


def test_monitor_scope_gap_target_and_expiration():
    history = {}

    def add(t, action, target=70, source="a"):
        s = NS(
            now=datetime.fromtimestamp(t, UTC),
            thermostat=NS(action=action, mode="heat", target=target),
            indoor=69,
        )
        observe(history, s, {"indoor": source})

    for t in range(0, 960, 60):
        add(t, "idle")
    add(960, "heating")
    assert len(history["events"]) == 1
    add(1020, "fan", 71)
    add(1800, "heating")
    assert len(history["events"]) == 1
    add(1860, "idle", source="b")
    assert "events" not in history
    assert profile({"fit": {"at": 0, "winner": "tau5"}}, 200000) == {}
    assert calibrate([], [], 1000)["status"] == "collecting"


def test_native_precedence():
    events = [[i * 10000, "start", 1, 1200] for i in range(30)]
    assert cycle_fit(events, 290000)["start"] == 1
    samples = [
        [i * 60, 1 if i % 20 < 10 else 0, int(i % 20 < 10), 70] for i in range(2400)
    ]
    cycles = dict(start=1, stop=0)
    switches(cycles, samples, {"ecobee_thresholds": {"heat_differential": 0.5}})
    assert "switch" not in cycles
    switches(cycles, samples, {})
    assert cycles["candidate"] == 0 and cycles["reference"] > 0.4
    assert cycles["switch"]
    assert (
        action_for(
            Demand("heat", 70),
            69.9,
            "heating",
            0.5,
            {"heat_differential": 1, "stop_offset": 0.15},
        )[0]
        == "idle"
    )
