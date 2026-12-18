import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from custom_components.hvac_manager.api import view
from custom_components.hvac_manager.const import DEFAULTS
from custom_components.hvac_manager.inputs import (
    ECOBEE_REPORTING,
    ECOBEE_STAGE_MISMATCH,
    MINUTE,
    ecobee_stage,
    hour,
)
from custom_components.hvac_manager.metrics import Metrics
from custom_components.hvac_manager.model import Model
from custom_components.hvac_manager.rates import Prices, day_ahead
from custom_components.hvac_manager.sensor import Metric
from custom_components.hvac_manager.storage import Records
from custom_components.hvac_manager.types import ControlState, Snapshot, Thermostat

START = datetime(2032, 1, 11, 20, 58, tzinfo=UTC)
DAY = "2032-01-11"
SETTINGS = {
    **DEFAULTS,
    "stage_source": "climate.example",
    "heat1_kw": 0.24,
    "heat1_btuh": 48000,
    "heat2_kw": 0.49,
    "heat2_btuh": 72000,
}


def observe(
    metrics,
    minute,
    action,
    stage=None,
    *,
    quality=None,
    prices=None,
    settings=SETTINGS,
    gas=lambda _: 0.7,
    start=START,
    events=(),
):
    now = start + minute * MINUTE
    if quality is None:
        quality = (
            f"Ecobee stage {stage}"
            if stage is not None
            else ECOBEE_STAGE_MISMATCH
            if action == "heating"
            else ECOBEE_REPORTING
        )
    snap = Snapshot(
        now,
        minute,
        Thermostat("heat", action, target=70, heating_stage=stage),
        68,
        40,
        32,
        None,
        (False, False),
        quality={"Heating stage": quality},
    )
    metrics.observe(snap, settings, prices or Prices(), gas, None, events, (67, 84))


def test_first_stage_one_report_repairs_start_and_preserves_hourly_prices():
    data = {}
    metrics = Metrics(data)
    prices = Prices(running_hour=hour(START), realtime=0.15)
    observe(metrics, 0, "idle", prices=prices)
    observe(metrics, 1, "heating", prices=prices)
    observe(metrics, 2, "heating", prices=prices)
    pending = metrics.totals(START + 2 * MINUTE, prices)
    assert pending["cost"] is None
    assert "Waiting for ecobee" in pending["quality"]
    prices.running_hour = hour(START + 2 * MINUTE)
    prices.realtime = 0.30
    observe(metrics, 3, "heating", prices=prices)
    observe(metrics, 4, "heating", 1, prices=prices)
    observe(metrics, 5, "heating", 1, prices=prices)
    summary = data["summaries"][DAY]
    assert summary["minutes"]["heating"] == 4
    assert summary["stages"] == {"1": 4}
    assert summary["estimated_stage1_minutes"] == 3
    first, second = summary["hours"].values()
    assert first["running"] == 0.15
    assert first["kwh"] == pytest.approx(0.24 / 60)
    assert second["kwh"] == pytest.approx(0.24 * 3 / 60)
    cost = metrics.totals(START + 5 * MINUTE, prices)
    assert cost["cost"] == pytest.approx(
        0.24 / 60 * (0.15 + 3 * 0.30) + 0.48 * 4 / 60 * 0.7
    )
    assert "stage_recovery" not in data


@pytest.mark.parametrize(
    "end_minute,end_action,end_stage,quality",
    [
        (3, "heating", 2, None),
        (3, "idle", None, None),
        (3, "heating", None, "stale"),
        (5, "heating", 1, None),  # Gap after minute 2.
        (7, "heating", 1, None),  # Continuous, but too late for attribution.
    ],
)
def test_ambiguous_opening_runtime_stays_unknown(
    end_minute, end_action, end_stage, quality
):
    data = {}
    metrics = Metrics(data)
    observe(metrics, 0, "idle")
    observe(metrics, 1, "heating")
    observe(metrics, 2, "heating")
    if end_minute == 7:
        for minute in range(3, end_minute):
            observe(metrics, minute, "heating")
    observe(metrics, end_minute, end_action, end_stage, quality=quality)
    summary = data["summaries"][DAY]
    assert summary["stages"]["unknown"] >= 1
    assert "estimated_stage1_minutes" not in summary
    assert metrics.totals(START + end_minute * MINUTE, Prices())["cost"] is None


def test_restart_and_later_mismatches_do_not_create_an_estimated_start():
    data = {}
    metrics = Metrics(data)
    observe(metrics, 0, "heating")
    observe(metrics, 1, "heating", 1)
    observe(metrics, 2, "heating")
    observe(metrics, 3, "heating", 1)
    summary = data["summaries"][DAY]
    assert summary["stages"] == {"unknown": 2, "1": 1}
    assert "estimated_stage1_minutes" not in summary


