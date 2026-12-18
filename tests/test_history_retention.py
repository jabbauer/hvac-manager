import json
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.hvac_manager import reconstruction
from custom_components.hvac_manager.const import CHICAGO
from custom_components.hvac_manager.metrics import Metrics
from custom_components.hvac_manager.rates import Prices
from custom_components.hvac_manager.reconstruction import (
    UNITS,
    merge_import,
    reconstruction_view,
    write_import,
)
from custom_components.hvac_manager.storage import (
    append_observation,
    local_cutoff,
    record_observed_span,
)
from custom_components.hvac_manager.types import Plan

NOW = datetime(2032, 7, 10, 20, tzinfo=UTC)
DAY = NOW.astimezone(CHICAGO).date().isoformat()


def row(key="a", start=0, end=10, **fields):
    return {
        "id": key,
        "start": (NOW + timedelta(minutes=start)).isoformat(),
        "end": (NOW + timedelta(minutes=end)).isoformat(),
        "minutes": end - start,
        "stage": "1",
        "evidence": "timestamped",
        "uniform": True,
        "kwh": (end - start) / 10,
        "therms": (end - start) / 20,
        "electric": (end - start) / 40,
        "gas": (end - start) / 80,
        **fields,
    }


def document(*rows, source="synthetic"):
    return {"schema": 1, "units": UNITS, "namespace": source, "intervals": list(rows)}


def test_import_retries_revisions_and_conflicting_hashes():
    first = document(row())
    loaded = merge_import(first, {}, {})
    assert merge_import(first, loaded, {}) == loaded
    revision = row(electric=-0.2)
    quarantined = merge_import(document(revision), loaded, {})
    assert len(quarantined["quarantine"]) == 1
    assert quarantined["days"] == loaded["days"]
    revised = merge_import(
        document({**revision, "replaces": loaded["ledger"]["synthetic/a"]["hash"]}),
        quarantined,
        {},
    )
    assert revised["days"][DAY]["kwh"] == loaded["days"][DAY]["kwh"] == 1
    assert revised["days"][DAY]["cost"] == pytest.approx(-0.075)
    replayed = merge_import(first, revised, {})
    assert (
        replayed["days"] == revised["days"] and replayed["ledger"] == revised["ledger"]
    )


def test_observed_coverage_and_stronger_imports_trim_reconstructed_only():
    weak = row("weak", 0, 10, evidence="estimated")
    strong = row("strong", 4, 8, stage="2")
    loaded = merge_import(document(weak, strong), {}, {})
    assert loaded["days"][DAY]["stages"] == {"1": 6, "2": 4}
    first, end = row(start=1, end=3)["start"], row(start=1, end=3)["end"]
    history = {"pending_heating": [{"start": first, "end": end}]}
    preview = merge_import(document(weak, strong), loaded, history)
    assert preview["days"][DAY]["stages"] == {"1": 4, "2": 4}
    assert "summaries" not in history
    history["pending_heating"].clear()
    record_observed_span(history, DAY, first, end)
    assert reconstruction_view(loaded, history)[0] == preview["days"]


