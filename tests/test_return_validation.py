from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

from test_recovery_coordinator import manager_state
from test_scheduled_recovery import NOW

from custom_components.hvac_manager.inputs import HOUR, MINUTE
from custom_components.hvac_manager.presence import PresenceDecision, ReturnPolicy
from custom_components.hvac_manager.return_learning import (
    Pending,
    ReturnHistory,
    episode,
)
from custom_components.hvac_manager.return_validation import ReturnValidation, capture


def validation():
    m = manager_state()
    m.control.ready = None
    m.worker = m.experiments = None
    ids = {"person.one": "A", "person.two": "B"}
    m.presence.people = tuple(ids)
    m.returns = ReturnPolicy(
        {
            "people": list(ids),
            "mode": "guarded",
            "recovery_enabled": True,
            "targets": {"heat_occupied": 72, "heat_away": 71},
            "returns": {"person.one": {"tue": "13:00"}, "person.two": {"tue": "14:00"}},
        }
    )
    m.return_learning = SimpleNamespace(
        people=tuple(ids),
        resident_keys=ids,
        history=ReturnHistory(),
        validation={},
        observers={
            k: SimpleNamespace(generation=1, pending=Pending(NOW - 15 * MINUTE, NOW))
            for k in ids.values()
        },
        epoch=0,
        fingerprint=lambda *x: "one",
        dirty=Mock(),
    )
    return ReturnValidation(m)


def test_capture_uses_one_immutable_vintage_without_protected_actions():
    v = validation()
    m = v.manager
    original = m.snapshot
    frame = capture(m)
    assert frame and frame.snapshot == original and frame.snapshot is not original
    assert frame.settings["ecobee_thresholds"] is not m.settings["ecobee_thresholds"]
    m.control.manual_off = True
    assert capture(m) is None
    m.control.manual_off = False
    m.presence.decision = PresenceDecision("occupied", "Indoor occupancy", "positive")
    assert capture(m) is None


def test_first_return_paired_once_and_forget_before_worker(monkeypatch):
    from custom_components.hvac_manager import return_forecast

    v = validation()
    dep = NOW - 15 * MINUTE
    for i in range(1, 9):
        for key in ("A", "B"):
            d = dep - timedelta(weeks=i)
            v.learning.history.add(
                episode(key, 1, d, d + 2 * HOUR, d + 3 * HOUR, "verified")
            )
    monkeypatch.setattr(
        return_forecast,
        "predict",
        lambda rows, key, gen, dep, now: SimpleNamespace(
            deadline=NOW + (2 if key == "A" else 1) * HOUR, reason=None
        ),
    )
    v.observe(NOW)
    v.observe(NOW + 15 * MINUTE)
    assert v.open["A"]["frame"] is v.open["B"]["frame"]
    assert len(v.open["A"]["updates"]) == 1
    v.manager.presence.decision = PresenceDecision(
        "occupied", "Resident home", "positive"
    )
    v.manager.presence.residents_home = ("person.two",)
    v.observe(NOW + HOUR)
    v.learning.observers["B"].pending = None
    v.learning.history.add(
        episode("B", 1, dep, NOW + HOUR, NOW + 65 * MINUTE, "verified")
    )
    v.observe(NOW + 65 * MINUTE)
    v.observe(NOW + 66 * MINUTE)
    assert len(v.queue) == 1
    (row,) = v.learning.validation["B"]
    assert row["household"]["policy"]["loss"] == 0
    assert row["household"]["baseline"]["loss"] == 360
    assert row["baseline"]["loss"] == 540
    assert v.summary("person.two", NOW + 65 * MINUTE)["samples"] == 0
    assert v.summary("person.two", NOW + 66 * MINUTE)["samples"] == 1
    v.learning.epoch += 1
    v.learning.observers.clear()
    v.learning.validation.clear()
    v.observe(NOW + 70 * MINUTE)
    assert not v.queue and not v.open


def test_guest_or_unavailable_is_not_an_arrival():
    v = validation()
    for key in ("A", "B"):
        v.open[key] = dict(
            departure=NOW - 15 * MINUTE,
            decision=NOW,
            fixed=NOW + 2 * HOUR,
            prior=None,
            predicted=NOW + HOUR,
            updates=[],
        )
    v.household(NOW)
    v.manager.presence.decision = PresenceDecision("occupied", "Guest", "positive")
    v.household(NOW + HOUR)
    v.close(
        "A",
        v.open.pop("A"),
        episode("A", 1, NOW - 15 * MINUTE, NOW + HOUR, NOW + 65 * MINUTE, "verified"),
    )
    assert not v.queue
    assert "household" not in v.learning.validation["A"][0]


