"""Independent Shadow validation and contact-energy boundaries."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.hvac_manager.door_replay import exchange
from custom_components.hvac_manager.inputs import (
    ECOBEE_REPORTING,
    ECOBEE_STAGE_MISMATCH,
)
from custom_components.hvac_manager.model import Model
from custom_components.hvac_manager.performance import Performance
from custom_components.hvac_manager.types import (
    Demand,
    Plan,
    PlanStep,
    Snapshot,
    Thermostat,
)

T = datetime(2026, 1, 1, 5, 45, tzinfo=UTC)
CFG = {"heat1_btuh": 52000, "heat2_btuh": 80000, "stage_source": "climate.ecobee"}


def read(second, action="idle", stage=None, door=False, temp=70):
    quality = (
        ECOBEE_REPORTING
        if action != "heating"
        else f"Ecobee stage {stage}"
        if stage
        else ECOBEE_STAGE_MISMATCH
    )
    return Snapshot(
        T + timedelta(seconds=second),
        1,
        Thermostat("heat", action, heating_stage=stage),
        temp,
        40,
        20,
        65,
        (door, False),
        quality={"Heating stage": quality},
    )


def initial(settings=CFG, heating=False):
    m = Model(thermal={"outdoor": 0, "small": 4, "large": 6})
    p = Performance({}, settings)
    s = read(0)
    p.observe(s, True)
    steps = tuple(
        PlanStep(
            T + timedelta(minutes=i - 5),
            T + timedelta(minutes=i),
            Demand("heat"),
            70,
            40,
            action="heating" if heating else "idle",
            heating_stage=1 if heating else None,
        )
        for i in range(5, 181, 5)
    )
    plan = Plan(1, T, T + timedelta(minutes=5), steps)
    p.issue(s, plan, m)
    p.issue(s, plan, m)
    m.thermal["small"] = 40
    return p


def test_signed_sensible_latent():
    winter, latent = exchange(70, 20, 40, 60, 30)
    assert winter == pytest.approx(-180, abs=1) and latent < 0
    assert exchange(70, 20, None, 60, 30, 24) == (2 * winter, None)
    summer, latent = exchange(75, 90, 50, 60, 30)
    assert 25 < summer < 31 and 70 < latent < 82
    assert exchange(70, 70, 40, 60, 5) == (0, 0)


@pytest.mark.parametrize("seconds", [3, 30, 31])
def test_door_boundary_and_single_ledger(seconds):
    p = initial()
    for t in sorted(set(range(60, 1801, 60)) | {890, 890 + seconds}):
        p.observe(read(t, door=890 <= t < 890 + seconds), True)
    assert p.summary()[0]["gap"] == 1
    assert (
        sum(r["seconds"] for r in p.history["door_days"].values() if "seconds" in r)
        == seconds
    )
    for kind in ("practical", "replay"):
        r = p.diagnostics()[kind][0]
        if seconds <= 30:
            assert r["matched"] == r["door"] == 1 and r["excluded"] == {}
        else:
            assert r["excluded"] == {"extended": 1}
    if seconds <= 30:
        assert r["adjusted"] > r["raw"] == 0
        assert r["impact"] == pytest.approx(seconds * 6 * 4 / 49400, abs=0.0001)
    assert json.loads(json.dumps(p.history)) == p.history


def test_replay_frozen_no_intermediate_temperature_leak():
    p = initial()
    for t in range(0, 1801, 60):
        p.observe(read(t, "heating", 1, temp=72 if t == 1800 else 77), True)
    assert p.diagnostics()["practical"][0]["excluded"] == {"timing": 1}
    r = p.diagnostics()["replay"][0]
    assert (
        r["active"] == r["matched"] == 1
        and r["absolute"] == 0
        and r["persistence"] == 2
    )


@pytest.mark.parametrize(
    "delay,stage,accepted",
    [(300, 1, True), (360, 1, False), (60, 2, False), (0, None, False)],
)
def test_late_cloud_stage_requires_confirmation(delay, stage, accepted):
    p = initial(heating=True)
    for t in range(60, 1801, 60):
        p.observe(read(t, "heating", stage if t >= 60 + delay else None), True)
    for key in ("replay", "practical"):
        r = p.diagnostics()[key][0]
        assert r["matched"] == r["inferred"] == int(accepted)
        if not accepted:
            assert r["excluded"] == {"stage": 1}
    assert p.summary()[0]["matched"] == 0


@pytest.mark.parametrize(
    "reason", ["mode", "contact", "sampling", "temperature", "weather", "restart"]
)
def test_diagnostics_exclusions(reason):
    p = initial()
    for t in range(60, 1801, 60):
        if t == 60 and reason == "restart":
            p = Performance(p.history, CFG)
            break
        if t <= 120 and reason == "sampling":
            continue
        s = read(
            t,
            door=None if reason == "contact" else False,
            temp=None if t == 1800 and reason == "temperature" else 70,
        )
        p.observe(s, reason != "mode", outdoor_fresh=reason != "weather")
    r = p.diagnostics()["replay"][0]
    assert r["excluded"] == {reason: 1} and r["pending"] == 0
    assert p.diagnostics()["practical"][0]["matched"] == int(reason == "weather")


@pytest.mark.parametrize(
    "duration,reason", [(60, None), (120, "energy"), (181, "timing")]
)
def test_near_zero_heat_limit(duration, reason):
    p = initial()
    for t in sorted(set(range(0, 1801, 60)) | {duration}):
        p.observe(read(t, "heating", 1) if t < duration else read(t), True)
    r = p.diagnostics()["practical"][0]
    assert r["excluded"] == ({reason: 1} if reason else {})


def test_migration_and_restore():
    p = initial()
    snapshot = p.history
    first = snapshot["score_scope"]
    p.configure({**CFG, "door_width": 24.0})
    assert p.history["score_scope"] != first
    assert p.diagnostics()["replay"][0]["excluded"] == {}
    p.configure({**CFG, "door_width": 12.0})
    assert p.history["score_scope"] == first
    assert p.diagnostics()["replay"][0]["excluded"] == {"restart": 1}
    assert p.summary()[0]["gap"] == 1


def test_door_limits_and_energy_by_horizon():
    p = initial()
    for t in range(30, 10801, 30):
        p.observe(read(t, door=t in (60, 120, 180, 240)), True)
    a, b, c = p.diagnostics()["replay"]
    assert a["excluded"] == b["excluded"] == {"extended": 1}
    assert c["door"] == 1 and c["excluded"] == {}


def test_shadow_only_and_gap_suppression():
    p = Performance({}, CFG)
    p.observe(read(0, door=True), False)
    p.observe(read(60), False)
    assert not p.diagnostics()["doors"].get("loss")
    assert not p.pending
    p = initial()
    for t in range(0, 1801, 60):
        p.observe(read(t, action="heating" if t >= 1740 else "idle"), True)
    assert p.diagnostics()["replay"][0]["excluded"] == {"stage": 1}


def test_phase_reconciliation():
    p = initial()
    for t in range(60, 1801, 60):
        heat = 60 <= t < 660
        p.observe(
            read(
                t,
                "heating" if heat else "idle",
                1 if heat else None,
                temp=70 + t / 3600,
            ),
            True,
        )
    r = p.diagnostics()["replay"][0]
    assert r["phase_count"] == 1
    assert r["phases"]["startup"]["minutes"] == 5
    assert r["phases"]["residual"]["minutes"] == 5
    assert sum(v["bias"] for v in r["phases"].values()) == pytest.approx(
        r["signed"], abs=0.003
    )
