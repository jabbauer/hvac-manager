from dataclasses import replace

from custom_components.hvac_manager.const import POLICY
from custom_components.hvac_manager.inputs import HOUR, MINUTE, timestamp
from custom_components.hvac_manager.supervisor import (
    Conditions,
    external_change,
    peak_declarations,
    reconcile_start,
    refresh_peaks,
    supervise,
    usable_peaks,
)
from custom_components.hvac_manager.types import (
    Command,
    ControlState,
    Demand,
    Snapshot,
    Thermostat,
)

NOW = timestamp("2026-07-01T15:25:00-05:00")
SETTINGS = dict(POLICY, ownership_verified=True, peak_verified=True)
ACTUAL = Thermostat("cool", "cooling", 75, modes=("off", "heat", "cool"))


def snap(**values):
    return replace(
        Snapshot(NOW, 1, ACTUAL, 88, 69, 96, 50, (False, False), intended_mode="cool"),
        **values,
    )


def test_t05_peak_overlap_latch_and_priority():
    active = {"peak_hour_active": True}
    sources = [
        ("PJM", active, True),
        (
            "ComEd",
            {
                "high_risk_day": True,
                "predicted_peak_time": "2026-07-01T17:00:00-05:00",
            },
            True,
        ),
    ]
    declarations = peak_declarations(
        NOW, sources + [("ComEd", active, True)], 10 * MINUTE, hour_ending=("ComEd",)
    )
    control = ControlState(mode="automatic", intended_mode="cool")
    control.peaks = refresh_peaks(NOW, (), declarations, {"PJM", "ComEd"})
    assert len(control.peaks) == 2
    assert len(usable_peaks(control, NOW)) == 1
    assert declarations[0].declared > declarations[0].start
    assert (
        supervise(
            snap(peaks=usable_peaks(control, NOW), tier="extreme"),
            control,
            Conditions(),
            SETTINGS,
            (65, 86),
            None,
        )[1].mode
        == "off"
    )
    control.peaks = refresh_peaks(NOW + MINUTE, control.peaks, (), {"PJM", "ComEd"})
    assert len(control.peaks) == 1
    assert not peak_declarations(NOW + HOUR, [("PJM", active, False)], 10 * MINUTE)
    assert not usable_peaks(control, NOW + HOUR)


def test_t06_owned_restart_manual_off_and_queue():
    command = Command("owned", Demand("off", reason="peak"), NOW)
    control = ControlState(
        mode="automatic", intended_mode="cool", owned_pause="peak", acknowledged=command
    )
    off = replace(ACTUAL, mode="off", context="report", parent="owned")
    reconcile_start(control, off)
    assert not control.manual_off and control.hold is None
    external_change(
        control, off, replace(off, target=78), NOW, SETTINGS, during_peak=True
    )
    assert control.hold.tag == "peak" and control.hold.target == 78
    external_change(control, ACTUAL, off, NOW, SETTINGS)
    assert control.manual_off
    assert supervise(snap(), control, Conditions(), SETTINGS, (65, 86), None)[1] is None

    control = ControlState(
        mode="automatic", intended_mode="cool", owned_pause="peak", acknowledged=command
    )
    reconcile_start(control, replace(off, context="unrelated", parent=None))
    assert control.manual_off and control.owned_pause is None
    assert supervise(snap(), control, Conditions(), SETTINGS, (65, 86), None)[1] is None


def test_protective_transition_dwells_in_actual_mode():
    conditions = Conditions(mode_since=NOW)
    control = ControlState(mode="automatic", intended_mode="heat")
    heat = replace(ACTUAL, mode="heat")
    snap_heat = snap(thermostat=heat, indoor=84.1, intended_mode="heat")
    _, cooling = supervise(snap_heat, control, conditions, SETTINGS, (67, 84), None)
    assert cooling.mode == "cool" and cooling.target == 83
    actual = replace(ACTUAL, context="manager-command")
    control.acknowledged = Command("manager-command", cooling, NOW)
    reconcile_start(control, actual)
    assert control.intended_mode == "heat"
    cool = replace(snap_heat, now=NOW + MINUTE, thermostat=actual, indoor=83.9)
    assert (
        supervise(cool, control, conditions, SETTINGS, (67, 84), None)[1].mode == "cool"
    )
    cold = replace(cool, indoor=66.9)
    assert (
        supervise(cold, control, conditions, SETTINGS, (67, 84), None)[1].mode == "heat"
    )
    settled = replace(cool, now=NOW + HOUR, indoor=82)
    assert (
        supervise(settled, control, conditions, SETTINGS, (67, 84), None)[1].mode
        == "heat"
    )


def test_t07_doors_pause_both_modes_and_resume_current():
    for mode in ("heat", "cool"):
        conditions = Conditions()
        control = ControlState(mode="automatic", intended_mode=mode)
        status = snap(doors=(True, False), indoor=75, intended_mode=mode)
        conditions.update(status)
        status = replace(status, now=NOW + 2 * MINUTE)
        conditions.update(status)
        assert (
            supervise(status, control, conditions, SETTINGS, (67, 84), None)[1].mode
            == "off"
        )
        external_change(
            control,
            ACTUAL,
            replace(ACTUAL, target=77),
            status.now,
            SETTINGS,
            during_door=True,
        )
        closed = replace(status, doors=(False, False))
        conditions.update(closed)
        closed = replace(closed, now=closed.now + 2 * MINUTE)
        conditions.update(closed)
        result = supervise(
            replace(closed, hold=control.hold),
            control,
            conditions,
            SETTINGS,
            (67, 84),
            None,
        )[1]
        assert result.mode == mode and result.target == 77
        conditions.update(replace(status, doors=(None, False)))
        assert not conditions.paused