@pytest.mark.parametrize("observed_minutes,unobserved_minutes", [(10, 0), (4, 6)])
def test_aged_out_observed_spans_cannot_resurrect_reconstruction(
    observed_minutes,
    unobserved_minutes,
    tmp_path,
    monkeypatch,
):
    batch = document(row())
    history = {"summaries": {DAY: {"minutes": {"heating": observed_minutes}}}}
    payload = merge_import(batch, {}, history)
    assert payload["days"][DAY]["minutes"] == 10
    observed = row(end=observed_minutes)
    record_observed_span(history, DAY, observed["start"], observed["end"])
    metrics = Metrics(history)
    for days in (35, 364):
        metrics.compact_history(NOW + timedelta(days=days), Prices())
        projected, _ = reconstruction_view(payload, history)
        assert projected.get(DAY, {}).get("minutes", 0) == unobserved_minutes
    metrics.compact_history(NOW + timedelta(days=365), Prices())
    assert DAY not in history["observed_spans"]
    target = tmp_path / "reconstruction.json"
    write_import(target, payload)
    restored_payload = json.loads(target.read_text())
    restored_history = json.loads(json.dumps(history))
    assert DAY not in reconstruction_view(restored_payload, restored_history)[0]
    retried = merge_import(batch, restored_payload, restored_history)
    assert DAY not in retried["days"]
    assert retried["ledger"] == payload["ledger"]
    assert merge_import(batch, retried, restored_history) == retried
    with monkeypatch.context() as edit:

        def interrupted(*_):
            raise OSError("interrupted replacement")

        edit.setattr(reconstruction.os, "replace", interrupted)
        with pytest.raises(OSError):
            write_import(target, retried)
    assert (
        DAY
        not in reconstruction_view(json.loads(target.read_text()), restored_history)[0]
    )
    # Saved cutoff survives a clock rollback as well as process restoration.
    assert (
        DAY not in reconstruction_view(restored_payload, restored_history, now=NOW)[0]
    )
    write_import(target, retried)
    assert json.loads(target.read_text()) == retried


def test_projection_clips_at_local_date_boundary_without_dropping_unobserved_tail():
    cutoff_date = NOW.astimezone(CHICAGO).date()
    cutoff = datetime.combine(cutoff_date, datetime.min.time(), CHICAGO).astimezone(UTC)
    batch = document(
        {
            **row(end=4),
            "start": (cutoff - timedelta(minutes=2)).isoformat(),
            "end": (cutoff + timedelta(minutes=2)).isoformat(),
        }
    )
    result = merge_import(batch, {}, {})
    history = {}
    record_observed_span(
        history, DAY, cutoff.isoformat(), (cutoff + timedelta(minutes=1)).isoformat()
    )
    display_time = cutoff + timedelta(days=364, hours=1)
    projected, _ = reconstruction_view(result, history, now=display_time)
    assert list(projected) == [DAY]
    assert projected[DAY]["minutes"] == 1
    assert projected[DAY]["kwh"] == pytest.approx(
        result["ledger"]["synthetic/a"]["interval"]["kwh"] / 4
    )
    assert (
        reconstruction_view(result, history, now=display_time + timedelta(days=1))[0]
        == {}
    )
    legacy = {"days": {DAY: {"minutes": 2}}}
    assert reconstruction_view(legacy, history, now=display_time)[0] == legacy["days"]
    assert (
        reconstruction_view(legacy, history, now=display_time + timedelta(days=1))[0]
        == {}
    )
    assert legacy["days"][DAY]["minutes"] == 2


def test_ambiguous_proration_conflicting_intervals_and_legacy_daily_totals():
    legacy = {"summaries": {DAY: {"minutes": {"heating": 4}}}}
    separated = merge_import(document(row()), {}, legacy)
    assert separated["days"][DAY]["coverage"] == "separate · legacy overlap unverified"
    assert legacy["summaries"][DAY]["minutes"] == {"heating": 4}
    history = {
        "observed_spans": {
            DAY: [[row(start=4, end=6)["start"], row(start=4, end=6)["end"]]]
        }
    }
    unresolved = merge_import(document(row(minutes=7, uniform=False)), {}, history)
    assert unresolved["unallocated"] == {"synthetic/a": "ambiguous_proration"}
    assert not unresolved["days"]
    overlap = merge_import(document(row(), row("b", 4, 12, stage="2")), {}, {})
    assert overlap["days"][DAY]["stages"] == {"1": 4, "2": 2}
    assert set(overlap["unallocated"].values()) == {"conflicting_overlap"}


@pytest.mark.parametrize(
    "fields",
    [
        {"start": "2032-07-10T20:00:00"},
        {"minutes": -1},
        {"minutes": 30},
        {"kwh": float("nan")},
        {"uniform": "yes"},
        {"stage": "3"},
    ],
)
def test_import_rejects_bad_units_runtime_offsets_and_evidence(fields):
    with pytest.raises(ValueError):
        merge_import(document({**row(), **fields}), {}, {})
    with pytest.raises(ValueError):
        merge_import({**document(row()), "units": {"electricity": "Wh"}}, {}, {})
    with pytest.raises(ValueError):
        merge_import(document(row(start=2, end=4), row("earlier")), {}, {})


