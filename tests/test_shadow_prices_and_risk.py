from dataclasses import replace
from datetime import UTC, datetime, timedelta
from math import sin
from random import Random
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest
from test_scheduled_recovery import (
    BOUNDS,
    GAS,
    MODEL,
    NOW,
    OCCUPIED,
    SETTINGS,
    cold_return,
)

from custom_components.hvac_manager import (
    price_learning,
    scenario_risk,
    shadow_experiments,
)
from custom_components.hvac_manager.comparison import (
    compare_schedules,
    economic_shortlist,
)
from custom_components.hvac_manager.const import CHICAGO
from custom_components.hvac_manager.inputs import HOUR, MINUTE
from custom_components.hvac_manager.price_learning import (
    HORIZONS,
    collect_hour,
    local_time,
    paired_rows,
    replay_episode,
    trace_prices,
    validate_prices,
)
from custom_components.hvac_manager.recovery import recovery_candidates, search_recovery
from custom_components.hvac_manager.scenario_risk import (
    rank_scenarios,
    scenario,
    supported_blocks,
)
from custom_components.hvac_manager.shadow_experiments import (
    ShadowEvidence,
    plausible_staging,
    staging_sensitivity,
)


def price_fixture():
    local_midnight = NOW.astimezone(CHICAGO).replace(hour=0) - timedelta(days=45)
    first = local_midnight.astimezone(UTC)
    hourly, episodes = [], []
    for index in range(45 * 24):
        now = first + index * HOUR
        hour = now.timestamp()
        rate = 0.035 if index % 24 == 12 else 0.12
        residual = 0.12 + 0.022 * sin(index / 13)
        row = {
            "hour": hour,
            "da_at": hour - 24 * 3600,
            "da": rate,
            "decision_at": hour + 15 * 60,
            "running": rate + residual * 0.97,
            "decay": residual * 0.88,
            "final": rate + residual,
            "final_at": hour + 90 * 60,
        }
        hourly.append(row)
        if index % 24 == 12:
            stamp = hour + 4 * 3600
            episodes.append(
                {
                    "at": row["decision_at"],
                    "origin": row,
                    "prices": [
                        (hour, 0.18, rate, "running provisional"),
                        (stamp, 0.12 + row["decay"] / 16, 0.12, "revised day-ahead"),
                    ],
                    "profiles": [
                        {
                            "name": "reference",
                            "usage": [(hour, 1.0, 0.00)],
                            "comfort": 50,
                            "transitions": 4,
                            "ready": True,
                        },
                        {
                            "name": "shifted",
                            "usage": [(stamp, 1.0, 0.00)],
                            "comfort": 48,
                            "transitions": 4,
                            "ready": True,
                        },
                    ],
                }
            )
    return hourly, episodes


def production_price_fixture(horizon=None):
    snap = cold_return(5)
    profiles = {}
    result = compare_schedules(
        snap,
        MODEL,
        SETTINGS,
        GAS,
        BOUNDS,
        recovery_candidates(snap, OCCUPIED, 67, BOUNDS),
        occupied=OCCUPIED,
        capture_profiles=profiles,
        fixed_horizon=NOW + horizon * HOUR if horizon else None,
    )
    assert len(profiles) >= 2 and result.horizon == NOW + (horizon or 30) * HOUR
    rows, episodes = price_fixture()
    by_hour = {row["hour"]: row for row in rows}
    for episode in episodes:
        origin = episode["origin"]
        offset = origin["hour"] - NOW.timestamp()
        episode["profiles"] = [
            {
                **profile,
                "usage": [
                    (hour + offset, kwh, gas) for hour, kwh, gas in profile["usage"]
                ],
            }
            for profile in profiles.values()
        ]
        curve = []
        for position in range(int((result.horizon - NOW) / HOUR)):
            stamp = origin["hour"] + position * 3600
            day_ahead = by_hour.get(stamp, {}).get("da", 0.12)
            estimate = (
                origin["running"]
                if not position
                else day_ahead + origin["decay"] * 2**-position
                if position <= 4
                else day_ahead
            )
            curve.append(
                (
                    stamp,
                    estimate,
                    day_ahead,
                    "running provisional" if not position else "revised day-ahead",
                )
            )
        episode["prices"] = curve
    return rows, episodes


