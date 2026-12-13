from dataclasses import replace
from datetime import UTC, datetime

import pytest

from custom_components.hvac_manager.inputs import HOUR, MINUTE
from custom_components.hvac_manager.stage_recovery import StageRecovery
from custom_components.hvac_manager.types import Snapshot, Thermostat

START = datetime(2026, 12, 12, 16, tzinfo=UTC)


def observation(minute, stage, *, rate=3.0, doors=(False, False)):
    return Snapshot(
        START + minute * MINUTE,
        minute,
        Thermostat("heat", "heating", heating_stage=stage),
        65 + minute * rate / 60,
        None,
        40 + minute / 10,
        None,
        doors,
    )


def test_measures_and_stores_each_verified_stage_after_warmup():
    history = {}
    recovery = StageRecovery(history)
    for minute in range(21):
        recovery.observe(observation(minute, 1))
    for minute in range(21, 41):
        recovery.observe(observation(minute, 2, rate=6.0))

    [stage_one] = history["stage_recovery"]
    assert stage_one["stage"] == 1
    assert stage_one["start"] == (START + 7 * MINUTE).timestamp()
    assert stage_one["end"] == (START + 20 * MINUTE).timestamp()
    assert stage_one["runtime_minutes"] == 13
    assert stage_one["indoor_end"] - stage_one["indoor_start"] == pytest.approx(0.65)
    assert stage_one["outdoor_mean"] == pytest.approx(41.35)
    assert stage_one["observations"] == 14
    assert stage_one["rise_per_hour"] == pytest.approx(3.0)

    recovery.finish()
    recovery.finish()
    _, stage_two = history["stage_recovery"]
    assert stage_two["stage"] == 2
    assert stage_two["runtime_minutes"] == 12
    assert stage_two["rise_per_hour"] == pytest.approx(6.0)
    # A new runtime instance summarizes the stored records after reload.
    restored = StageRecovery(history)
    stats = restored.summary(START + HOUR)
    assert stats["1"]["windows"] == 1
    assert stats["2"]["median_rise_per_hour"] == pytest.approx(6.0)
    assert restored.summary(START + 31 * 24 * HOUR) == {}


@pytest.mark.parametrize(
    "interruption",
    [
        observation(12, None),
        observation(12, 1, doors=(True, False)),
        observation(12, 1, doors=(None, False)),
        replace(observation(12, 1), indoor=None),
        replace(observation(12, 1), outdoor=None),
        None,  # No observations until minute 15.
    ],
)
def test_does_not_join_short_windows_across_interruptions(interruption):
    history = {}
    recovery = StageRecovery(history)
    for minute in range(12):
        recovery.observe(observation(minute, 1))
    if interruption is not None:
        recovery.observe(interruption)
    for minute in range(15, 30):
        recovery.observe(observation(minute, 1))
    recovery.finish()
    assert "stage_recovery" not in history
