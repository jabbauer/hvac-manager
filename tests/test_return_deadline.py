"""Predictions are optional hints to the existing Shadow deadline state machine."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

from test_return_validation import validation
from test_scheduled_recovery import NOW

from custom_components.hvac_manager.inputs import HOUR, MINUTE
from custom_components.hvac_manager.presence import PresenceDecision
from custom_components.hvac_manager.types import ReturnDeadline


def test_predicted_advances_and_latches_shared_occurrence():
    m = validation().manager
    stored = {}

    def update(now, predicted, explicit=None):
        return m.returns.update(
            m.presence,
            now,
            stored,
            explicit,
            None,
            (ReturnDeadline(predicted, "predicted", "person.one/2032-01-06"),),
        )

    first = NOW + HOUR
    assert update(NOW, NOW + 5 * HOUR)[0].source == "scheduled"
    assert update(NOW, first)[0].time == first
    assert update(NOW + 15 * MINUTE, NOW + 2 * HOUR)[0].time == first
    explicit = SimpleNamespace(time=NOW + 6 * HOUR)
    deadline, warnings, _ = update(NOW + 20 * MINUTE, NOW + 2 * HOUR, explicit)
    assert deadline.source == "explicit" and warnings[0].time == first
    assert update(first, NOW + 2 * HOUR)[2]
    assert "person.one/2032-01-06" in stored["consumed"]
    assert update(first + 29 * MINUTE, NOW + 2 * HOUR)[2]
    assert update(first + 30 * MINUTE, NOW + 2 * HOUR)[0] is None
    assert m.presence.decision.state == "uncertain"


def test_approval_revocation_invalidates_worker_and_preserves_saved_schedule():
    v = validation()
    m = v.manager
    m.return_validation = v
    dep = NOW - 15 * MINUTE
    v.open["A"] = dict(
        departure=dep,
        generation=1,
        weekday=1,
        version="one",
        predicted=NOW + HOUR,
        updates=[],
    )
    v.learning.approved = Mock(return_value=True)
    v.summary = Mock(return_value={"eligible": True})
    m.update_shadow(m.snapshot)
    assert m.shadow["deadline"].source == "predicted"
    assert m.shadow["deadline"].time == NOW + HOUR
    v.open["A"]["updates"].append((1, NOW.isoformat(), None))
    assert v.proposals(NOW)[0].time == NOW + HOUR
    cancel = m.shadow_cancel
    v.learning.approved.return_value = False
    m.update_shadow(m.snapshot)
    assert cancel.is_set()
    assert m.shadow["deadline"].source == "scheduled"
    assert m.shadow["deadline"].time == NOW + 3 * HOUR
    assert m.control.ready is None
    v.learning.approved.return_value = True
    m.presence.decision = PresenceDecision("occupied", "Indoor occupancy", "positive")
    m.update_shadow(m.snapshot)
    assert m.shadow["status"] == "occupied"
    assert m.shadow["deadline"].source == "learned"  # Existing comfort preference.
    assert m.shadow["result"] is None and m.shadow_request is None
    m.presence.decision = PresenceDecision("away", "Fresh", "confirmed")
    m.control.mode = "automatic"
    assert not v.proposals(NOW)


def test_blank_day_requires_complete_household_evidence():
    v = validation()
    m = v.manager
    v.learning.approved = Mock(return_value=True)
    v.summary = Mock(return_value={"eligible": True})
    m.returns.config["returns"].clear()
    trial = dict(
        departure=NOW - 15 * MINUTE,
        generation=1,
        weekday=1,
        version="one",
        predicted=NOW + HOUR,
        updates=[],
    )
    v.open["A"] = trial
    assert not v.proposals(NOW)
    v.open["B"] = dict(trial, predicted=NOW + timedelta(hours=2))
    assert len(v.proposals(NOW)) == 2
    v.learning.observers["B"].generation += 1
    assert not v.proposals(NOW)
