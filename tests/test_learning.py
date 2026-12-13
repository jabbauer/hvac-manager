from dataclasses import replace

from custom_components.hvac_manager.const import POLICY
from custom_components.hvac_manager.inputs import HOUR, timestamp
from custom_components.hvac_manager.learning import Learning
from custom_components.hvac_manager.types import Hold, Snapshot, Thermostat


def test_t12_recurring_final_targets_and_undo():
    now = timestamp("2026-11-02T06:10:00-06:00")
    snap = Snapshot(
        now,
        1,
        Thermostat("heat"),
        68,
        55,
        30,
        None,
        (False, False),
        intended_mode="heat",
    )
    learn = Learning()
    for target in (68, 69, 70):
        learn.observe(
            snap, Hold(target, now + 2 * HOUR, "heat", started=now), excluded=False
        )
    learn.finish(now + 2 * HOUR, POLICY)
    assert len(learn.episodes) == 1 and learn.episodes[0]["target"] == 70
    for days, excluded, tag in (
        (1, True, "learn"),
        (2, False, "temporary"),
        (3, False, "learn"),
        (4, False, "learn"),
    ):
        start = now + days * 24 * HOUR
        actual = replace(snap, now=start)
        learn.observe(
            actual, Hold(70, start + 2 * HOUR, "heat", tag, start), excluded=excluded
        )
        learn.finish(start + 2 * HOUR, POLICY)
    assert len(learn.episodes) == 3 and learn.boundary(snap) == 68
    assert learn.ready(snap).time == now + 24 * HOUR
    assert learn.undo(learn.changes[-1]["id"])
    assert learn.boundary(snap) is None