@pytest.mark.parametrize("horizon", [24, None, 33])
def test_full_production_profiles_select_latest_mature_cohort(horizon):
    rows, episodes = production_price_fixture(horizon)
    by_hour = {row["hour"]: row for row in rows}
    as_of = NOW.timestamp()
    available = [
        episode
        for episode in episodes
        if replay_episode(episode, by_hour, dict.fromkeys(HORIZONS, 0.5), as_of)
    ]
    _, report = validate_prices(rows, episodes, as_of)
    print("Production-profile price replay", horizon or 30, len(available), report)
    assert len(episodes[0]["prices"]) == (horizon or 30)
    if horizon is None:
        assert len(available) == 44
    assert report["replayed_days"] == 14 and report["held_out_days"] == 14
    assert report["validation_dates"] == [
        local_time(e["at"]).date().isoformat() for e in available[-14:]
    ]
    assert all(values["days"] == 14 for values in report["by_horizon"].values())
    assert set(report["realized_cost"]) == {"decay", "day_ahead", "learned"}
    assert (
        report["status"] == "inactive"
        and report["reason"] == "price_holdout_did_not_improve"
    )


def test_mature_cohort_skips_missing_and_delayed_labels_and_sparse_dates():
    rows, episodes = production_price_fixture()
    now = NOW.timestamp()
    date_of = lambda episode: local_time(episode["at"]).date().isoformat()
    sparse = episodes[:-1:2]
    missing_episode, delayed_episode = sparse[-5], sparse[-2]

    def intermediate(episode):
        return next(
            stamp
            for profile in episode["profiles"]
            for stamp, kwh, _ in profile["usage"]
            if kwh > 0 and episode["origin"]["hour"] + 15 * 3600 <= stamp
        )

    missing, delayed = map(intermediate, (missing_episode, delayed_episode))
    changed = [
        {**row, "final_at": now + 60} if row["hour"] == delayed else row
        for row in rows
        if row["hour"] != missing
    ]
    _, report = validate_prices(changed, reversed(sparse), now)
    expected = [
        date_of(episode)
        for episode in sparse
        if episode not in (missing_episode, delayed_episode)
    ][-14:]
    assert report["validation_dates"] == expected
    midnight = local_time(report["holdout_start"])
    assert midnight.isoformat().startswith(expected[0] + "T00:00:00")
    _, settled = validate_prices(changed, sparse, now + 61)
    assert date_of(delayed_episode) in settled["validation_dates"]
    assert date_of(missing_episode) not in settled["validation_dates"]
    altered = [
        {**row, "final": -0.8} if row["hour"] >= report["holdout_start"] else row
        for row in changed
    ]
    _, replayed = validate_prices(altered, sparse, now)
    assert replayed["validation_dates"] == expected
    assert (
        replayed["betas"] == report["betas"]
        and replayed["penalties"] == report["penalties"]
    )
    assert (
        replayed["mae"] != report["mae"]
        and replayed["realized_cost"] != report["realized_cost"]
    )
    print(
        "Sparse mature cohort",
        expected,
        "missing",
        date_of(missing_episode),
        "delayed",
        date_of(delayed_episode),
    )