def test_real_prediction_from_independent_weekday_history():
    from custom_components.hvac_manager.return_forecast import predict

    v = validation()
    dep = NOW - 15 * MINUTE
    for key in ("A", "B"):
        for weeks in range(1, 9):
            d = dep - timedelta(weeks=weeks)
            end = d + HOUR + (weeks + 15) * MINUTE
            v.learning.history.add(
                episode(key, 1, d, end, end + 5 * MINUTE, "verified")
            )
    rows = v.learning.history.episodes["A"]
    estimate = predict(rows, "A", 1, dep, NOW)
    assert estimate.dates == 8
    assert estimate.q25 == NOW + HOUR + 2 * MINUTE
    assert estimate.deadline == NOW + HOUR
    future = episode(
        "A", 1, dep - timedelta(weeks=9), NOW + 4 * HOUR, NOW + 5 * HOUR, "verified"
    )
    assert predict([future, *rows], "A", 1, dep, NOW) == estimate
    v.observe(NOW)
    v.observe(NOW + 15 * MINUTE)
    assert v.open["A"]["predicted"] == estimate.deadline
    assert v.open["B"]["earliest"] == estimate.deadline
    assert not v.open["A"]["warmup"]
    v.learning.approved = Mock(return_value=True)
    assert not v.proposals(NOW)
    v.learning.observers["A"].pending = None
    v.learning.history.add(
        episode("A", 1, dep, NOW + HOUR, NOW + 65 * MINUTE, "verified")
    )
    v.observe(NOW + 65 * MINUTE)
    (row,) = v.learning.validation["A"]
    assert row["alternatives"]["q25"]["loss"] == 6
    assert row["policy"]["loss"] == 0
    assert row["thermal"]["reason"] == "awaiting_settlement"


def test_six_mature_returns_gate_prevents_leakage_and_schedule_changes():
    from custom_components.hvac_manager.return_replay import outcome

    v = validation()
    v.learning.approved = Mock(return_value=True)
    v.open["A"] = dict(
        departure=NOW - 15 * MINUTE,
        generation=1,
        weekday=1,
        version="one",
        predicted=NOW + HOUR,
        updates=[],
    )
    records = v.learning.validation["A"] = []
    for n in range(1, 7):
        d = NOW - timedelta(weeks=n)
        records.append(
            outcome(
                d - 15 * MINUTE,
                d,
                d + HOUR,
                d + 3 * HOUR,
                d + HOUR,
                d + HOUR,
                known=(d + 65 * MINUTE).isoformat(),
                scored_at=(d + 38 * HOUR).isoformat(),
                generation=1,
                version="one",
                weekday=1,
                thermal={
                    "fixed": {"minutes": 0, "cost": 0.5},
                    "policy": {"minutes": 0, "cost": 0.4},
                },
            )
        )
    assert v.summary("person.one", NOW)["economic"]
    assert v.proposals(NOW)[0].time == NOW + HOUR
    records[0]["scored_at"] = NOW.isoformat()
    assert not v.proposals(NOW)
    records[0]["scored_at"] = (NOW - MINUTE).isoformat()
    records[1]["version"] = "old"
    assert not v.proposals(NOW)
    records[1]["version"] = "one"
    records[0]["thermal"] = {"reason": "unattributed_occupancy"}
    report = v.summary("person.one", NOW)
    assert (
        report["samples"] == 6
        and report["thermal_samples"] == 5
        and not report["eligible"]
    )


async def test_stale_validation_cannot_restore_forgotten_data():
    v = validation()
    data = {"thermal": None}
    v.learning.validation["A"] = [data]

    async def delayed(fn, *args):
        v.learning.validation.clear()
        return {"reason": "timed_out"}

    v.manager.hass = SimpleNamespace(async_add_executor_job=delayed)
    await v.score("A", data)
    assert not v.learning.validation and data["thermal"] is None


def test_forget_separates_household_and_individual_evidence():
    v = validation()
    v.open = {
        "A": {"frame": object()},
        "B": {
            "frame": object(),
            "first": NOW,
            "earliest": NOW,
            "predicted": NOW + HOUR,
        },
    }
    v.learning.epoch += 1
    v.forget("A")
    assert v.open == {"B": {"predicted": NOW + HOUR}}
    assert v.epoch == v.learning.epoch


async def test_live_request_preempts_bulk_comparison_and_requeues_once():
    from threading import Event

    v = validation()
    data = {"thermal": {"reason": "awaiting_settlement"}}
    v.learning.validation["A"] = [data]

    async def interrupted(fn, *args):
        v.preempt()
        assert args[-1].is_set()
        return {"reason": "timeout"}

    v.manager.hass = SimpleNamespace(async_add_executor_job=interrupted)
    v.cancel = Event()
    await v.score("A", data, "frame", "first", "policy", "actual", {}, cancel=v.cancel)
    assert list(v.queue) == [("A", data, "frame", "first", "policy", "actual")]
    assert data["thermal"]["reason"] == "awaiting_settlement"
    assert v.cancel is None
