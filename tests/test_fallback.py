from dataclasses import replace

from custom_components.hvac_manager.const import POLICY
from custom_components.hvac_manager.inputs import MINUTE, timestamp
from custom_components.hvac_manager.supervisor import Conditions, supervise
from custom_components.hvac_manager.types import (
    ControlState,
    Demand,
    Plan,
    PlanStep,
    Snapshot,
    Thermostat,
)


def test_t13_degraded_inputs_stale_plan_and_no_writes():
    now = timestamp("2026-11-01T19:00:00+00:00")
    actual = Thermostat("heat", "idle", 70, modes=("off", "heat", "cool"))
    snapshot = Snapshot(
        now, 2, actual, 67, None, None, None, (None, False), intended_mode="heat"
    )
    plan = Plan(
        1,
        now,
        now + 5 * MINUTE,
        (PlanStep(now, now + 5 * MINUTE, Demand("heat", 73), 73, None),),
    )
    ctl = ControlState(mode="automatic", intended_mode="heat")
    settings = dict(POLICY, ownership_verified=True)
    assert (
        supervise(snapshot, ctl, Conditions(), settings, (67, 84), plan)[1].target == 68
    )
    assert (
        supervise(
            replace(snapshot, indoor=None), ctl, Conditions(), settings, (67, 84), plan
        )[1]
        is None
    )
    for mode in ("disabled", "shadow"):
        ctl.mode = mode
        assert (
            supervise(snapshot, ctl, Conditions(), settings, (67, 84), plan)[1] is None
        )