def test_unresolved_runtime_is_preserved_as_unknown_at_shutdown():
    data = {}
    metrics = Metrics(data)
    observe(metrics, 0, "idle")
    observe(metrics, 1, "heating")
    observe(metrics, 2, "heating")
    metrics.finish_heating_start()
    metrics.finish_heating_start()
    assert data["summaries"][DAY]["stages"] == {"unknown": 1}


@pytest.mark.parametrize(
    "samples,estimated",
    [((2, 4, 6), 5), ((2, 4, 6.001), 0), ((3,), 2), ((3.001,), 0)],
)
def test_heating_report_and_sample_gap_boundaries(samples, estimated):
    metrics = Metrics({})
    observe(metrics, 0, "idle")
    observe(metrics, 1, "heating")
    for minute in samples[:-1]:
        observe(metrics, minute, "heating")
    observe(metrics, samples[-1], "heating", 1)
    observe(metrics, samples[-1] + 1, "heating", 1)
    totals = metrics.totals(START + (samples[-1] + 1) * MINUTE, Prices())
    assert totals.get("estimated_stage1_minutes", 0) == pytest.approx(estimated)
    assert totals["minutes"]["heating"] == pytest.approx(sum(totals["stages"].values()))


def test_saved_opening_has_one_call_and_replays_once_without_extrapolation():
    metrics = Metrics({})
    observe(metrics, 0, "idle")
    observe(metrics, 1, "heating")
    observe(metrics, 2, "heating")
    saved = json.dumps(metrics.data)
    observe(metrics, 3, "heating")
    observe(metrics, 4, "heating", 1)
    restored = json.loads(saved)
    (record,) = restored["pending_heating"]
    assert record["call_id"] and record["stage_quality"] == ECOBEE_STAGE_MISMATCH
    assert record["start"] == (START + MINUTE).isoformat()
    recovered = Metrics(restored)
    observe(recovered, 4, "heating", 1)
    observe(recovered, 5, "heating", 1)
    assert restored["pending_heating"] == []
    restored = json.loads(json.dumps(restored))
    assert Metrics(restored).totals(START + 5 * MINUTE, Prices())["stages"] == {
        "unknown": 1,
        "1": 1,
    }
    assert restored["summaries"][DAY]["unobserved_minutes"] == 2


def test_midnight_tariff_and_event_bounds_snapshot_fuel_rates_and_ratings():
    start = datetime(2031, 1, 1, 5, 58, tzinfo=UTC)
    midnight = start + 2 * MINUTE
    event = SimpleNamespace(
        id="synthetic", protect_from=midnight, start=midnight, end=midnight + MINUTE / 2
    )
    metrics = Metrics({})
    settings = {**SETTINGS, "heat1_kw": 0.3, "heat1_btuh": 40000}
    prices = Prices(running_hour=hour(start), realtime=0)
    gas = lambda when: 0.5 if when < midnight else 1.5
    kwargs = dict(
        prices=prices, settings=settings, start=start, events=(event,), gas=gas
    )
    observe(metrics, 0, "idle", **kwargs)
    observe(metrics, 0.5, "heating", **kwargs)
    observe(metrics, 2.5, "heating", **kwargs)
    records = metrics.pending_heating
    opening, peak = records
    assert opening["day"] == "2030-12-31" and opening["running"] == 0
    assert opening["event"]["phase"] == "preparation"
    assert peak["day"] == "2031-01-01" and peak["gas_rate"] == 1.5
    assert peak["event"]["phase"] == "peak"
    settings["heat1_kw"] = 0.6
    settings["heat1_btuh"] = 60000
    prices.running_hour, prices.realtime = midnight, -0.2
    observe(metrics, 3.5, "heating", 1, **kwargs)
    first = metrics.totals(midnight - MINUTE, prices)
    assert first["kwh"] == pytest.approx(0.3 * 1.5 / 60)
    assert first["gas"] == pytest.approx(0.4 * 1.5 / 60 * 0.5)
    second = metrics.totals(midnight, prices)
    assert second["events"]["synthetic"]["peak"] == pytest.approx(
        (0.3 * -0.2 + 0.4 * 1.5) * 0.5 / 60
    )
    assert second["events"]["synthetic"]["recovery"] == pytest.approx(
        (0.6 * -0.2 + 0.6 * 1.5) / 60
    )


