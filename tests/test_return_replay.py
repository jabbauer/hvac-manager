from dataclasses import replace
from datetime import timedelta

from test_scheduled_recovery import (
    BOUNDS,
    GAS,
    MODEL,
    NOW,
    OCCUPIED,
    SETTINGS,
    cold_return,
)

from custom_components.hvac_manager.inputs import HOUR, MINUTE
from custom_components.hvac_manager.return_replay import (
    Trial,
    outcome,
    paired_thermal,
    summarize,
)


def test_reprice_only_after_optimization():
    trial = Trial(cold_return(), MODEL, SETTINGS, GAS, BOUNDS, OCCUPIED, 71, NOW)

    def run(rates, t=trial, **kwargs):
        return paired_thermal(
            t, NOW + 2 * HOUR, NOW + 1.5 * HOUR, NOW + 1.8 * HOUR, rates, **kwargs
        )

    prices = {NOW + i * HOUR: -0.07 for i in range(36)}
    low = run(prices)
    high = run(dict.fromkeys(prices, 0.42))
    missing = run({})
    assert low["reason"] is high["reason"] is None
    assert missing["reason"] == "missing_settlement"
    for k in ("policy", "fixed", "occupied"):
        assert low[k]["cost"] < high[k]["cost"]
        assert {**low[k], "cost": None} == {**high[k], "cost": None} == missing[k]
        assert max(map(abs, low[k]["terminal"])) <= 0.25
    assert (
        run(prices, replace(trial, captured=NOW + MINUTE))["reason"]
        == "invalid_vintage"
    )
    assert run(prices, budget=0)["reason"] == "timeout"
    assert trial.snapshot == cold_return()


def pairs():
    for i in range(6):
        dep = NOW + timedelta(weeks=i)
        yield outcome(
            dep,
            dep + 15 * MINUTE,
            dep + 8 * HOUR,
            dep + 9 * HOUR,
            dep + 7 * HOUR,
            dep + 8 * HOUR,
            thermal={
                "fixed": {"minutes": 0, "cost": 0.3},
                "policy": {"minutes": 0, "cost": 0.2},
            },
        )


def test_prospective_gate_counts_dates_and_discomfort():
    rows = list(pairs())
    assert summarize(rows)["economic"]
    assert not summarize(rows[:5] + rows[:1])["eligible"]
    rows[0]["thermal"]["policy"]["minutes"] = 1
    assert summarize(rows)["reason"] == "arrival_discomfort"
    rows[0]["thermal"] = None
    assert summarize(rows)["reason"] == "thermal_evidence_missing"
    rows = list(pairs())
    rows[0]["thermal"]["policy"]["cost"] = 2
    assert not summarize(rows)["economic"]
    for row in rows[:2]:
        row["forecast"] = None
        row["policy"] = row["baseline"]
    assert summarize(rows)["reason"] == "low_coverage"


def test_score_abstention_and_never_delay():
    fixed = NOW + 2 * HOUR
    for predicted in (None, NOW + 4 * HOUR):
        row = outcome(NOW, NOW + 15 * MINUTE, NOW + 3 * HOUR, fixed, None, predicted)
        assert row["policy"] == row["baseline"] == {"late": 0, "error": 60, "loss": 60}
    assert row["forecast"]["loss"] == 180
