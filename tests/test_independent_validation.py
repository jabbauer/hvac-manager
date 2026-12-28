"""Independent Shadow fit, replay and last-average labels."""

from dataclasses import replace
from datetime import timedelta
from time import monotonic
from types import SimpleNamespace

from test_scheduled_recovery import BOUNDS, GAS, MODEL, NOW, SETTINGS, cold_return
from test_shadow_calibration import SOURCE, historical_base, known_call
from test_shadow_prices_and_risk import price_fixture

from custom_components.hvac_manager.calibration import calibrate
from custom_components.hvac_manager.price_learning import paired_rows, preview_prices
from custom_components.hvac_manager.supervisor import baseline
from custom_components.hvac_manager.validation import (
    collect_closes,
    due,
    last_average,
    replay,
    run_checks,
)


def state(minute, value, offset=0):
    at = NOW + timedelta(minutes=minute)
    return SimpleNamespace(
        state=value,
        last_updated=at,
        attributes={
            "unit_of_measurement": "¢/kWh",
            "interval_updated_at": (at + timedelta(minutes=offset)).isoformat(),
        },
    )


def test_signed_hour_close_and_recovery():
    later = NOW + timedelta(hours=1)
    stamp = NOW.timestamp()
    archive = {"hours": {}}
    assert last_average(state(54, 3), later) is None
    assert last_average(state(56, 3, -60), later) is None
    assert last_average(state(55, "unavailable"), later) is None
    samples = [last_average(state(58, -4), later), last_average(state(55, 0), later)]
    assert not collect_closes(archive, later - timedelta(seconds=1), samples)
    rows = archive["hours"]
    key = str(int(stamp))
    assert "final" not in rows[key]
    assert collect_closes(archive, later, [])
    assert rows[key]["final"] == -0.04 and rows[key]["final_at"] == later.timestamp()
    assert not collect_closes(archive, later, samples)
    assert not list(
        paired_rows({stamp: rows[key]}, 1, later.timestamp(), training=False)
    )
    rows[key].update(label_source="verified", final=0.19)
    assert not collect_closes(archive, later, [last_average(state(59, 2), later)])
    assert rows[key]["final"] == 0.19


def test_three_rare_calls_and_independent_stage_scoring():
    calls = [known_call(i, 2 if i in (2, 20, 43) else 1) for i in range(48)]
    _, r = calibrate(
        calls, historical_base(), gap=34, as_of=NOW.timestamp(), source=SOURCE
    )
    assert r["training_calls"]["2"] == 2 and r["rare_stage_2"]
    assert r["holdout_stage_calls"]["2"] == 1
    assert "2" not in r["stage_validation"].get("verified", {})
    assert not r["future_automatic_sample_gate"]["2"]
    assert r["stage_validation"]["residual"]["2"]["reason"] is None


def test_early_forecast_challenger_without_replay():
    rows, _ = price_fixture()
    preview = preview_prices(rows[-10 * 24 :], NOW.timestamp())
    assert preview["forecast_status"] == "preview"
    assert preview["preview_mae"]["learned"] < preview["preview_mae"]["decay"]
    assert (
        preview_prices(
            [{**r, "final_at": NOW.timestamp()} for r in rows], NOW.timestamp()
        )["forecast_status"]
        == "collecting"
    )


