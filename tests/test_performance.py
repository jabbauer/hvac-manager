"""Prospective evaluation never selects a revised plan after observing a result."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.hvac_manager.performance import Performance
from custom_components.hvac_manager.types import (
    Demand,
    Plan,
    PlanStep,
    Ready,
    Snapshot,
    Thermostat,
)

T = datetime(2026, 11, 1, 6, 0, tzinfo=UTC)


def reading(minute, action="idle", temp=68, stage=None):
    return Snapshot(
        T + timedelta(minutes=minute),
        1,
        Thermostat("heat", action, heating_stage=stage),
        temp,
        40,
        34,
        60,
        (False, False),
        quality={"Heating stage": f"Ecobee stage {stage}"},
    )


def forecast(action="idle", temp=67):
    return Plan(
        1,
        T,
        T + timedelta(minutes=5),
        tuple(
            PlanStep(
                T + timedelta(minutes=i - 5),
                T + timedelta(minutes=i),
                Demand("heat"),
                temp,
                40,
                action=action,
                heating_stage=1 if action == "heating" else None,
            )
            for i in range(5, 181, 5)
        ),
    )


def test_freeze_on_issue_and_preserve_denominator_through_fall_back():
    history = {}
    scores = Performance(history)
    scores.observe(reading(0), True)
    scores.issue(reading(0), replace(forecast(), revision=0))
    assert not scores.pending
    scores.issue(reading(0), forecast())
    scores.issue(reading(0), forecast(temp=80))
    for i in range(1, 181):
        scores.observe(reading(i, temp=66.5), True)
    for row in scores.summary():
        assert row["matched"] == 1 and row["pending"] == 0
        assert row["absolute"] == row["signed"] == 0.5
        assert row["persistence"] == 1.5
    assert Performance(history).summary() == scores.summary()


@pytest.mark.parametrize(
    "actual,stage,reason",
    [
        ("heating", 1, "matched"),
        ("heating", 2, "different"),
        ("heating", None, "unverified"),
        ("idle", None, "different"),
        (None, None, "gap"),
    ],
)
def test_stage_attribution(actual, stage, reason):
    scores = Performance({})
    for i in range(31):
        snap = reading(i, actual, stage=stage)
        scores.observe(snap, True)
        if not i:
            scores.issue(snap, forecast("heating"))
    result = scores.summary()[0]
    assert result[reason] == 1
    assert result["active"] == int(reason == "matched")
    assert result["absolute"] == (1 if reason == "matched" else None)


def test_restart_discontinuity_and_mode_exit():
    history = {}
    scores = Performance(history)
    scores.observe(reading(0), True)
    scores.issue(reading(0), forecast())
    scores = Performance(history)
    scores.observe(reading(0), True)
    scores.issue(reading(0), forecast())
    assert not scores.pending
    assert all(r["gap"] == 1 for r in scores.summary())
    scores.observe(reading(31 * 1440), True)
    assert not history["score_days"]
    scores = Performance({})
    scores.observe(reading(0), True)
    scores.issue(reading(0), forecast())
    scores.observe(reading(1), False)
    assert not scores.pending
    assert all(r["gap"] == 1 for r in scores.summary())


def test_missing_intervals_and_doors_exclude_even_if_endpoint_matches():
    for kind in ["gap", "door", "late", "sensor"]:
        scores = Performance({})
        scores.observe(reading(0), True)
        scores.issue(reading(0), forecast())
        for i in range(1, 33):
            if kind == "gap" and 10 <= i <= 13 or kind == "late" and 30 <= i <= 31:
                continue
            snap = reading(i, temp=None if kind == "sensor" and i == 30 else 67)
            if kind == "door" and i == 7:
                snap = replace(snap, doors=(False, True))
            scores.observe(snap, True)
        assert scores.summary()[0]["gap"] == 1
        assert scores.summary()[0]["absolute"] is None


def test_partial_fan_tail_and_one_minute_total_tolerance():
    for minutes, expected in [(1, "matched"), (2, "matched"), (3, "different")]:
        scores = Performance({})
        plan = forecast()
        plan = replace(
            plan, steps=(replace(plan.steps[0], fan_tail_minutes=1), *plan.steps[1:])
        )
        for i in range(31):
            snap = reading(i, "fan" if i < minutes else "idle")
            scores.observe(snap, True)
            if i == 0:
                scores.issue(snap, plan)
        assert scores.summary()[0][expected] == 1


def test_missing_plans_season_boundary_and_config_reload():
    history = {}
    settings = {"thermostat": "climate.private", "_weather_unavailable": False}
    scores = Performance(history, settings)
    for i in range(31):
        snap = replace(
            reading(i),
            now=T.replace(month=12, hour=5, minute=45) + timedelta(minutes=i),
            model_version=17,
        )
        scores.observe(snap, True)
        if not i:
            plan = forecast()
            delta = snap.now - T
            plan = replace(
                plan,
                created=snap.now,
                valid_until=snap.now + timedelta(minutes=5),
                steps=tuple(
                    replace(s, start=s.start + delta, end=s.end + delta)
                    for s in plan.steps[:6]
                ),
            )
            scores.issue(snap, plan)
    assert scores.summary("fall")[0]["passive"] == 1
    assert scores.summary("winter")[0]["unissued"] == 2
    assert scores.summary()[1]["unissued"] == 3
    assert "climate.private" not in str(history)
    assert list(history["score_origins"]["2026-11-30"].values()) == [17]
    scores = Performance(history, dict(settings, _weather_unavailable=True))
    assert scores.summary()[0]["eligible"] == 3
    scores.configure({"thermostat": "climate.changed"})
    assert not scores.summary()[0]["eligible"]
    assert not scores.summary()[0]["matched"]
    assert "score_slot" in history


def test_bounded_overlapping_windows_and_no_unobserved_quarters():
    scores = Performance({})
    for i in range(241):
        snap = reading(i)
        scores.observe(snap, True)
        if i % 15 == 0:
            plan = forecast()
            dt = timedelta(minutes=i)
            scores.issue(
                snap,
                replace(
                    plan,
                    created=snap.now,
                    valid_until=plan.valid_until + dt,
                    steps=tuple(
                        replace(s, start=s.start + dt, end=s.end + dt)
                        for s in plan.steps
                    ),
                ),
            )
        assert len(scores.pending) <= 18
    assert [r["matched"] for r in scores.summary()] == [15, 13, 5]
    scores.observe(reading(245, temp=None), True)
    scores.observe(reading(300), False)
    assert all(r["eligible"] == 17 and r["pending"] == 0 for r in scores.summary())


def test_deadline_and_followup_are_matched_independently():
    scores = Performance({})
    origin = replace(reading(0), ready=Ready(69, T + timedelta(minutes=30), "heat"))
    scores.observe(origin, True)
    scores.issue_recovery(origin, forecast().steps)
    scores.issue_recovery(origin, forecast(temp=75).steps)
    for i in range(1, 46):
        scores.observe(reading(i, "heating" if i > 32 else "idle", stage=1), True)
    assert scores.recovery["0"] == {"status": "matched", "predicted": 67, "actual": 68}
    assert scores.recovery["15"] == {"status": "different"}
    assert not scores.recovery_pending
    scores.observe(reading(46), False)
    assert not scores.recovery


def test_cancelled_or_discontinuous_recovery_never_scores():
    scores = Performance({})
    origin = replace(reading(0), ready=Ready(69, T + timedelta(minutes=30), "heat"))
    scores.observe(origin, True)
    scores.issue_recovery(origin, forecast().steps[1:])
    assert not scores.recovery_pending
    scores.issue_recovery(origin, forecast().steps)
    assert len(scores.recovery_pending) == 2
    scores.check_deadline(T + timedelta(minutes=1), None)
    assert not scores.recovery and not scores.recovery_pending


def test_legacy_history_late_thresholds_and_resident_changes():
    import hashlib
    import json

    settings = {"thermostat": "climate.test", "stage_delta": 4, "residents": ["one"]}
    history = {}
    scores = Performance(history, settings)
    scores.observe(reading(0), True)
    scores.issue(reading(0), forecast())
    for i in range(1, 31):
        scores.observe(reading(i), True)
    history["score_scope"] = hashlib.sha256(
        json.dumps(settings, sort_keys=True).encode()
    ).hexdigest()[:16]
    scores = Performance(history, {"thermostat": "climate.test"})
    assert scores.archived_counts() == [3]
    scores.configure(settings)
    assert scores.summary()[0]["matched"] == 1
    assert scores.summary()[1]["gap"] == 1
    scores = Performance(history, dict(settings, residents=["two"]))
    assert scores.summary()[0]["matched"] == 1
    scores.configure(dict(settings, stage_delta=5))
    assert scores.archived_counts() == [3]
    assert not scores.summary()[0]["matched"]
    scores.configure(settings)
    assert scores.summary()[0]["matched"] == 1
    assert scores.summary()[1]["gap"] == 1
    assert scores.archived_counts() == []