@pytest.mark.parametrize(
    "electric_rate,gas_rate", [(None, 0.8), (0.1, None), (0, 0), (-0.2, -0.5)]
)
def test_rate_coverage_energy_and_sensors(electric_rate, gas_rate):
    metrics = Metrics({})
    start = START.replace(minute=10)
    now = start + MINUTE
    prices = Prices(running_hour=hour(start), realtime=electric_rate)
    for minute in (0, 1):
        observe(
            metrics,
            minute,
            "heating",
            1,
            prices=prices,
            start=start,
            gas=lambda _: gas_rate,
        )
    totals = metrics.totals(now, prices)
    assert totals["kwh"] == pytest.approx(SETTINGS["heat1_kw"] / 60)
    assert totals["therms"] == pytest.approx(SETTINGS["heat1_btuh"] / 100000 / 60)
    for cost, quantity, rate in (
        ("electric", "kwh", electric_rate),
        ("gas", "therms", gas_rate),
    ):
        assert totals[cost] == (
            None if rate is None else pytest.approx(totals[quantity] * rate)
        )
        expected = totals[quantity] if rate is None else 0
        assert totals["coverage"][cost]["unpriced_energy"] == pytest.approx(expected)
    manager = SimpleNamespace(
        entry=SimpleNamespace(entry_id="synthetic"),
        snapshot=metrics.previous,
        metrics=metrics,
        prices=prices,
        control=ControlState(),
        plan=None,
        records=SimpleNamespace(history=metrics.data, heating_backfill={}),
        model=Model(),
        learning=SimpleNamespace(preferences={}, changes=[]),
        settings=SETTINGS,
        masked_price=False,
        status="Shadow",
        gas_price=gas_rate,
        gas_rows=(),
        gas_versions=(),
    )
    assert view(manager)["totals"] == totals
    for key in ("kwh", "therms", "cost"):
        sensor = Metric(manager, key)
        assert sensor.native_value == (
            round(totals[key], 4) if totals[key] is not None else None
        )
        assert sensor.extra_state_attributes["accounting_status"] == totals["status"]


def test_repricing_updates_event_dollars_without_changing_energy_or_reapplying_delta():
    start = START.replace(minute=10)
    stamp = hour(start)
    prices = Prices(running_hour=stamp, realtime=0.08)
    metrics = Metrics({})
    event = SimpleNamespace(
        id="synthetic", protect_from=start, start=start, end=start + MINUTE
    )
    for minute in (0, 1):
        observe(
            metrics, minute, "heating", 1, prices=prices, start=start, events=(event,)
        )
    before = metrics.totals(start, prices)
    assert not prices.finalize_supply(stamp, 0.08, None, 0.04)
    assert not prices.finalize_supply(
        stamp, 0.08, -0.04, 0.04, supply_hour=stamp + 60 * MINUTE
    )
    assert not prices.finalize_supply(start, 0.08, -0.04, 0.04)
    for final in (0.04, 0.04, -0.18):
        assert prices.finalize_supply(stamp, 0.08, -0.04, final)
        metrics.preserve_supply_correction(stamp, prices.supply_components[stamp])
        after = metrics.totals(start, prices)
        assert after["status"] == "finalized-supply"
        assert after["kwh"] == before["kwh"] and after["therms"] == before["therms"]
        assert after["electric"] == pytest.approx(before["kwh"] * (0.12 + final))
        assert after["events"]["synthetic"]["peak"] == pytest.approx(after["cost"])
    assert not prices.finalize_supply(stamp, 0.09, -0.04, 0.04)
    restored = Metrics(json.loads(json.dumps(metrics.data))).totals(start, Prices())
    assert restored["electric"] == after["electric"]
    assert restored["events"] == after["events"]


def test_heat_dissipation_counts_blower_once_and_adds_no_gas():
    settings = {**SETTINGS, "ecobee_thresholds": {"heat_dissipation_time": 90}}
    metrics = Metrics({})
    start = START.replace(minute=10)
    for minute, action in (
        (0, "heating"),
        (1, "fan"),
        (2, "fan"),
        (2.5, "idle"),
        (3, "idle"),
    ):
        observe(
            metrics,
            minute,
            action,
            1 if action == "heating" else None,
            settings=settings,
            start=start,
        )
    totals = metrics.totals(start, Prices())
    assert totals["assumed_blower_power_minutes"] == 1.5
    assert totals["kwh"] == pytest.approx(SETTINGS["heat1_kw"] * 2.5 / 60)
    assert totals["therms"] == pytest.approx(SETTINGS["heat1_btuh"] / 100000 / 60)


def test_compressor_stop_is_recorded_independently_of_heating_start():
    metrics = Metrics({})
    observe(metrics, 0, "cooling")
    observe(metrics, 1, "idle")
    observe(metrics, 2, "heating")
    observe(metrics, 3, "heating", 1)
    assert metrics.last_cooling_end == START + MINUTE
    assert metrics.totals(START + 3 * MINUTE, Prices())["stages"] == {"1": 1}