def test_price_validation_requires_forecast_and_realized_cost_improvement():
    rows, episodes = price_fixture()
    beta, detail = validate_prices(rows, episodes, NOW.timestamp())
    print("Price validation replay:", detail)
    assert set(beta) == set(HORIZONS) and all(
        -1 <= value <= 1 for value in beta.values()
    )
    assert detail["held_out_days"] == detail["replayed_days"] == 14
    assert all(n >= 30 for n in detail["training_pairs"].values())
    assert all(value > 0 for value in detail["penalties"].values())
    assert (
        detail["mae"]["learned"] < detail["mae"]["decay"] < detail["mae"]["day_ahead"]
    )
    assert detail["realized_cost"]["learned"] < detail["realized_cost"]["decay"]
    assert (
        detail["deadline_misses"]["learned"] == detail["deadline_misses"]["decay"] == 0
    )

    equal_cost = [{**row, "profiles": row["profiles"][:1]} for row in episodes]
    beta, failed = validate_prices(rows, equal_cost, NOW.timestamp())
    assert not beta and failed["reason"] == "price_holdout_did_not_improve"
    assert failed["mae"]["learned"] < failed["mae"]["decay"]
    assert failed["realized_cost"]["learned"] == failed["realized_cost"]["decay"]

    missed = [
        {
            **row,
            "profiles": [{**row["profiles"][0], "ready": False}, row["profiles"][1]],
        }
        for row in episodes
    ]
    beta, failed = validate_prices(rows, missed, NOW.timestamp())
    assert (
        not beta
        and failed["deadline_misses"]["learned"] > failed["deadline_misses"]["decay"]
    )


def test_worse_mae_and_sparse_evidence_retain_existing_decay(monkeypatch):
    rows, episodes = price_fixture()
    assert (
        validate_prices(rows[:15], episodes, NOW.timestamp())[1]["status"] == "inactive"
    )
    assert (
        validate_prices(rows, episodes[-5:], NOW.timestamp())[1]["reason"]
        == "insufficient_matched_simulation_days"
    )
    sparse = [row for row in rows if row["hour"] >= rows[-1]["hour"] - 14.2 * 86400]
    beta, report = validate_prices(sparse, [], NOW.timestamp())
    assert not beta and report["reason"] in (
        "insufficient_matched_price_pairs",
        "insufficient_held_out_price_days",
        "insufficient_matched_simulation_days",
    )
    normal = price_learning.forecast

    def biased(method, *args):
        return normal(method, *args) + (0.3 if method == "learned" else 0)

    monkeypatch.setattr(price_learning, "forecast", biased)
    beta, report = validate_prices(rows, episodes, NOW.timestamp())
    assert not beta and report["status"] == "inactive"
    assert report["mae"]["learned"] > report["mae"]["decay"]
    assert report["realized_cost"]["learned"] < report["realized_cost"]["decay"]


def test_price_leakage_prepublication_masks_conflict_and_ambiguous_dst():
    rows, episodes = price_fixture()
    beta, before = validate_prices(rows, episodes, NOW.timestamp())
    cutoff = before["holdout_start"]
    # Holdout/current-hour settlements can change outcomes but never the fitted coefficients.
    changed = [
        {**row, "final": row["final"] - 0.5} if row["hour"] >= cutoff else row
        for row in rows
    ]
    _, after = validate_prices(changed, episodes, NOW.timestamp())
    assert (
        before["betas"] == after["betas"] and before["penalties"] == after["penalties"]
    )
    assert before["mae"] != after["mae"]

    snap = cold_return(5)
    current = {
        **rows[-1],
        "hour": NOW.timestamp(),
        "decision_at": NOW.timestamp(),
        "da_at": NOW.timestamp(),
        "running": -0.25,
        "da": 0.11,
    }
    slots = tuple(
        replace(slot, da=slot.price, price_quality="revised day-ahead")
        for slot in snap.forecasts
    )
    slots = (
        *slots[:2],
        replace(slots[2], price_quality="historical estimate"),
        *slots[3:],
    )
    snap = replace(snap, forecasts=slots)
    learned = trace_prices(snap, current, beta)
    assert learned == trace_prices(
        snap, {**current, "final": 0.90, "final_at": NOW.timestamp() + 4500}, beta
    )
    assert learned.forecasts[1].price < 0
    assert (
        learned.forecasts[0] == snap.forecasts[0]
        and learned.forecasts[2] == snap.forecasts[2]
    )
    assert learned.forecasts[5:] == snap.forecasts[5:]

    by_hour = {row["hour"]: row for row in rows}
    first = rows[0]["hour"]
    forbidden = rows[1]["hour"]
    by_hour[forbidden] = {**by_hour[forbidden], "da_at": rows[0]["decision_at"] + 1}
    assert first not in {
        a["hour"] for a, _ in paired_rows(by_hour, 1, cutoff, training=True)
    }
    by_hour[forbidden] = {**rows[1], "final_at": cutoff}
    assert first not in {
        a["hour"] for a, _ in paired_rows(by_hour, 1, cutoff, training=True)
    }

    book = {"hours": {}}
    fall_first = datetime(2032, 11, 7, 6, tzinfo=UTC)
    fall_second = fall_first + HOUR
    before_fall = fall_first - HOUR
    collect_hour(
        book, before_fall, {fall_first: -0.2, fall_second: 0.05}, None, None, None, {}
    )
    collect_hour(book, NOW, {NOW: 0.07}, None, None, None, {}, masked=True)
    assert not book["hours"]
    collect_hour(book, NOW, {NOW: -0.07}, -0.25, -0.18, 3, {})
    collect_hour(
        book,
        NOW + HOUR,
        {},
        None,
        None,
        None,
        {NOW: (0.12, "partial · provisional combined")},
    )
    (row,) = book["hours"].values()
    assert row["running"] == -0.25 and "final" not in row
    collect_hour(
        book, NOW + HOUR, {}, None, None, None, {NOW: (-0.08, "finalized supply")}
    )
    assert next(iter(book["hours"].values()))["final"] == -0.08
    collect_hour(book, NOW + 2 * HOUR, {}, None, None, None, {NOW: (None, "conflict")})
    assert "final" not in next(iter(book["hours"].values()))


