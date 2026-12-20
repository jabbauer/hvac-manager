"""Synthetic summer cases only. No household readings or equipment writes."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import pytest

from custom_components.hvac_manager import cooling_replay as lab
from custom_components.hvac_manager import cooling_risk as risk
from custom_components.hvac_manager import cooling_shadow as shadow
from custom_components.hvac_manager.const import POLICY
from custom_components.hvac_manager.cooling_lab import report, rollups, utc
from custom_components.hvac_manager.inputs import HOUR, MINUTE
from custom_components.hvac_manager.model import Building, Model
from custom_components.hvac_manager.types import (
    Demand,
    ForecastSlot,
    Peak,
    PlanStep,
    Snapshot,
    Thermostat,
)

NOW = datetime(2030, 7, 15, 14, tzinfo=UTC)
START = NOW + 4 * HOUR
END = START + 2 * HOUR
MODEL = Model(
    thermal={"outdoor": 0.08, "slow": 0.1, "cool": -4.5},
    moisture={"exchange": 0.05, "removal": -0.0006},
    errors={"cool": 0.02},
)
EQUIPMENT = {
    **POLICY,
    "deadband": 0.5,
    "cycle_minutes": 5,
    "off_minutes": 5,
    "action_minutes": 20,
    "ac_kw": 3.2,
    "run_on_minutes": 8,
}
SLOTS = tuple(
    ForecastSlot(
        NOW + i * HOUR,
        NOW + (i + 1) * HOUR,
        94,
        35,
        price=0.60 if 4 <= i < 6 else 0.05,
        weather_issue=NOW,
        weather_retrieved=NOW,
    )
    for i in range(12)
)
AS_OF = {s.start: NOW for s in SLOTS}
SNAP = Snapshot(
    NOW,
    1,
    Thermostat("cool", "idle"),
    76,
    46,
    94,
    35,
    (False, False),
    SLOTS,
    intended_mode="cool",
)


def run(snap=SNAP, model=MODEL, settings=EQUIPMENT, as_of=AS_OF, **options):
    return lab.replay(snap, model, settings, (71, 82), START, END, 76, as_of, **options)


def test_shift_load_and_compare_both_trajectories():
    result = run()
    assert result.evaluated == 33
    assert result.status == "precool", result
    a, b = result.selected, result.reference
    assert a.minimum_savings == min(
        b.nominal_cost - a.nominal_cost, b.conservative_cost - a.conservative_cost
    )
    assert a.minimum_savings >= 0.01 and a.max_rh <= 60
    assert result == run()


def test_flat_rate_one_step_rounding_does_not_select_precooling():
    flat = tuple(replace(s, price=0.12) for s in SLOTS)
    result = run(replace(SNAP, forecasts=flat))
    assert result.status == "reference"
    assert result.selected == result.reference


def test_zero_prices_and_missing_or_future_input():
    assert (
        run(replace(SNAP, forecasts=tuple(replace(s, price=0) for s in SLOTS))).status
        == "reference"
    )
    assert run(as_of={**AS_OF, NOW: NOW + MINUTE}).status == "incomplete_as_of_inputs"
    assert run(replace(SNAP, forecasts=SLOTS[:-1])).status == "incomplete_as_of_inputs"
    assert run(replace(SNAP, forecasts=SLOTS + SLOTS[:1])).status == "duplicate_hours"
    assert run(replace(SNAP, doors=(True, False))).selected is None
    assert run(model=replace(MODEL, moisture={})).selected is None
    assert run(settings={**EQUIPMENT, "ac_kw": None}).selected is None
    assert run(max_rh=45).selected is None


def test_mandatory_event_and_lead_remain_off_in_all_trials(monkeypatch):
    event = Peak("peak", START, END, START - 10 * MINUTE, ("pjm",), NOW)
    real = lab.simulate
    calls = []

    def audit(*args, **kwargs):
        result = real(*args, **kwargs)
        protected = [s for s in result.steps if event.protect_from <= s.start < END]
        assert protected and all(
            s.demand.mode == "off" and s.runtime == 0 for s in protected
        )
        calls.append(1)
        return result

    monkeypatch.setattr(lab, "simulate", audit)
    result = run(replace(SNAP, peaks=(event,)))
    assert len(calls) == 2 * result.evaluated and len(calls) > 2


@pytest.mark.parametrize(
    "end", [Building(76.6, 76, 0.01), Building(76, 75, 0.01), Building(76, 76, 0.013)]
)
def test_terminal_service_must_match(end):
    assert not lab.equivalent(Building(76, 76, 0.01), end)


def test_signed_future_prices_can_reward_staying_on_reference():
    slots = tuple(
        replace(s, price=-0.40 if 4 <= i < 6 else 0) for i, s in enumerate(SLOTS)
    )
    result = run(replace(SNAP, forecasts=slots))
    assert result.reference.nominal_cost < 0
    assert result.status == "reference"


def test_no_future_declaration_or_weather_even_with_a_recent_observation():
    late = Peak("future", START, END, START, ("pjm",), NOW + HOUR)
    assert run(replace(SNAP, peaks=(late,))).status == "invalid_peak_evidence"
    revised = replace(SLOTS[0], weather_observed=NOW, weather_issue=NOW + HOUR)
    assert run(replace(SNAP, forecasts=(revised, *SLOTS[1:]))).selected is None


def test_damp_outdoor_air_and_failed_recovery_are_not_certified():
    humid = tuple(replace(s, humidity=98) for s in SLOTS)
    assert (
        run(replace(SNAP, forecasts=humid), max_rh=49).status
        == "reference_not_comparable"
    )
    assert run(settings={**EQUIPMENT, "action_minutes": None}).selected is None


def scenario():
    return json.loads(Path(__file__).with_name("synthetic_summer.json").read_text())


def test_rollups_remove_identity_and_preserve_repeated_hour():
    t = utc("2026-11-01T01:00:00-05:00")
    assert t + HOUR == utc("2026-11-01T01:00:00-06:00")
    first = int(t.timestamp() * 1000)
    row = {"start": first, "end": first + 3600000, "mean": 20, "name": "private"}
    data = {
        "sensor.private": [row, dict(row, start=first + 3600000, end=first + 7200000)],
        "rh": [row],
    }
    result = rollups(data, "sensor.private", "rh", "C")
    assert "private" not in str(result)
    a, b = result["hours"]
    assert a["indoor_f"] == 68 and a["end"] == b["start"]
    assert b["quality"] == "partial" and b["available_at"] is None
    with pytest.raises(ValueError):
        report(result)
    data["rh"].append(row)
    with pytest.raises(ValueError):
        rollups(data, "sensor.private", "rh", "F")
    with pytest.raises(ValueError):
        utc("2026-11-01T01:00:00")


def test_report_rejects_missing_delivery_and_weather_issue():
    for field in ("delivery", "weather_issue"):
        case = scenario()
        del case["hours"][8][field]
        assert report(case)["common_choice"]["status"] == "unavailable"


def test_independent_transition_checks_and_native_off_time():
    def segment(a, b, active):
        return PlanStep(
            NOW + a * MINUTE,
            NOW + b * MINUTE,
            Demand("cool"),
            76,
            45,
            runtime=b - a if active else 0,
        )

    for actions in [
        [segment(0, 4, True), segment(4, 5, False)],
        [segment(0, 5, True), segment(5, 9, False), segment(9, 10, True)],
    ]:
        assert not lab.timing_ok(actions, SNAP, EQUIPMENT)
    lock = {
        **EQUIPMENT,
        "action_minutes": 1,
        "ecobee_thresholds": {"compressor_min_cycle_off_time": 600},
    }
    assert not lab.timing_ok([segment(0, 8, False), segment(8, 12, True)], SNAP, lock)
    assert lab.timing_ok([segment(0, 9, False), segment(9, 12, True)], SNAP, lock)
    protected = replace(
        SNAP,
        peaks=(
            Peak("p", NOW + 10 * MINUTE, NOW + HOUR, NOW + 7 * MINUTE, ("pjm",), NOW),
        ),
    )
    assert not lab.timing_ok([segment(0, 6, True)], protected, EQUIPMENT)
    assert (
        run(
            settings=dict(
                lock, ecobee_thresholds={"compressor_min_cycle_off_time": None}
            )
        ).selected
        is None
    )


def test_small_grid_oracle_including_six_hour_tail():
    # Independently construct schedules and integrate signed energy by hour.
    start = NOW + 30 * MINUTE
    end = NOW + 2 * HOUR
    grid = [NOW + i * 15 * MINUTE for i in range(33)]
    result = lab.replay(SNAP, MODEL, EQUIPMENT, (71, 82), start, end, 76, AS_OF)
    assert result.evaluated == 5

    def paths(n, d):
        demands = [
            Demand("cool", 76 - d, reason="preparation")
            if 2 - n <= i < 2
            else Demand("cool", 76)
            for i in range(32)
        ]
        return [
            lab.simulate(
                SNAP,
                grid,
                demands,
                MODEL,
                EQUIPMENT,
                {},
                (71, 82),
                conservative=c,
                exact_timers=True,
            )
            for c in (False, True)
        ]

    def charge(path):
        return sum(
            s.runtime / 60 * 3.2 * SLOTS[int((s.start - NOW) / HOUR)].price
            for s in path.steps
        )

    refs = paths(0, 0)
    best = (0, 0, 0)
    for n in (1, 2):
        for d in (1, 2):
            pair = paths(n, d)
            if any(
                any(p.violations)
                or not p.equipment_ok
                or any(s.humidity > 60 for s in p.steps)
                or not lab.equivalent(p.end, b.end)
                for p, b in zip(pair, refs, strict=True)
            ):
                continue
            saving = min(charge(b) - charge(p) for p, b in zip(pair, refs, strict=True))
            if saving > max(3.2 * 0.6 / 12, best[0]) + 1e-9:
                best = (saving, n * 15, d)
    assert result.selected.minimum_savings == pytest.approx(best[0])
    assert (result.selected.lead_minutes, result.selected.offset_f) == best[1:]


def test_shared_selection_and_cost_decomposition_after_release():
    data = scenario()
    p = dict(
        start=START.isoformat(),
        end=END.isoformat(),
        protect_from=(START - 10 * MINUTE).isoformat(),
        declared=(NOW - HOUR).isoformat(),
        released=NOW.isoformat(),
    )
    data["declarations"] = [p]
    result = report(data)
    assert not result["same_selection"]
    common = result["common_choice"]
    assert (common["lead_minutes"], common["offset_f"]) == (180, 2)
    savings = []
    for k, rows in result["by_step_minutes"].items():
        candidate = common["by_step_minutes"][k]
        assert candidate["nominal"]["recovery_kwh"] > 0
        for path in ("nominal", "conservative"):
            costs = candidate[path]
            assert sum(
                costs[name + "_cost"] for name in ("before", "event", "recovery")
            ) == pytest.approx(candidate[path + "_cost"])
            savings.append(
                rows["reference"][path + "_cost"] - candidate[path + "_cost"]
            )
    assert common["minimum_savings"] == pytest.approx(min(savings))
    assert min(savings) > 0.16


def test_overlapping_mandatory_events_are_not_double_counted():
    p = Peak("p", START, END, START - 10 * MINUTE, ("pjm",), NOW)
    other = replace(
        p,
        id="c",
        sources=("comed",),
        start=START + 15 * MINUTE,
        protect_from=START + 5 * MINUTE,
    )
    result = run(replace(SNAP, peaks=(p, other)))
    assert result.reference and result.reference.nominal.event_cost == 0
    assert result.selected.conservative.event_cost == 0


def test_rebound_reverses_apparent_event_saving(monkeypatch):
    slots = tuple(replace(s, price=3.0) if i == 6 else s for i, s in enumerate(SLOTS))
    simulated = []
    real = lab.simulate

    def capture(*a, **kw):
        path = real(*a, **kw)
        if not kw["conservative"]:
            simulated.append(path)
        return path

    monkeypatch.setattr(lab, "simulate", capture)
    result = run(replace(SNAP, forecasts=slots))
    baseline, short = simulated[:2]
    assert (
        sum(s.cost for s in baseline.steps if s.start < END)
        - sum(s.cost for s in short.steps if s.start < END)
        > 0.50
    )
    assert short.cost > baseline.cost
    assert (15, 1) in [row[:2] for row in result.rejected]
    assert all(p.steps[-1].end == END + 6 * HOUR for p in simulated)


def test_missing_observation_times_and_unknown_dissipation_are_not_evidence():
    no_receipt = replace(SLOTS[2], weather_retrieved=None)
    assert (
        run(replace(SNAP, forecasts=(*SLOTS[:2], no_receipt, *SLOTS[3:]))).status
        == "incomplete_as_of_inputs"
    )
    protected = replace(
        SNAP, peaks=(Peak("p", START, END, START - 10 * MINUTE, ("pjm",), NOW),)
    )
    settings = dict(EQUIPMENT)
    del settings["run_on_minutes"]
    assert run(protected, settings=settings).status == "unknown_run_on"
    assert (
        run(
            protected,
            settings=dict(EQUIPMENT, ecobee_thresholds={"cool_dissipation_time": None}),
        ).status
        == "unknown_run_on"
    )


QUOTES = {s.start: (s.price - 0.04, s.price, NOW) for s in SLOTS}
EVENT = risk.Event(START, END, ("price",))
SAMPLES = tuple(
    dict(
        hour=(NOW - i * HOUR).timestamp(),
        known_at=(NOW - (i - 1) * HOUR).timestamp(),
        weather=0.0,
        thermal=0.0,
        price=0.0,
    )
    for i in range(361, 1, -1)
)


def trial(snap=SNAP, quotes=QUOTES, samples=SAMPLES, **kwargs):
    opts = dict(deadline=monotonic() + 10, training_end=SAMPLES[0]["hour"])
    return risk.rank(
        snap,
        MODEL,
        EQUIPMENT,
        (71, 82),
        76,
        quotes,
        EVENT,
        samples,
        **{**opts, **kwargs},
    )


def test_economic_and_provider_event_evidence():
    assert risk.events(SNAP, QUOTES) == (EVENT,)
    signal = {
        "integration_version": "2.3.1",
        "peak_hour_active": False,
        "high_risk_day": True,
        "actual_activation_time": None,
        "predicted_peak_time": START.isoformat(),
        "last_success": NOW.isoformat(),
        "max_daily_curtailment_minutes": 120,
        "curtailment_minutes_used": 10,
    }

    def advisory(used, released=()):
        return risk.advisory(
            SNAP,
            [("pjm", dict(signal, curtailment_minutes_used=used), True)],
            10 * MINUTE,
            released,
        )

    assert not advisory(120)
    predicted = advisory(10)
    assert predicted and not SNAP.peaks
    assert not advisory(10, {predicted[0].id})
    assert risk.events(SNAP, QUOTES, predicted) == (
        risk.Event(START, END, ("predicted", "price")),
    )
    locked = replace(predicted[0], sources=("comed: locked",))
    assert risk.events(replace(SNAP, peaks=(locked,)), QUOTES, predicted) == (
        risk.Event(START, END, ("predicted", "price", "protected")),
    )


def test_scenario_coverage_revisions_cancellation_and_timeout():
    assert trial(samples=SAMPLES[-16:])["status"] == "insufficient_scenarios"
    assert trial(training_end=NOW.timestamp())["status"] == "insufficient_scenarios"
    assert trial(deadline=0)["status"] == "budget"
    assert trial(quotes={**QUOTES, NOW: (None, 0.05, NOW)})["status"] == "missing_quote"
    assert trial(quotes={**QUOTES, NOW: (0.01, 0.06, NOW)})["status"] == "missing_quote"
    assert (
        trial(quotes={**QUOTES, NOW: (0.01, 0.05, NOW + MINUTE)})["status"]
        == "missing_quote"
    )
    stale = replace(SLOTS[0], weather_issue=NOW - 8 * HOUR)
    assert (
        trial(replace(SNAP, forecasts=(stale, *SLOTS[1:])))["status"]
        == "incomplete_as_of_inputs"
    )

    class Cancel:
        count = 0

        def is_set(self):
            self.count += 1
            return self.count > 10

    assert trial(cancelled=Cancel()) == {"status": "budget", "selected": None}


def test_twenty_common_draws_include_recovery_and_downside():
    result = trial()
    assert result["status"] == "precool"
    assert result["draws"] == 20
    assert result["selected"]["successes"] == 20
    assert result["selected"]["recovery_cost"] > 0
    assert result["selected"]["score"] < result["reference"]["score"]
    assert risk.summarize([0] * 18 + [1, 2], [0] * 20, 20)["downside"] == pytest.approx(
        1.35
    )


@pytest.mark.parametrize(
    "misses,hard,expected",
    [(2, False, "precool"), (3, False, "reference"), (1, True, "reference")],
)
def test_comfort_boundary_and_single_hard_failure(monkeypatch, misses, hard, expected):
    real_draw = risk.scenario
    real_assess = risk.assess
    draw = 0

    def next_draw(*args):
        nonlocal draw
        draw += 1
        return real_draw(*args)

    def assess(path, *args):
        if draw <= misses and any(s.demand.reason == "preparation" for s in path.steps):
            return None if hard else False
        return real_assess(path, *args)

    monkeypatch.setattr(risk, "scenario", next_draw)
    monkeypatch.setattr(risk, "assess", assess)
    result = trial()
    assert draw == 20 and result["status"] == expected
    if expected == "precool":
        assert result["selected"]["successes"] == 18
    elif hard:
        assert result["incomparable"] == 3
    else:
        assert result["candidates"][1]["successes"] == 17


def test_identical_scenario_power_and_rate_paths_and_late_cancellation(monkeypatch):
    real = risk.simulate
    powers = [3 + 0.01 * i for i in range(20)]
    seen = []

    def record(draw, grid, demands, model, config, *args, **kwargs):
        seen.append((config["ac_kw"], draw.forecasts[0].price))
        return real(draw, grid, demands, model, config, *args, **kwargs)

    monkeypatch.setattr(risk, "simulate", record)
    assert trial(power_kw=[1])["status"] == "invalid_power_scenarios"
    result = trial(power_kw=powers)
    assert result["selected"] and result["power_basis"] == "scenario"
    assert seen == [(v, 0.05) for v in powers for _ in range(8)]

    class Cancel:
        def is_set(self):
            return len(seen) >= 15

    seen.clear()
    assert trial(cancelled=Cancel()) == {"status": "budget", "selected": None}
    assert 15 <= len(seen) <= 16


def test_no_peak_credit_or_nominal_winner_when_risk_paths_diverge():
    noisy = [
        dict(
            s,
            thermal=0.1 * (i % 3 - 1),
            weather=0.1 * (i % 5 - 2),
            price=0.1 * (i % 5 - 2),
        )
        for i, s in enumerate(SAMPLES)
    ]
    result = trial(samples=noisy)
    assert result["status"] == "reference"
    assert result["protection_credit"] is None
    assert result["incomparable"] > 0


def fake_manager():
    return SimpleNamespace(
        closed=False,
        control=SimpleNamespace(mode="shadow", manual_off=False, fault=None),
        conditions=SimpleNamespace(paused=False),
        settings=EQUIPMENT,
        shadow={},
        returns=SimpleNamespace(config={"targets": {"cool_occupied": 76}}),
        metrics=SimpleNamespace(action_since=NOW - 20 * MINUTE, slow=76),
        coverage={"retrieved": NOW.isoformat()},
        coverage_wait={
            "confirmed": {
                s.start: (s.price - 0.04, round(s.price * 100)) for s in SLOTS
            }
        },
        learning=SimpleNamespace(boundary=lambda snap: None),
        experiments=SimpleNamespace(capture=lambda: {}),
        entry=SimpleNamespace(
            async_create_background_task=lambda hass, coro, *a, **kw: (
                asyncio.create_task(coro)
            )
        ),
        publish=lambda: None,
    )


async def test_withdraw_cooling_job_on_lost_supply_or_changed_mode():
    async def race():
        manager = fake_manager()
        worker = shadow.CoolingShadow()
        start = asyncio.Event()
        resume = asyncio.Event()

        async def executor(fn, *job):
            assert fn is shadow.study
            start.set()
            await resume.wait()
            assert job[-2].is_set()
            return {"status": "precool"}

        manager.hass = SimpleNamespace(async_add_executor_job=executor)
        snap = replace(SNAP, quality={"weather": "available"})
        rates = {s.start: s.price for s in SLOTS}
        worker.refresh(manager, snap, rates, ())
        assert worker.view["status"] == "evaluating"
        task = worker.task
        await start.wait()
        worker.refresh(manager, snap, rates, ())
        assert task is worker.task and worker.next_job is None
        del manager.coverage_wait["confirmed"][SLOTS[-1].start]
        worker.refresh(manager, snap, rates, ())
        assert worker.view["status"] == "missing_quote"
        resume.set()
        await task
        assert worker.task is None and worker.view["status"] == "missing_quote"
        manager.control.mode = "automatic"
        worker.refresh(manager, snap, rates, ())
        assert worker.view["status"] == "inactive" and worker.task is None

    await race()


def test_frame_requires_weather_issue_and_no_competing_recovery():
    m = fake_manager()
    snap = replace(SNAP, quality={"weather": "available"})
    da = {s.start: s.price for s in SLOTS}
    revised = replace(
        snap, forecasts=(replace(SLOTS[0], weather_issue=None), *SLOTS[1:])
    )
    assert shadow.frame(m, revised, da, ())[0] == "missing_weather_history"
    m.shadow["deadline"] = END
    assert shadow.frame(m, snap, da, ())[0] == "comfort_or_protection"


def test_coincident_protection_counts_only_declared_energy_once():
    p = Peak("p", START, END, START - 10 * MINUTE, ("pjm",), NOW)
    c = replace(p, id="c", sources=("comed",))
    protected = replace(SNAP, peaks=(p, c))
    grid = lab.schedule_grid(protected, END + 6 * HOUR)
    displaced = risk.displaced_energy(
        protected, grid, 76, MODEL, EQUIPMENT, (71, 82), 60
    )
    assert displaced > 0
    assert displaced == risk.displaced_energy(
        replace(SNAP, peaks=(p,)), grid, 76, MODEL, EQUIPMENT, (71, 82), 60
    )
    assert risk.displaced_energy(SNAP, grid, 76, MODEL, EQUIPMENT, (71, 82), 60) is None
    result = trial(protected)
    assert result["peak_kwh"] == pytest.approx(displaced)
    assert result.get("protection_credit") is None


def test_worker_separates_training_and_scenario_history(monkeypatch):
    from threading import Event

    samples = tuple(SAMPLES)
    evidence = {"hourly": [], "weather": [], "observations": []}
    for row in samples:
        stamp = row["hour"]
        evidence["hourly"].append(dict(hour=stamp, final=0.1, final_at=stamp + 3600))
        evidence["weather"].append(
            dict(
                hour=stamp,
                weather=0.0,
                thermal=0.0,
                issued=stamp - 1,
                observed_at=stamp + 60,
                thermal_at=stamp + 3600,
                price_estimate=0.1,
            )
        )
    cutoff = risk.scenario_holdout_start(samples, NOW.timestamp())
    evidence["observations"] = [
        dict(time=cutoff + dt, source=source)
        for dt in (-1, 0, 1)
        for source in ("paired", "unrelated")
    ]

    def fit(model, rows):
        assert model == Model()
        assert rows == [dict(time=cutoff - 1, source="paired")]
        return MODEL

    monkeypatch.setattr(shadow, "train", fit)
    result = shadow.study(
        SNAP,
        dict(EQUIPMENT, source="paired"),
        (71, 82),
        76,
        QUOTES,
        EVENT,
        evidence,
        Event(),
        monotonic() + 5,
    )
    assert result["status"] == "precool"


def test_revised_advisory_preserves_lock_and_never_forces_off():
    from custom_components.hvac_manager.supervisor import peak_declarations

    data = dict(
        high_risk_day=True,
        prediction_time_locked=True,
        locked_peak_time=START.isoformat(),
        predicted_peak_time=END.isoformat(),
        last_success=NOW.isoformat(),
        peak_hour_active=False,
    )
    sources = [("comed", data, True)]
    lead = 10 * MINUTE
    locked = peak_declarations(NOW, sources, lead)
    snap = replace(SNAP, peaks=locked)
    signals = risk.advisory(snap, sources, lead, {})
    assert len(signals) == 1 and signals[0].start == END
    assert data["prediction_time_locked"] and locked[0].start == START
    assert not risk.advisory(snap, sources, lead, {signals[0].id})
    assert not risk.advisory(snap, [("comed", data, False)], lead, {})
    assert not risk.advisory(
        snap,
        [("comed", dict(data, predicted_peak_time=START.isoformat()), True)],
        lead,
        {},
    )
    schedule = lab.baseline_schedule(
        snap, [START, END, END + HOUR], EQUIPMENT, Demand("cool", 76)
    )
    assert [d.mode for d in schedule] == ["off", "cool"]