@pytest.mark.asyncio
async def test_inflight_history_write_retains_atomic_snapshot_on_interruption():
    records = Records.__new__(Records)
    records.history = {}
    metrics = Metrics(records.history)
    observe(metrics, 0, "idle")
    observe(metrics, 1, "heating")
    observe(metrics, 2, "heating")
    writing, release = asyncio.Event(), asyncio.Event()
    saved = None

    async def save(data):
        nonlocal saved
        writing.set()
        await release.wait()
        saved = json.loads(json.dumps(data))

    records.data = SimpleNamespace(async_save=save)
    write = asyncio.create_task(records.save())
    await writing.wait()
    observe(metrics, 3, "heating", 1)
    write.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await write
    assert len(saved["pending_heating"]) == 1
    restored = Metrics(saved)
    assert restored.totals(START + 2 * MINUTE, Prices())["stages"] == {"unknown": 1}
    assert metrics.totals(START + 3 * MINUTE, Prices())["stages"] == {"1": 2}


def test_masked_supply_is_missing_while_numeric_zero_and_negative_rates_survive():
    start = datetime(2031, 1, 1, 12, tzinfo=UTC)
    local_date = "2031-01-01"
    combined = {"date": local_date, "h6": 0, "h7": -4, "h8": 12}
    raw = {"date": local_date, "h6": 0, "h7": -10}
    curve, masked = day_ahead(start, combined, raw)
    assert masked
    assert curve == {start: 0, start + 60 * MINUTE: -0.04}


def test_cloud_stage_evidence_requires_current_matching_reports():
    state = SimpleNamespace(
        state="heat", last_reported=START, attributes={"equipment_running": ""}
    )
    assert ecobee_stage(START, state, False) == (None, ECOBEE_REPORTING)
    assert ecobee_stage(START, state, True) == (None, ECOBEE_STAGE_MISMATCH)
    state.attributes["equipment_running"] = "auxHeat1"
    assert ecobee_stage(START + 10 * MINUTE, state, True) == (1, "Ecobee stage 1")
    assert ecobee_stage(START + 10.001 * MINUTE, state, True) == (None, "stale")


def test_stored_ordinary_interval_restores_downtime_without_pending_heat():
    metrics = Metrics({})
    observe(metrics, 0, "heating", 1)
    observe(metrics, 1, "heating", 1)
    metrics.finish_heating_start()
    restored = Metrics(json.loads(json.dumps(metrics.data)))
    observe(restored, 11, "idle")
    totals = restored.totals(START + 11 * MINUTE, Prices())
    assert totals["unobserved_minutes"] == 10
    assert totals["minutes"]["heating"] == 1


@pytest.mark.parametrize("replay_end,expected", [(1, 1), (1.5, 1.5)])
def test_restart_suppresses_duplicate_and_clips_partial_overlap(replay_end, expected):
    metrics = Metrics({})
    observe(metrics, 0, "heating", 1)
    observe(metrics, 1, "heating", 1)
    restored = Metrics(json.loads(json.dumps(metrics.data)))
    observe(restored, 0.5, "heating", 1)
    observe(restored, replay_end, "heating", 1)
    assert restored.totals(START + replay_end * MINUTE, Prices())["stages"] == {
        "1": expected
    }


def test_new_history_correction_wins_over_stale_rates_after_restart():
    start = START.replace(minute=10)
    stamp = hour(start)
    prices = Prices(running_hour=stamp, realtime=0.08)
    metrics = Metrics({})
    observe(metrics, 0, "heating", 1, prices=prices, start=start)
    observe(metrics, 1, "heating", 1, prices=prices, start=start)
    prices.finalize_supply(stamp, 0.08, -0.04, 0.04)
    old_rates = Prices(
        history=dict(prices.history), supply_components=dict(prices.supply_components)
    )
    prices.finalize_supply(stamp, 0.08, -0.04, -0.18)
    metrics.preserve_supply_correction(stamp, prices.supply_components[stamp])
    totals = Metrics(json.loads(json.dumps(metrics.data))).totals(start, old_rates)
    assert totals["electricity_hours"][stamp.isoformat()]["rate"] == pytest.approx(
        -0.06
    )


def test_later_peak_has_priority_over_recovery_regardless_of_event_order():
    start = START.replace(minute=10)
    old = SimpleNamespace(
        id="old",
        start=start - 120 * MINUTE,
        end=start - 60 * MINUTE,
        protect_from=start - 125 * MINUTE,
        sources=("pjm",),
    )
    peak = SimpleNamespace(
        id="peak",
        start=start,
        end=start + 60 * MINUTE,
        protect_from=start - 5 * MINUTE,
        sources=("comed",),
    )
    results = []
    for events in ((old, peak), (peak, old)):
        metrics = Metrics({})
        prices = Prices(running_hour=hour(start), realtime=0.12)
        observe(metrics, 0, "heating", 1, start=start, prices=prices, events=events)
        observe(metrics, 1, "heating", 1, start=start, prices=prices, events=events)
        results.append(metrics.totals(start, prices))
    assert (
        results[0]["events"]
        == results[1]["events"]
        == {
            "peak": {"peak": results[0]["cost"]},
        }
    )