def risk_fixture(*, weather=0, thermal=0):
    cutoff = NOW - timedelta(days=16)
    rows = tuple(
        {
            "hour": (cutoff + h * HOUR).timestamp(),
            "known_at": (cutoff + (h + 2) * HOUR).timestamp(),
            "weather": weather * sin(h / 11),
            "thermal": thermal * sin(h / 11),
            "price": -0.20 + 0.15 * sin(h / 11),
        }
        for h in range(15 * 24)
    )
    return rows, cutoff.timestamp()


def joint_shadow_evidence(episodes_count=0):
    hourly, episodes = price_fixture()
    by_hour = {row["hour"]: row for row in hourly}
    samples, _ = risk_fixture(weather=0.012, thermal=0.003)
    weather = [
        {
            "hour": row["hour"],
            "issued": row["hour"] - 3600,
            "observed_at": row["hour"] + 60,
            "thermal_at": row["hour"] + 3600,
            "weather": row["weather"],
            "thermal": row["thermal"],
            "price_estimate": by_hour[row["hour"]]["final"] - row["price"],
        }
        for row in samples
        if row["hour"] in by_hour
    ]
    return {
        "calls": (),
        "observations": (),
        "hourly": hourly,
        "weather": weather,
        "episodes": episodes[-episodes_count:] if episodes_count else (),
        "origin": None,
    }


def search_with_joint_evidence(evidence, *, snap=None, **kwargs):
    return search_recovery(
        snap or cold_return(5),
        MODEL,
        {**SETTINGS, "_shadow_evidence": evidence},
        GAS,
        BOUNDS,
        OCCUPIED,
        67,
        **kwargs,
    )


@pytest.mark.parametrize("episodes_count", [0, 13])
def test_sparse_simulation_history_keeps_supported_risk(episodes_count):
    result = search_with_joint_evidence(joint_shadow_evidence(episodes_count))
    prices, risk = (result.validation[name] for name in ("prices", "risk"))
    assert prices["status"] == "inactive"
    assert prices["reason"] == "insufficient_matched_simulation_days"
    assert prices["matched_mature_days"] == episodes_count
    assert "holdout_start" not in prices
    assert risk["status"] == "active" and risk["completed"] == risk["requested"] == 20
    assert risk["blocks"] == 80 and risk["seed"] == 7301
    assert local_time(risk["holdout_start"]).isoformat() == "2031-12-23T00:00:00-06:00"
    assert risk["candidates"]["reference"]["success"] == 20 / 20
    fragile = risk["candidates"]["recovery-152"]
    assert fragile["success"] == 8 / 20
    assert fragile["nominal_cost"] == pytest.approx(4.298955)
    assert result.comparison.chosen == "reference" and result.selected is None