@pytest.mark.parametrize("date,hours", [("2032-03-14", 23), ("2032-11-07", 25)])
def test_chicago_day_sizes_use_elapsed_utc_time(date, hours):
    start = datetime.fromisoformat(date).replace(tzinfo=CHICAGO)
    end = start + timedelta(days=1)
    row_value = row(start=0, end=hours * 60)
    row_value.update(start=start.isoformat(), end=end.isoformat())
    result = merge_import(document(row_value), {}, {})
    assert list(result["days"]) == [date]
    assert result["days"][date]["minutes"] == hours * 60


def test_atomic_interruption_preserves_previous_manifest_and_data(
    tmp_path, monkeypatch
):
    target = tmp_path / "local.json"
    initial = merge_import(document(row()), {}, {})
    write_import(target, initial)
    update = merge_import(document(row("later", 20, 25)), initial, {})
    with monkeypatch.context() as edit:

        def interrupted(*_):
            raise OSError("interrupted before atomic replacement")

        edit.setattr(reconstruction.os, "replace", interrupted)
        with pytest.raises(OSError):
            write_import(target, update)
    assert json.loads(target.read_text()) == initial and list(tmp_path.iterdir()) == [
        target
    ]
    write_import(target, update)
    assert json.loads(target.read_text()) == update


def test_calendar_retention_preserves_compacted_cost_stages_and_event_provenance():
    history = {"summaries": {}, "observed_spans": {}}
    now = NOW
    check = None
    for age in range(400):
        stamp = now - timedelta(days=age)
        day = stamp.astimezone(CHICAGO).date().isoformat()
        stamp_key = stamp.isoformat()
        charge = {
            "kwh": 1,
            "therms": 2,
            "gas": 1,
            "running": 0.2,
            "unpriced_therms": 0.5,
        }
        if age == 35:
            charge["supply_correction"] = {
                "configured_combined": 0.08,
                "matching_supply": -0.04,
                "final_supply": -0.18,
                "revision": 7,
            }
            check = stamp
        history["summaries"][day] = {
            "minutes": {"heating": 4},
            "stages": {"1": 3, "unknown": 1},
            "estimated_stage1_minutes": 1,
            "events": {"peak": {"peak": {"hours": {stamp_key: charge}}}},
            "hours": {stamp_key: charge},
        }
        record_observed_span(
            history, day, stamp_key, (stamp + timedelta(minutes=4)).isoformat()
        )
    metrics = Metrics(history)
    before = metrics.totals(check, Prices())
    metrics.compact_history(now, Prices())
    assert len(history["summaries"]) == 35 and len(history["daily"]) == 330
    assert len(history["observed_spans"]) == 365 and min(
        history["daily"]
    ) == local_cutoff(now, 365)
    frozen = metrics.totals(check, Prices())
    for key in (
        "electric",
        "cost",
        "kwh",
        "therms",
        "coverage",
        "events",
        "stages",
        "estimated_stage1_minutes",
    ):
        assert frozen[key] == before[key]
    assert frozen["rate_revisions"][check.isoformat()]["revision"] == 7
    assert "electricity_hours" not in frozen and frozen["compacted"]
    loaded = Metrics(json.loads(json.dumps(history)))
    loaded.compact_history(now, Prices())
    assert loaded.data == history


def test_observations_and_forecast_snapshots_keep_existing_short_caps():
    history = {}
    for index in range(9100):
        append_observation(history, {"time": NOW.timestamp() + index * 60})
    assert len(history["observations"]) == 9000
    append_observation(history, {"time": (NOW + timedelta(days=40)).timestamp()})
    assert len(history["observations"]) == 1
    metrics = Metrics(history)
    for days in range(9):
        now = NOW + timedelta(days=days)
        metrics.archive(now, (), Plan(1, now, now))
    assert len(history["snapshots"]) == 7