def test_clock_rollback_cannot_reopen_accounted_runtime():
    metrics = Metrics({})
    for minute, expected in ((0, 0), (1, 1), (0.5, 1), (1.5, 1.5)):
        observe(metrics, minute, "heating", 1)
        assert datetime.fromisoformat(metrics.data["accounted_through"]) == (
            START + expected * MINUTE
        )
    assert metrics.totals(START + 1.5 * MINUTE, Prices())["stages"] == {"1": 1.5}


def test_repeated_restoration_gap_crosses_local_midnight_once():
    start = datetime(2031, 1, 1, 5, 58, tzinfo=UTC)
    metrics = Metrics({})
    observe(metrics, 0, "heating", 1, start=start)
    observe(metrics, 1, "heating", 1, start=start)
    for minute in (4, 4, 5):
        metrics = Metrics(json.loads(json.dumps(metrics.data)))
        observe(metrics, minute, "idle", start=start)
    assert metrics.totals(start, Prices())["unobserved_minutes"] == 1
    assert metrics.totals(start + 5 * MINUTE, Prices())["unobserved_minutes"] == 3


def test_replayed_dst_fold_keeps_two_distinct_utc_tariff_hours():
    start = datetime(2031, 11, 2, 6, 58, tzinfo=UTC)
    metrics = Metrics({})
    observe(metrics, 0, "heating", 1, start=start)
    observe(metrics, 1, "heating", 1, start=start)
    restored = Metrics(json.loads(json.dumps(metrics.data)))
    observe(restored, 0.5, "heating", 1, start=start)
    observe(restored, 2.5, "heating", 1, start=start)
    totals = restored.totals(start, Prices())
    assert totals["stages"] == {"1": 2.5}
    assert list(totals["electricity_hours"]) == [
        "2031-11-02T06:00:00+00:00",
        "2031-11-02T07:00:00+00:00",
    ]


def test_restored_blower_tail_keeps_prior_energy_and_leaves_interruption_unknown():
    start = START.replace(minute=10)
    settings = {**SETTINGS, "run_on_minutes": 2}
    metrics = Metrics({})
    observe(metrics, 0, "heating", 1, start=start, settings=settings)
    observe(metrics, 1, "fan", start=start, settings=settings)
    observe(metrics, 1.5, "fan", start=start, settings=settings)
    restored = Metrics(json.loads(json.dumps(metrics.data)))
    observe(restored, 2, "fan", start=start, settings=settings)
    observe(restored, 2.5, "fan", start=start, settings=settings)
    totals = restored.totals(start, Prices())
    assert totals["unobserved_minutes"] == 0.5
    assert totals["assumed_blower_power_minutes"] == 0.5
    assert totals["coverage"]["electric"]["unknown_minutes"] == 1
    assert totals["known"]["kwh"] == pytest.approx(SETTINGS["heat1_kw"] * 1.5 / 60)
    assert totals["known"]["therms"] == pytest.approx(
        SETTINGS["heat1_btuh"] / 100000 / 60
    )


@pytest.mark.parametrize(
    "history_current,rates_current", [(True, False), (False, True), (True, True)]
)
def test_interrupted_supply_replica_saves_converge_and_reject_provider_replay(
    history_current, rates_current
):
    start = START.replace(minute=10)
    stamp = hour(start)
    event = SimpleNamespace(
        id="test", start=start, end=start + MINUTE, protect_from=start
    )
    prices = Prices(running_hour=stamp, realtime=0.08)
    metrics = Metrics({})
    observe(metrics, 0, "heating", 1, prices=prices, start=start, events=(event,))
    observe(metrics, 1, "heating", 1, prices=prices, start=start, events=(event,))

    assert prices.finalize_supply(stamp, 0.08, -0.04, 0.04)
    metrics.preserve_supply_correction(stamp, prices.supply_components[stamp])
    old_history = json.dumps(metrics.data)
    old_rates = Prices(
        history=dict(prices.history), supply_components=dict(prices.supply_components)
    )
    assert prices.finalize_supply(stamp, 0.08, -0.04, -0.18)
    metrics.preserve_supply_correction(stamp, prices.supply_components[stamp])
    before = metrics.totals(start, prices)
    recovered = Metrics(
        json.loads(json.dumps(metrics.data) if history_current else old_history)
    )
    recovered_rates = prices if rates_current else old_rates
    recovered.reconcile_supply_corrections(recovered_rates)
    assert not recovered_rates.finalize_supply(stamp, 0.08, -0.04, 0.04)
    assert recovered_rates.finalize_supply(stamp, 0.08, -0.04, -0.18)
    after = recovered.totals(start, recovered_rates)
    assert before == after
    assert after["events"]["test"]["peak"] == pytest.approx(after["cost"])
    assert after["electric"] == pytest.approx(-0.06 * after["kwh"])
    manager = SimpleNamespace(
        entry=SimpleNamespace(entry_id="synthetic"),
        snapshot=metrics.previous,
        metrics=recovered,
        prices=recovered_rates,
        control=ControlState(),
        plan=None,
        records=SimpleNamespace(history=recovered.data, heating_backfill={}),
        model=Model(),
        learning=SimpleNamespace(preferences={}, changes=[]),
        settings=SETTINGS,
        masked_price=False,
        status="Shadow",
        gas_price=0.7,
        gas_rows=(),
        gas_versions=(),
    )
    assert view(manager)["totals"] == after
    assert Metric(manager, "cost").native_value == round(after["cost"], 4)
    assert Metric(manager, "kwh").native_value == round(after["kwh"], 4)