@pytest.mark.parametrize("condition", ["supported", "sparse", "failed_validation"])
def test_mature_price_validation_and_joint_risk_are_independent(condition):
    evidence = joint_shadow_evidence(14)
    if condition == "sparse":
        # Enough dates, but no contiguous four-hour blocks.
        evidence["weather"] = evidence["weather"][::24]
    elif condition == "failed_validation":
        evidence["episodes"] = [
            {**episode, "profiles": episode["profiles"][:1]}
            for episode in evidence["episodes"]
        ]
    result = search_with_joint_evidence(evidence)
    prices, risk = (result.validation[name] for name in ("prices", "risk"))
    assert prices["replayed_days"] == 14
    assert prices["reason"] == (
        "price_holdout_did_not_improve"
        if condition == "failed_validation"
        else "missing_current_hour_evidence"
    )
    if condition == "sparse":
        assert risk["reason"] == "insufficient_aligned_held_out_blocks"
        assert risk["holdout_start"] is not None
        assert risk["blocks"] == risk["completed"] == 0
        assert result.comparison.chosen == "recovery-152"
    else:
        assert risk["price_training_cutoff"] is None
        assert risk["status"] == "active" and risk["completed"] == 20
        assert result.comparison.chosen == "reference"


@pytest.mark.parametrize(
    "invalid",
    ["future", "late_issue", "early_observation", "early_thermal", "early_final"],
)
def test_full_search_drops_ineligible_joint_residuals(invalid):
    evidence = joint_shadow_evidence()
    early_final = invalid == "early_final"
    if early_final:
        evidence["hourly"] = [
            {**row, "final_at": row["hour"] + 60} for row in evidence["hourly"]
        ]
    else:
        for row in evidence["weather"]:
            field, stamp = {
                "future": ("thermal_at", NOW.timestamp()),
                "late_issue": ("issued", row["hour"]),
                "early_observation": ("observed_at", row["hour"] - 60),
                "early_thermal": ("thermal_at", row["hour"] + 60),
            }[invalid]
            row[field] = stamp
    result = search_with_joint_evidence(evidence)
    risk = result.validation["risk"]
    assert risk["reason"] == "insufficient_aligned_held_out_blocks"
    assert risk["blocks"] == risk["completed"] == 0
    assert result.comparison.chosen == "recovery-152"


@pytest.mark.parametrize("limited", [False, True])
def test_active_price_training_period_is_outside_joint_holdout(limited, monkeypatch):
    evidence = joint_shadow_evidence(14)
    evidence["origin"] = {
        "hour": NOW.timestamp(),
        "decision_at": NOW.timestamp(),
        "da_at": (NOW - HOUR).timestamp(),
        "da": 0.1,
        "running": 0.19,
        "decay": 0.08,
    }
    if limited:
        # Still 14 eligible joint dates, with one before the real training cutoff.
        evidence["weather"] = [
            row for row in evidence["weather"] if local_time(row["hour"]).day != 5
        ]
    snap = cold_return(5)
    snap = replace(
        snap,
        forecasts=tuple(
            replace(slot, da=slot.price, price_quality="revised day-ahead")
            for slot in snap.forecasts
        ),
    )
    original = scenario_risk.supported_blocks
    captured = []

    def observe(samples, *, as_of, holdout_start):
        blocks = original(samples, as_of=as_of, holdout_start=holdout_start)
        captured.append((holdout_start, len(blocks)))
        return blocks

    monkeypatch.setattr(scenario_risk, "supported_blocks", observe)
    result = search_with_joint_evidence(evidence, snap=snap)
    prices, risk = (result.validation[name] for name in ("prices", "risk"))
    cutoff = prices["holdout_start"]
    assert prices["status"] == "active"
    assert local_time(cutoff).isoformat() == "2031-12-23T00:00:00-06:00"
    assert risk["holdout_start"] == risk["price_training_cutoff"] == cutoff
    assert captured == [(cutoff, 0 if limited else 80)]
    if limited:
        assert risk["reason"] == "insufficient_aligned_held_out_blocks"