def test_trigger_schedule_and_replay_without_vacancy():
    snap = replace(cold_return(), ready=None)
    origin = {
        "hour": NOW.timestamp(),
        "decision_at": NOW.timestamp(),
        "running": 0.1,
        "decay": 0.04,
        "da": 0.09,
        "da_at": NOW.timestamp(),
    }
    data = {"episodes": {}, "diagnostics": {"checked": NOW.timestamp() - 7200}}
    assert due(data, [], NOW, origin) == (False, True)
    calls = [
        {
            "complete": True,
            "points": [{"at": NOW.timestamp() - 1}],
            "verified_fractions": {"1": 1},
        }
    ] * 5
    assert due(data, calls, NOW, None) == (True, False)
    assert due(data, [dict(calls[0], verified_fractions={"2": 0.5})], NOW, None) == (
        True,
        False,
    )
    assert due(data, [], NOW + timedelta(days=1), None) == (True, False)
    settings = {
        **SETTINGS,
        "presence": {
            "recovery_enabled": True,
            "targets": {"heat_occupied": 70, "heat_away": 67},
        },
    }
    assert baseline(snap, settings, BOUNDS, 1.39).target == 70
    assert baseline(snap, dict(settings, _confirmed_away=True), BOUNDS).target == 67
    assert (
        replay(cold_return(), MODEL, settings, GAS, BOUNDS, origin, monotonic() + 2)
        is None
    )
    report, episode = run_checks(
        snap,
        MODEL,
        settings,
        GAS,
        BOUNDS,
        {
            "calls": [],
            "observations": [],
            "episodes": [],
            "hourly": [],
            "origin": origin,
        },
        True,
        True,
    )
    assert report["checked"] == NOW.timestamp()
    assert episode and episode["profiles"][0]["name"] == "reference"
    assert len(episode["profiles"]) > 1


def test_walk_cannot_mask_commute():
    from test_return_forecast import forecast, observations

    records = observations(["17:00"] * 10)
    walks = [
        replace(
            r,
            departure=r.departure - timedelta(minutes=29),
            arrival=None,
            quality="rejected",
            reason="short_absence",
        )
        for r in records
    ]
    assert forecast(walks + records).dates == 10


def test_work_extension_does_not_arm_a_stale_start_or_extend_indefinitely():
    from custom_components.hvac_manager.return_learning import (
        Report,
        ResidentObservation,
    )

    observer = ResidentObservation("r", 1, NOW, timedelta(hours=3), timedelta(hours=13))

    def check(minutes, kind, at, entry=None):
        return observer.update(
            NOW + timedelta(minutes=minutes),
            {"p": Report(kind, NOW + timedelta(minutes=at))},
            work_entry=entry,
        )

    check(0, "home", 0)
    check(5, "home", 0)
    check(10, "work", 10, "p")
    check(30, "work", 10)
    assert check(734, "work", 10) is None
    check(735, "away", 735)
    check(765, "home", 765)
    assert check(770, "home", 765).quality == "verified"
    check(780, "work", 780, "p")
    assert check(1561, "work", 780).reason == "work_exception_expired"


def test_recorder_brief_outing_then_real_departure():
    from custom_components.hvac_manager.return_learning import replay_episodes

    changes = {
        "p": [
            (NOW + timedelta(minutes=m), state)
            for m, state in [
                (0, "home"),
                (30, "away"),
                (32, "home"),
                (34, "away"),
                (350, "home"),
            ]
        ]
    }
    rows = list(replay_episodes("p", 1, changes, NOW + timedelta(hours=6)))
    assert len(rows) == 1 and rows[0].quality == "provisional"
    assert rows[0].departure == NOW + timedelta(minutes=34)


async def test_validation_discards_late_result_after_mode_change():
    from custom_components.hvac_manager.coordinator import Manager

    data = {}
    manager = SimpleNamespace(
        closed=False,
        control=SimpleNamespace(mode="shadow"),
        records=SimpleNamespace(history={"shadow_experiments": data}),
        validation_loaded=True,
        experiments=SimpleNamespace(capture=lambda: {}),
    )

    async def executor(fn, *args):
        manager.control.mode = "automatic"
        return {"checked": 0}, {"at": 0}

    manager.hass = SimpleNamespace(async_add_executor_job=executor)
    await Manager.validate_shadow(
        manager, cold_return(), MODEL, SETTINGS, GAS, BOUNDS, data, (True, True)
    )
    assert data == {} and manager.validation_task is None