def test_conflicting_finalized_supply_reports_withhold_cost_until_a_later_revision():
    stamp = hour(START)
    prices = Prices(running_hour=stamp, realtime=0.08)
    metrics = Metrics({})
    observe(metrics, 0, "heating", 1, prices=prices)
    observe(metrics, 1, "heating", 1, prices=prices)
    published = stamp + 70 * MINUTE
    assert prices.finalize_supply(stamp, 0.08, -0.04, 0.04, published_at=published)
    assert prices.finalize_supply(stamp, 0.08, -0.04, -0.18, published_at=published)
    totals = metrics.totals(START, prices)
    assert totals["electric"] is None and totals["kwh"] > 0
    assert (
        totals["electricity_hours"][stamp.isoformat()]["source"]
        == "conflicting finalized supply revisions"
    )
    assert not prices.finalize_supply(
        stamp, 0.08, -0.04, 0.04, published_at=published - MINUTE
    )
    assert not prices.finalize_supply(stamp, 0.08, -0.04, 0.04)
    assert not prices.finalize_supply(
        stamp, 0.09, -0.04, 0.04, published_at=published + MINUTE
    )
    assert prices.finalize_supply(
        stamp, 0.08, -0.04, 0.04, published_at=published + MINUTE
    )
    assert metrics.totals(START, prices)["electric"] == pytest.approx(
        totals["kwh"] * 0.16
    )


def test_unordered_legacy_supply_conflict_is_reported_in_both_store_orders():
    start = START.replace(minute=10)
    stamp = hour(start)
    for history_final, rates_final in ((0.04, -0.18), (-0.18, 0.04)):
        local = {
            "configured_combined": 0.08,
            "matching_supply": -0.04,
            "final_supply": history_final,
        }
        mirror = {**local, "final_supply": rates_final}
        metrics = Metrics({})
        observe(metrics, 0, "heating", 1, start=start)
        observe(metrics, 1, "heating", 1, start=start)
        metrics.preserve_supply_correction(stamp, local)
        prices = Prices(supply_components={stamp: mirror})
        metrics.reconcile_supply_corrections(prices)
        assert metrics.totals(start, prices)["cost"] is None
        assert prices.supply_components[stamp]["conflict"]


@pytest.mark.parametrize("cached_final", [None, 4, -18])
@pytest.mark.parametrize("reverse", [False, True])
def test_provider_batch_resolves_dated_updates_and_withholds_unordered_conflicts(
    cached_final,
    reverse,
):
    stamp = hour(START)
    prices = Prices()
    first = {
        "interval_start": stamp.isoformat(),
        "matching_supply_cents": -4,
        "configured_combined_cents": 8,
        "final_supply_cents": 4,
    }
    second = {**first, "final_supply_cents": -18}
    now = stamp + 90 * MINUTE
    reports = [first, second]
    if cached_final is not None:
        prices.ingest_supply_corrections(
            now, [{**first, "final_supply_cents": cached_final}]
        )
    assert prices.ingest_supply_corrections(
        now, reports[::-1] if reverse else reports
    ) == [stamp]
    assert prices.supply_components[stamp]["conflict"]
    unresolved = dict(prices.supply_components[stamp])
    prices.ingest_supply_corrections(now, reports if reverse else reports[::-1])
    assert prices.supply_components[stamp] == unresolved
    first["published_at"] = (stamp + 65 * MINUTE).isoformat()
    second["published_at"] = (stamp + 70 * MINUTE).isoformat()
    prices.ingest_supply_corrections(now, reports[::-1] if reverse else reports)
    assert prices.history[stamp][0] == pytest.approx(-0.06)
    prices.ingest_supply_corrections(now, [first])
    assert prices.history[stamp][0] == pytest.approx(-0.06)
    assert not prices.supply_components[stamp].get("conflict")
    dated = dict(prices.supply_components[stamp])
    prices.ingest_supply_corrections(
        now, [{**row, "published_at": None} for row in reports]
    )
    prices.ingest_supply_corrections(
        now, [{**row, "published_at": first["published_at"]} for row in reports]
    )
    assert prices.supply_components[stamp] == dated
    assert prices.history[stamp][0] == pytest.approx(-0.06)