@pytest.mark.parametrize("interruption", ["deadline", "cancel"])
def test_joint_risk_interruption_preserves_completed_deterministic_search(
    interruption, monkeypatch
):
    evidence = joint_shadow_evidence()
    cancelled = Event()
    if interruption == "deadline":
        monkeypatch.setattr(scenario_risk, "monotonic", lambda: float("inf"))
    else:
        simulate = scenario_risk.compare_schedules

        def cancel_after_draw(*args, **kwargs):
            draw = simulate(*args, **kwargs)
            cancelled.set()
            return draw

        monkeypatch.setattr(scenario_risk, "compare_schedules", cancel_after_draw)
    result = search_with_joint_evidence(evidence, cancelled=cancelled)
    risk = result.validation["risk"]
    assert result.comparison.chosen == "recovery-152" and not result.comparison.partial
    assert risk["reason"] == "scenario_budget" and not risk["candidates"]
    assert risk["completed"] == (0 if interruption == "deadline" else 1)


def test_staging_disagreement_precedes_risk_with_supported_evidence(monkeypatch):
    from test_shadow_staging_sensitivity import ambiguous_staging_replay

    snap, settings = ambiguous_staging_replay()
    settings["_shadow_evidence"] = joint_shadow_evidence(14)

    def unexpected_ranking(*args, **kwargs):
        pytest.fail("Unresolved staging must stop scenario ranking")

    monkeypatch.setattr(shadow_experiments, "rank_scenarios", unexpected_ranking)
    result = search_recovery(snap, MODEL, settings, GAS, BOUNDS, OCCUPIED, 71)
    assert result.comparison.chosen == "reference" and result.selected is None
    assert result.validation["risk"]["reason"] == "staging_sensitivity"


def test_shadow_archive_keeps_as_issued_joint_residual_and_final_label_separate():
    history = {}
    store = ShadowEvidence(history, ("selected",))
    snap = cold_return()
    stamp = NOW + HOUR
    slots = tuple(
        replace(slot, da=slot.price, price_quality="revised day-ahead")
        for slot in snap.forecasts
    )
    provisional = SimpleNamespace(residual=-0.02, count=3)
    for i in range(121):
        current = replace(snap, now=NOW + i * MINUTE, outdoor=16.5, forecasts=slots)
        store.observe(
            current,
            MODEL,
            72,
            True,
            {stamp: 0.10},
            -0.01,
            provisional,
            {stamp: (-0.2, "finalized supply")} if i == 120 else {},
            True,
        )
    evidence = store.capture()
    (row,) = (item for item in evidence["weather"] if item["hour"] == stamp.timestamp())
    assert row["issued"] < row["hour"] <= row["observed_at"] < row["thermal_at"]
    assert row["weather"] == 1.5 and row["thermal"] > 0
    (target,) = evidence["hourly"]
    assert target["decision_at"] < target["final_at"] and target["final"] == -0.2
    assert target["running"] == -0.01 and target["da"] == 0.10
    before = store.revision_key()
    store.observe(current, MODEL, 72, False, {}, None, provisional, {}, False)
    assert store.origin is None and store.capture()["hourly"] == evidence["hourly"]
    assert before[0] == store.revision_key()[0]


def test_joint_block_draw_preserves_cross_series_and_within_block_dependence():
    snap = cold_return()
    blocks = (((1, 2, -1), (2, 4, -2), (3, 6, -3), (4, 8, -4)),)
    varied, settings = scenario(snap, SETTINGS, NOW + 8 * HOUR, blocks, Random(7301))
    for i, (before, after) in enumerate(
        zip(snap.forecasts[:8], varied.forecasts[:8], strict=True)
    ):
        change = 1 + i % 4
        assert after.temperature - before.temperature == change
        assert after.price - before.price == pytest.approx(-change)
        assert settings["_shadow_thermal_residuals"][after.start] == 2 * change


