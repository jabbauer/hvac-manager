"""Whole-day replay, isolated generated weather and known equipment responses."""

import json
from datetime import UTC, datetime, timedelta
from math import exp, sin

import pytest

from custom_components.hvac_manager import thermal_lab as lab
from custom_components.hvac_manager.model import humidity_ratio, relative_humidity

START = datetime(2030, 7, 1, 5, tzinfo=UTC)
STEP = timedelta(minutes=15)
CUTS = [(START + timedelta(days=d)).isoformat() for d in (6, 8)]


def generated():
    rows = []
    for i in range(960):
        j = i % 12
        if j in (4, 6, 8, 10):
            continue
        t = START + STEP * i
        m = {5: "small", 7: "large", 9: "cool", 11: "fan"}.get(j, "idle")
        air = 73 + sin(i / 3)
        if i == 0 or j >= 5:
            mass = air
        outdoor = 82 + 15 * sin(i / 17)
        wind = 5 + 3 * sin(i / 7)
        hot = max(0, outdoor - 80)
        offset = {"small": 4, "large": 6, "cool": -5 + 0.04 * hot}.get(m, 0)
        final = air + 0.25 * (
            0.15
            + 0.05 * (outdoor - air)
            + 0.22 * (mass - air)
            + 0.003 * wind * (outdoor - air)
            + offset
        )
        mass += (1 - exp(-0.25 / 3)) * (air - mass)
        water = humidity_ratio(air, 52)
        delta = (
            0.08 * (humidity_ratio(outdoor, 55) - water)
            - 0.001 * (m == "cool")
            + 0.0003 * (m == "fan")
        )
        r = dict(
            start=t.isoformat(),
            end=(t + STEP).isoformat(),
            mode=m,
            air=air,
            final=final,
            outside=outdoor,
            wind=wind,
            continuous=True,
            closed=True,
            rh=52,
            outside_rh=55,
            final_rh=relative_humidity(final, water + 0.25 * delta),
            lag_solar=i % 40,
            solar_source="weatherflow",
            lag_solar_available=(t - STEP).isoformat(),
            co2=800 + 100 * sin(i / 5),
            pm=i % 9,
            pm_available=t.isoformat(),
            co2_available=t.isoformat(),
        )
        if m in ("small", "large", "cool"):
            r.update(
                call_start=(t - STEP).isoformat(),
                call_end=r["end"],
                stage_since=(t - STEP).isoformat(),
                stage_quality="Ecobee stage 1" if m == "small" else "Ecobee stage 2",
            )
        if m == "cool":
            r.update(kw=3 + 0.02 * hot, power_source="compressor_meter")
        rows.append(r)
    return rows


def test_separate_responses_and_matched_evaluation():
    result = lab.evaluate(generated(), CUTS)
    json.dumps(result, allow_nan=False)
    assert result["mass_hours"] == 3
    assert result["envelopes"]["base"] == pytest.approx(
        dict(intercept=0.15, outdoor=0.05, slow=0.22, wind_loss=0.003)
    )
    assert result["offsets"]["small"]["fixed"] == pytest.approx(4)
    assert result["offsets"]["large"]["fixed"] == pytest.approx(6)
    assert result["offsets"]["cool"]["bounded"] == pytest.approx([-5, 0.04])
    assert result["power"]["bounded"] == pytest.approx([3, 0.02])
    assert result["power"]["comparison"]["repeat_improvement"]
    assert result["moisture"]["fan"] == pytest.approx(0.0003)
    assert result["moisture"]["exchange"] == pytest.approx(0.08)
    assert result["moisture"]["removal"] == pytest.approx(-0.001)
    assert result["moisture"]["comparison"]["scores"]["candidate"]["all"]["mae"] < 1e-8
    for s in result["comparisons"].values():
        assert len({v["all"]["count"] for v in s["scores"].values()}) == 1
    assert result["comparisons"]["capacity"]["scores"]["candidate"]["all"]["p95"] < 1e-7
    assert "call_30_to_60" in result["comparisons"]["base"]["scores"]["candidate"]


def test_future_outcomes_and_unknown_inputs_do_not_leak():
    rows = generated()
    original = lab.evaluate(rows, CUTS)
    for r in rows:
        if r["start"] >= CUTS[0]:
            r.update(
                final=r["final"] + 3,
                kw=10,
                final_rh=80,
                co2_available=r["end"],
                solar_source="other",
            )
    changed = lab.evaluate(rows, CUTS)
    for k in ("mass_hours", "envelopes", "offsets", "existing_fit"):
        assert original[k] == changed[k]
    assert changed["moisture"]["removal"] == original["moisture"]["removal"]
    assert changed["power"]["bounded"] == original["power"]["bounded"]
    assert not {"air_quality", "solar"} & changed["comparisons"].keys()
    assert not changed["comparisons"]["base"]["repeat_improvement"]


def test_call_crossing_midnight_warmup_and_unconfirmed_stages():
    heat = next(r for r in generated() if r["mode"] == "small")
    assert lab.prepare([heat], CUTS)
    for updates in (
        {"continuous": False},
        {"closed": None},
        {"stage_quality": "Ecobee reporting"},
        {"stage_since": heat["start"]},
        {"stage_quality": "Ecobee stage 2"},
    ):
        assert not lab.prepare([{**heat, **updates}], CUTS)
    t = lab.utc(CUTS[0])
    call = dict(
        heat,
        call_start=(t - 2 * STEP).isoformat(),
        stage_since=(t - 2 * STEP).isoformat(),
        call_end=(t + STEP).isoformat(),
    )
    pair = [
        dict(call, start=(t - STEP).isoformat(), end=t.isoformat()),
        dict(call, start=t.isoformat(), end=(t + STEP).isoformat()),
    ]
    assert not lab.prepare(pair, CUTS)
    with pytest.raises(ValueError):
        lab.prepare([heat, heat], CUTS)
    with pytest.raises(ValueError):
        lab.prepare([], ["2030-07-07T00:00:00Z", CUTS[1]])


def test_sparse_power_moisture_and_stage_evidence():
    rows = generated()
    for r in rows:
        r.update(power_source="whole_home", stage_quality="unverified", outside_rh=None)
    assert lab.evaluate(rows[:4], CUTS)["status"] == "insufficient_idle_evidence"
    result = lab.evaluate(rows, CUTS, 3.1)
    assert result["power"] == {"fixed_kw": 3.1, "source": "assumed"}
    assert result["moisture"] is None
    assert result["offsets"]["small"] is result["offsets"]["large"] is None
    assert lab.power([], [], None) is None


def test_robust_fit_resists_one_abnormal_gain():
    assert lab.robust([[1]] * 31, [3] * 30 + [999])[0] == pytest.approx(3, abs=1e-5)
    assert lab.robust([[1, 1]] * 20, [1] * 20) is None