def test_provider_batch_collapses_duplicate_rows_and_ignores_invalid_candidates():
    stamp = hour(START)
    now = stamp + 90 * MINUTE
    row = {
        "interval_start": stamp.isoformat(),
        "matching_supply_cents": -4,
        "configured_combined_cents": 8,
        "final_supply_cents": 4,
    }
    prices = Prices()
    prices.ingest_supply_corrections(now, [row])
    accepted = dict(prices.supply_components[stamp])
    prices.ingest_supply_corrections(
        now,
        [
            row,
            {**row, "final_supply_cents": "4.00"},
            {
                **row,
                "final_supply_cents": -18,
                "final_supply_interval_start": now.isoformat(),
            },
            {**row, "final_supply_cents": "not a price"},
        ],
    )
    assert prices.supply_components[stamp] == accepted
    assert prices.history[stamp][0] == pytest.approx(0.16)


@pytest.mark.parametrize("store_to_keep", ["history", "rates", "both"])
def test_provider_batch_conflict_persists_and_withholds_cost_across_surfaces(
    store_to_keep,
):
    start = START.replace(minute=10)
    stamp = hour(start)
    now = stamp + 90 * MINUTE
    event = SimpleNamespace(
        id="test", start=start, end=start + MINUTE, protect_from=start
    )
    metrics, prices = Metrics({}), Prices(running_hour=stamp, realtime=0.08)
    observe(metrics, 0, "heating", 1, prices=prices, start=start, events=(event,))
    observe(metrics, 1, "heating", 1, prices=prices, start=start, events=(event,))
    row = {
        "interval_start": stamp.isoformat(),
        "matching_supply_cents": -4,
        "configured_combined_cents": 8,
        "final_supply_cents": 4,
    }
    prices.ingest_supply_corrections(now, [row])
    metrics.preserve_supply_correction(stamp, prices.supply_components[stamp])
    complete = metrics.totals(start, prices)
    old_history = json.dumps(metrics.data)
    old_rates = json.dumps({stamp.isoformat(): prices.supply_components[stamp]})
    reports = [row, {**row, "final_supply_cents": -18}]
    for updated in prices.ingest_supply_corrections(now, reports):
        metrics.preserve_supply_correction(updated, prices.supply_components[updated])
    saved_history = (
        json.dumps(metrics.data) if store_to_keep != "rates" else old_history
    )
    saved_rates = (
        json.dumps({stamp.isoformat(): prices.supply_components[stamp]})
        if store_to_keep != "history"
        else old_rates
    )
    restored = Metrics(json.loads(saved_history))
    restored_rates = Prices(
        supply_components={
            datetime.fromisoformat(key): item
            for key, item in json.loads(saved_rates).items()
        }
    )
    restored.reconcile_supply_corrections(restored_rates)
    unresolved = dict(restored_rates.supply_components[stamp])
    assert unresolved["conflict"]
    restored_rates.ingest_supply_corrections(now, reports[::-1])
    assert restored_rates.supply_components[stamp] == unresolved
    totals = restored.totals(start, restored_rates)
    assert totals["status"] == "incomplete"
    assert totals["cost"] is None and totals["electric"] is None
    assert totals["events"]["test"]["peak"] is None
    assert totals["kwh"] == complete["kwh"] and totals["therms"] == complete["therms"]
    assert totals["coverage"]["electric"]["unpriced_energy"] == totals["kwh"]
    assert (
        totals["event_coverage"]["test"]["peak"]["electric"]["unpriced_energy"]
        == totals["kwh"]
    )
    manager = SimpleNamespace(
        entry=SimpleNamespace(entry_id="synthetic"),
        snapshot=metrics.previous,
        metrics=restored,
        prices=restored_rates,
        control=ControlState(),
        plan=None,
        records=SimpleNamespace(history=restored.data, heating_backfill={}),
        model=Model(),
        learning=SimpleNamespace(preferences={}, changes=[]),
        settings=SETTINGS,
        masked_price=False,
        status="Shadow",
        gas_price=0.7,
        gas_rows=(),
        gas_versions=(),
    )
    assert view(manager)["totals"] == totals
    cost = Metric(manager, "cost")
    assert cost.native_value is None
    assert cost.extra_state_attributes["accounting_status"] == "incomplete"
    assert cost.extra_state_attributes["coverage"] == totals["coverage"]
    assert Metric(manager, "kwh").native_value == round(complete["kwh"], 4)
    assert Metric(manager, "therms").native_value == round(complete["therms"], 4)