def test_actual_common_scenarios_repeat_and_preserve_signed_prices_and_block_order():
    snap = cold_return(12)
    prices, cutoff = risk_fixture()
    blocks = supported_blocks(prices, as_of=NOW.timestamp(), holdout_start=cutoff)
    assert len(blocks) == 90
    sampled, settings = scenario(snap, SETTINGS, NOW + 30 * HOUR, blocks, Random(7301))
    assert any(slot.price < 0 for slot in sampled.forecasts)
    assert settings["_shadow_thermal_residuals"]
    original = search_recovery(
        snap, MODEL, SETTINGS, GAS, BOUNDS, OCCUPIED, 67
    ).comparison
    schedules = recovery_candidates(snap, OCCUPIED, 67, BOUNDS)
    runs = [
        rank_scenarios(
            snap,
            original,
            MODEL,
            SETTINGS,
            GAS,
            BOUNDS,
            OCCUPIED,
            schedules,
            prices,
            cutoff,
            monotonic() + 8,
            None,
        )
        for _ in range(2)
    ]
    assert runs[0] == runs[1]
    chosen, info = runs[0]
    print("Actual scenario replay:", info)
    assert info["status"] == "active" and info["completed"] == 20
    assert "reference" in info["candidates"] and chosen.horizon == original.horizon
    for row in info["candidates"].values():
        assert row["risk_score"] == pytest.approx(
            row["mean_cost"] + 0.25 * row["downside"]
        )
        assert row["downside"] == pytest.approx(
            row["worst_decile_cost"] - row["mean_cost"]
        )


@pytest.mark.parametrize("misses", [2, 3])
def test_scenario_ranking_enforces_ninety_percent_with_equal_draws(monkeypatch, misses):
    snap = cold_return(12)
    rows, cutoff = risk_fixture(weather=0.8, thermal=0.3)
    comparison = search_recovery(
        snap, MODEL, SETTINGS, GAS, BOUNDS, OCCUPIED, 67
    ).comparison
    shortlist = economic_shortlist(comparison.candidates, comparison.chosen)
    fragile = comparison.chosen
    robust = next(
        row.name for row in shortlist if row.name not in ("reference", fragile)
    )
    common = []

    def controlled(draw, _model, adjusted, _gas, _bounds, alternatives, **kwargs):
        assert set(alternatives) == {
            row.name for row in shortlist if row.name != "reference"
        }
        assert kwargs["fixed_horizon"] == comparison.horizon
        common.append((draw.forecasts, adjusted["_shadow_thermal_residuals"]))
        return replace(
            comparison,
            candidates=tuple(
                replace(
                    row,
                    cost=-0.10
                    if row.name == fragile
                    else -0.07
                    if row.name == robust
                    else 0.05,
                    conservative_ready=row.name != fragile or len(common) > misses,
                )
                for row in shortlist
            ),
        )

    monkeypatch.setattr(scenario_risk, "compare_schedules", controlled)
    schedules = recovery_candidates(snap, OCCUPIED, 67, BOUNDS)
    chosen, info = rank_scenarios(
        snap,
        comparison,
        MODEL,
        SETTINGS,
        GAS,
        BOUNDS,
        OCCUPIED,
        schedules,
        rows,
        cutoff,
        monotonic() + 5,
        None,
    )
    assert chosen.chosen == (robust if misses == 3 else fragile) and len(common) == 20
    assert info["candidates"][fragile]["success"] == (20 - misses) / 20
    assert (
        info["candidates"][fragile]["mean_cost"]
        < info["candidates"][robust]["mean_cost"]
    )
    assert info["candidates"][robust]["risk_score"] == -0.07


def test_risk_falls_back_for_cancellation_deadline_and_future_residuals():
    snap = cold_return(12)
    rows, cutoff = risk_fixture()
    original = search_recovery(
        snap, MODEL, SETTINGS, GAS, BOUNDS, OCCUPIED, 67
    ).comparison
    schedules = recovery_candidates(snap, OCCUPIED, 67, BOUNDS)
    stop = Event()
    stop.set()
    args = snap, original, MODEL, SETTINGS, GAS, BOUNDS, OCCUPIED, schedules
    for data, end, cancel, expected in (
        (rows[:12], monotonic() + 10, None, "insufficient_aligned_held_out_blocks"),
        (
            tuple({**row, "known_at": NOW.timestamp() + 1} for row in rows),
            monotonic() + 10,
            None,
            "insufficient_aligned_held_out_blocks",
        ),
        (rows, monotonic() - 1, None, "scenario_budget"),
        (rows, monotonic() + 10, stop, "scenario_budget"),
    ):
        selected, status = rank_scenarios(*args, data, cutoff, end, cancel)
        assert (
            selected is original
            and not status["candidates"]
            and status["reason"] == expected
        )


