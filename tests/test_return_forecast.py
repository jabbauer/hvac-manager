"""Synthetic chronology, quantile and abstention checks for return predictions."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from math import isclose

import pytest

from custom_components.hvac_manager.const import CHICAGO
from custom_components.hvac_manager.presence import civil_occurrence
from custom_components.hvac_manager.return_forecast import (
    ReturnSample,
    asymmetric_loss,
    predict,
    weighted_quantile,
)
from custom_components.hvac_manager.return_learning import episode

MONDAY = date(2026, 12, 14)
MINUTE = timedelta(minutes=1)
RESIDENT = "synthetic"
GENERATION = 1


def at(day, hhmm, next_day=0):
    return civil_occurrence(day + timedelta(days=next_day), hhmm)[0]


def observations(
    returns,
    *,
    today=MONDAY,
    depart="08:00",
    first_week=1,
    return_day=0,
    quality="verified",
):
    rows = []
    for week, arrival_time in enumerate(returns, first_week):
        day = today - timedelta(weeks=week)
        arrival = at(day, arrival_time, return_day) if arrival_time else None
        rows.append(
            episode(
                RESIDENT,
                GENERATION,
                at(day, depart),
                arrival,
                (arrival or at(day, depart)) + 5 * MINUTE,
                quality,
            )
        )
    return rows


def forecast(rows, *, today=MONDAY, depart="08:00", when="08:15", next_day=0):
    return predict(
        rows, RESIDENT, GENERATION, at(today, depart), at(today, when, next_day)
    )


def test_equal_weight_worked_example_and_asymmetric_loss():
    returns = ("16:50", "17:05", "17:10", "17:20", "17:35", "17:45", "18:00", "18:15")
    samples = [
        ReturnSample(MONDAY, 0, at(MONDAY, arrival), 1, None) for arrival in returns
    ]
    assert weighted_quantile(samples, 0.25) == at(MONDAY, "17:05")
    assert weighted_quantile(samples, 0.50) == at(MONDAY, "17:20")
    losses = [
        asymmetric_loss(at(MONDAY, candidate), at(MONDAY, "17:10"))
        for candidate in ("16:50", "17:00", "17:20")
    ]
    assert losses == [20, 10, 30]


def test_42_day_half_life_weighted_quartiles_and_rounding():
    rows = observations(["17:07", "17:14", "17:21", "17:28"] * 2)
    result = forecast(rows)
    weights = [2 ** (-(week * 7) / 42) for week in range(1, 9)]
    assert isclose(
        result.effective_sample_size, sum(weights) ** 2 / sum(w * w for w in weights)
    )
    assert (
        result.cohort_minutes == 90 and result.dates == 8 and result.recent_dates == 5
    )
    assert result.q10 == result.q25 == at(MONDAY, "17:07")
    assert result.q50 == result.typical == at(MONDAY, "17:14")
    assert result.q90 == at(MONDAY, "17:28")
    assert result.deadline == at(MONDAY, "17:00")


def test_first_matching_departure_and_180_minute_fallback():
    rows = observations(["13:00"] * 8, depart="05:45")
    rows += observations(["14:00"] * 8, depart="07:50")
    rows += observations(["14:15"] * 8, depart="08:05")
    narrow = forecast(rows)
    assert narrow.cohort_minutes == 90 and narrow.typical == at(MONDAY, "14:00")
    wide = forecast(rows[:8] + rows[8:11])
    assert wide.cohort_minutes == 180 and wide.typical == at(MONDAY, "13:00")
    assert narrow.dates == wide.dates == 8


def test_early_errands_remain_votes_until_arrivals_have_passed():
    rows = observations(["10:00", "10:05"] + ["17:00"] * 9)
    first = forecast(rows)
    later = forecast(rows, when="10:05")
    assert first.q10 == at(MONDAY, "10:00")
    assert first.reason == "wide_window" and first.deadline is None
    assert later.passed_dates == 2 and later.dates == 9
    assert later.q10 == later.deadline == at(MONDAY, "17:00")


def test_future_rows_same_day_other_weekday_resident_and_generation_never_enter_fit():
    rows = observations(["17:00"] * 8)
    cutoff = at(MONDAY, "08:15")
    exact = replace(rows[0], known=cutoff, arrival=cutoff - MINUTE)
    future = replace(rows[0], known=cutoff + MINUTE, arrival=cutoff)
    same_date = episode(
        RESIDENT,
        GENERATION,
        at(MONDAY, "06:30"),
        at(MONDAY, "08:00"),
        at(MONDAY, "08:10"),
        "verified",
    )
    non_matching = (
        exact,
        future,
        same_date,
        *observations(["08:45"] * 8, today=MONDAY + timedelta(days=1)),
        *(replace(row, generation=2, arrival=row.departure + MINUTE) for row in rows),
        *(
            replace(row, resident="another", arrival=row.departure + MINUTE)
            for row in rows
        ),
    )
    assert forecast(rows + list(non_matching)) == forecast(rows)
    assert forecast(rows[1:] + [exact, future]).dates == 7
    inconsistent = replace(rows[0], arrival=rows[0].known + MINUTE)
    bad = forecast(rows[1:] + [inconsistent])
    assert bad.reason == "insufficient_dates" and bad.unresolved_dates == 1


@pytest.mark.parametrize(
    ("returns", "first_week", "reason"),
    [
        (["17:00"] * 7, 1, "insufficient_dates"),
        (["17:00"] * 8, 6, "insufficient_recent_dates"),
        (["17:10"] * 3 + ["15:55"] * 5, 1, "schedule_shift"),
        (["17:45", "14:45"] * 4, 1, "wide_window"),
    ],
)
def test_sparse_stale_shift_or_competing_clusters_abstain(returns, first_week, reason):
    result = forecast(observations(returns, first_week=first_week))
    assert result.reason == reason and result.deadline is None


def test_effective_sample_rejects_weight_concentrated_in_two_recent_dates():
    rows = observations(["17:00"] * 2)
    rows += observations(["17:00"] * 6, first_week=20)
    result = forecast(rows)
    assert result.dates == 8 and result.recent_dates == 2
    assert result.effective_sample_size < 6 and result.reason == "low_effective_sample"


def test_unresolved_coverage_and_long_absences_cannot_support_suggestion():
    finite = observations(["17:00"] * 8, first_week=4)
    unresolved = observations([None] * 3, quality="rejected")
    result = forecast(finite + unresolved)
    assert result.dates == 8 and result.unresolved_dates == 3
    assert result.unresolved_weight > 0.2 and result.reason == "unresolved_coverage"
    long = observations(["23:00"] * 3, return_day=1)
    result = forecast(finite + long)
    assert result.long_dates == 3 and result.long_weight > 0.2
    assert result.reason == "long_absence_weight"
    sparse = forecast(finite[:7] + long[-1:])
    assert sparse.dates == 7 and sparse.long_dates == 1 and sparse.deadline is None
    assert sparse.reason == "insufficient_dates"


def test_overnight_return_midnight_and_noon_and_current_horizon():
    overnight = forecast(
        observations(["01:07"] * 8, depart="20:00", return_day=1),
        depart="20:00",
        when="00:15",
        next_day=1,
    )
    assert overnight.typical == at(MONDAY, "01:07", 1)
    assert overnight.deadline == at(MONDAY, "01:00", 1)
    noon = forecast(observations(["12:07"] * 8), when="11:55")
    assert noon.deadline == at(MONDAY, "12:00")
    elapsed = forecast(observations(["12:07"] * 8), when="12:03")
    assert elapsed.q25 == noon.q25 and elapsed.deadline is None
    assert elapsed.reason == "deadline_elapsed"
    beyond = forecast(observations(["19:00"] * 8), when="20:00", next_day=1)
    assert beyond.reason == "horizon_elapsed"
    projected_long = forecast(observations(["21:00"] * 8, depart="10:00", return_day=1))
    assert (
        projected_long.reason == "long_absence_weight"
        and projected_long.long_dates == 8
    )


@pytest.mark.parametrize(
    ("today", "arrival", "expected", "note"),
    [
        (date(2026, 3, 8), "02:15", "03:00 -0500", "after DST gap"),
        (date(2026, 11, 1), "01:37", "01:37 -0500", "DST fallback"),
    ],
)
def test_dst_projection_uses_existing_civil_time_helper(today, arrival, expected, note):
    result = forecast(
        observations([arrival] * 8, today=today, depart="00:30"),
        today=today,
        depart="00:30",
        when="00:45",
    )
    assert result.typical.tzinfo == UTC
    assert result.typical.astimezone(CHICAGO).strftime("%H:%M %z") == expected
    assert any(note in adjustment for adjustment in result.dst_adjustments)


def test_fallback_fold_removes_passed_projection_using_utc_not_wall_time():
    today = date(2026, 11, 1)
    rows = observations(["01:20"] * 8, today=today, depart="00:30")
    second_0110 = datetime(2026, 11, 1, 1, 10, tzinfo=CHICAGO, fold=1)
    result = predict(rows, RESIDENT, GENERATION, at(today, "00:30"), second_0110)
    assert result.passed_dates == 8
    assert result.reason == "insufficient_dates" and result.deadline is None


def test_provisional_recorder_preview_cannot_displace_verified_votes():
    verified = observations(["17:00"] * 8, first_week=4)
    imported = observations(["18:00"] * 3, quality="provisional")
    assert forecast(verified + imported) == forecast(verified)