def test_adjacent_and_simultaneous_provider_peaks_allocate_energy_once_and_reprice():
    start = START.replace(minute=0)
    left = SimpleNamespace(
        id="pjm-left",
        start=start - 60 * MINUTE,
        end=start,
        protect_from=start - 65 * MINUTE,
        sources=("pjm",),
    )
    right = SimpleNamespace(
        id="pjm-right",
        start=start,
        end=start + 60 * MINUTE,
        protect_from=start - 5 * MINUTE,
        sources=("pjm",),
    )
    same = SimpleNamespace(
        **{**vars(right), "id": "comed-right", "sources": ("comed",)}
    )
    for events in ((left, right, same), (same, right, left)):
        metrics = Metrics({})
        prices = Prices(running_hour=hour(start), realtime=0.08)
        observe(metrics, -1, "heating", 1, start=start, prices=prices, events=events)
        observe(metrics, 1, "heating", 1, start=start, prices=prices, events=events)
        for stamp in (hour(start) - 60 * MINUTE, hour(start)):
            prices.finalize_supply(stamp, 0.08, -0.04, 0.04)
        totals = metrics.totals(start, prices)
        assert set(totals["events"]) == {"pjm-left", "comed-right"}
        assert totals["event_sources"]["comed-right"]["peak"] == ["comed", "pjm"]
        assert totals["event_sources"]["pjm-left"]["peak"] == ["pjm"]
        assert sum(
            phases["peak"] for phases in totals["events"].values()
        ) == pytest.approx(totals["cost"])
        total_event_kwh = sum(
            phases["peak"]["electric"]["known_energy"]
            for phases in totals["event_coverage"].values()
        )
        assert total_event_kwh == pytest.approx(totals["kwh"])


def test_pending_opening_and_restored_gap_mark_affected_peak_incomplete():
    start = START.replace(minute=10)
    event = SimpleNamespace(
        id="test",
        start=start + MINUTE,
        end=start + 60 * MINUTE,
        protect_from=start,
        sources=("pjm", "comed"),
    )
    prices = Prices(running_hour=hour(start), realtime=0.08)
    metrics = Metrics({})
    observe(metrics, 0, "idle", start=start, prices=prices, events=(event,))
    observe(metrics, 1, "heating", start=start, prices=prices, events=(event,))
    observe(metrics, 2, "heating", start=start, prices=prices, events=(event,))
    partial = metrics.totals(start, prices)
    assert partial["events"]["test"] == {"preparation": 0, "peak": None}
    assert partial["event_coverage"]["test"]["peak"]["gas"]["unknown_minutes"] == 1
    restored = Metrics(json.loads(json.dumps(metrics.data)))
    observe(restored, 5, "idle", start=start, prices=prices, events=(event,))
    after = restored.totals(start, prices)
    assert after["events"]["test"]["peak"] is None
    assert after["event_coverage"]["test"]["peak"]["electric"]["unknown_minutes"] == 4


def test_between_peaks_splits_nearest_windows_then_prioritizes_protected_preparation():
    start = START.replace(minute=10)
    before = SimpleNamespace(
        id="first",
        start=start - 61 * MINUTE,
        end=start - MINUTE,
        protect_from=start - 65 * MINUTE,
    )
    after = SimpleNamespace(
        id="second",
        start=start + MINUTE,
        end=start + 61 * MINUTE,
        protect_from=start + MINUTE,
    )
    for protect_from, expected in ((after.start, (1, 1)), (start - MINUTE, (0, 2))):
        after.protect_from = protect_from
        metrics = Metrics({})
        prices = Prices(running_hour=hour(start), realtime=0.08)
        observe(
            metrics,
            -1,
            "heating",
            1,
            start=start,
            prices=prices,
            events=(before, after),
        )
        observe(
            metrics, 1, "heating", 1, start=start, prices=prices, events=(before, after)
        )
        coverage = metrics.totals(start, prices)["event_coverage"]
        first = (
            coverage.get("first", {})
            .get("recovery", {})
            .get("electric", {})
            .get("known_energy", 0)
        )
        second = coverage["second"]["preparation"]["electric"]["known_energy"]
        assert (first, second) == pytest.approx(
            tuple(m * SETTINGS["heat1_kw"] / 60 for m in expected)
        )