def test_staging_sensitivity_withholds_claims_when_plausible_rules_change_readiness():
    snap = cold_return(5)
    native = SETTINGS["ecobee_thresholds"]
    # A documented but non-active timer cannot supersede a verified temperature rule.
    assert not plausible_staging(
        {**SETTINGS, "ecobee_thresholds": {**native, "heat_stage_1_max_runtime": 120}}
    )
    ambiguous = {
        **SETTINGS,
        "ecobee_thresholds": {
            **native,
            "staging_rule": "unverified",
            "heat_stage_1_max_runtime": 120,
        },
    }
    settings = {**SETTINGS, "slow_temperature": 72}
    result = search_recovery(
        snap, MODEL, settings, GAS, BOUNDS, OCCUPIED, 67
    ).comparison
    schedules = recovery_candidates(snap, OCCUPIED, 67, BOUNDS)
    alternate, sensitivity = staging_sensitivity(
        snap,
        result,
        MODEL,
        ambiguous,
        GAS,
        BOUNDS,
        OCCUPIED,
        schedules,
        monotonic() + 8,
        None,
    )
    print("Staging sensitivity replay:", sensitivity)
    assert sensitivity["status"] == "unavailable"
    assert any(
        outcome.get("readiness_changed") or outcome.get("chosen") != result.chosen
        for outcome in sensitivity["outcomes"]
    )
    assert alternate.chosen == "reference" and all(
        row.savings is None for row in alternate.candidates
    )


def test_reprice_uses_realized_signed_cost_and_rejects_future_episode_origin():
    rows, episodes = price_fixture()
    by_hour = {row["hour"]: row for row in rows}
    picked = episodes[-2]
    assert (
        replay_episode(
            {**picked, "at": picked["at"] - 1},
            by_hour,
            {h: 1 for h in HORIZONS},
            NOW.timestamp(),
        )
        is None
    )
    changed = {**by_hour, picked["origin"]["hour"]: {**picked["origin"], "final": -0.5}}
    result = replay_episode(picked, changed, {h: 1 for h in HORIZONS}, NOW.timestamp())
    assert result["learned"][0] == -0.5


def test_shadow_experiments_share_the_deadline_and_failed_validation_keeps_c_result():
    evidence = {
        "calls": (),
        "observations": (),
        "hourly": (),
        "weather": (),
        "episodes": (),
        "origin": None,
    }
    snap = cold_return(1)
    ordinary = search_recovery(snap, MODEL, SETTINGS, GAS, BOUNDS, OCCUPIED, 71)
    with_sparse = search_recovery(
        snap,
        MODEL,
        {**SETTINGS, "_shadow_evidence": evidence},
        GAS,
        BOUNDS,
        OCCUPIED,
        71,
    )
    assert with_sparse.comparison == ordinary.comparison
    evidence["hourly"], _ = price_fixture()
    settings = {**SETTINGS, "_shadow_evidence": evidence}
    validated_but_inactive = search_recovery(
        snap, MODEL, settings, GAS, BOUNDS, OCCUPIED, 71
    )
    assert validated_but_inactive.comparison == ordinary.comparison
    assert (
        validated_but_inactive.validation["prices"]["reason"]
        == "insufficient_matched_simulation_days"
    )
    started = monotonic()
    result = search_recovery(
        snap, MODEL, settings, GAS, BOUNDS, OCCUPIED, 71, budget=0.0
    )
    assert result.comparison.partial and result.selected is None
    assert result.validation["calibration"]["status"] == "inactive"
    assert result.validation["risk"]["reason"] == "scenario_budget"
    assert monotonic() - started < 1
