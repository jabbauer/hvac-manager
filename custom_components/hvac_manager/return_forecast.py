"""Chronological, resident-specific arrival quantiles for return observation."""

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from statistics import median

from .const import CHICAGO
from .presence import civil_occurrence
from .return_learning import RETENTION

COHORTS = (90, 180)
MIN_DATES = 8
MIN_EFFECTIVE_SAMPLE = 6
RECENT_DAYS = 35
MIN_RECENT_DATES = 2
HALF_LIFE_DAYS = 42
MAX_UNCERTAIN_WEIGHT = 0.20
MAX_WINDOW_MINUTES = 150
MAX_SHIFT_MINUTES = 60
PLANNER_HORIZON = timedelta(hours=36)


@dataclass(frozen=True)
class Forecast:
    reason: str | None
    cohort_minutes: int | None = None
    dates: int = 0
    matched_dates: int = 0
    effective_sample_size: float = 0.0
    recent_dates: int = 0
    unresolved_dates: int = 0
    passed_dates: int = 0
    long_dates: int = 0
    long_weight: float = 0.0
    unresolved_weight: float = 0.0
    q10: datetime | None = None
    q25: datetime | None = None
    q50: datetime | None = None
    q90: datetime | None = None
    deadline: datetime | None = None
    window_minutes: float | None = None
    drift_minutes: float | None = None
    dst_adjustments: tuple[str, ...] = ()

    @property
    def typical(self):
        return self.q50


@dataclass(frozen=True)
class ReturnSample:
    day: date
    civil_minutes: float
    arrival: datetime
    weight: float
    adjustment: str | None


def local_minutes(local):
    return (
        local.hour * 60
        + local.minute
        + local.second / 60
        + local.microsecond / 60_000_000
    )


def occurrence(day, civil_minutes):
    local = datetime.combine(day, time()) + timedelta(minutes=civil_minutes)
    return civil_occurrence(local.date(), local.time().isoformat())


def weighted_quantile(ordered, fraction):
    threshold = sum(sample.weight for sample in ordered) * fraction
    running = 0.0
    for sample in ordered:
        running += sample.weight
        if running >= threshold:
            return sample.arrival
    return ordered[-1].arrival


def asymmetric_loss(deadline, arrival):
    minutes_late = (
        deadline.astimezone(UTC) - arrival.astimezone(UTC)
    ).total_seconds() / 60
    return 3 * max(minutes_late, 0) + max(-minutes_late, 0)


def first_daily_matches(history, minute, width):
    matches = {}
    # Recorder-only dates never enter coverage or the training cohort.
    for day, episode in sorted(history, key=lambda item: item[1].departure):
        if abs(local_minutes(episode.departure.astimezone(CHICAGO)) - minute) <= width:
            matches.setdefault(day, episode)
    return matches


def sample_cohort(history, today, minute, departure, now, width):
    finite, long, unresolved, passed = [], [], [], 0
    for day, episode in first_daily_matches(history, minute, width).items():
        weight = 2 ** (-(today - day).days / HALF_LIFE_DAYS)
        if episode.quality != "verified" or episode.arrival is None:
            unresolved.append(weight)
            continue
        arrival = episode.arrival.astimezone(UTC)
        if not episode.departure < arrival <= episode.known:
            unresolved.append(weight)
            continue
        if arrival - episode.departure > PLANNER_HORIZON:
            long.append((day, weight))
            continue
        local = arrival.astimezone(CHICAGO)
        civil_minutes = (local.date() - day).days * 1_440 + local_minutes(local)
        projected, adjustment = occurrence(today, civil_minutes)
        if projected > departure + PLANNER_HORIZON:
            long.append((day, weight))
            continue
        if projected <= now:
            passed += 1
            continue
        finite.append(ReturnSample(day, civil_minutes, projected, weight, adjustment))
    finite_weight = sum(sample.weight for sample in finite)
    pending_weight = sum(unresolved)
    long_weight = sum(weight for _, weight in long)
    known_weight = finite_weight + long_weight
    report = Forecast(
        reason=None,
        cohort_minutes=width,
        dates=len(finite),
        matched_dates=len(finite) + len(long) + len(unresolved) + passed,
        effective_sample_size=(
            finite_weight**2 / sum(sample.weight**2 for sample in finite)
            if finite
            else 0.0
        ),
        recent_dates=sum((today - sample.day).days <= RECENT_DAYS for sample in finite),
        unresolved_dates=len(unresolved),
        passed_dates=passed,
        long_dates=len(long),
        long_weight=long_weight / known_weight if known_weight else 0.0,
        unresolved_weight=(
            pending_weight / (known_weight + pending_weight) if pending_weight else 0.0
        ),
        dst_adjustments=tuple(
            sorted({sample.adjustment for sample in finite if sample.adjustment})
        ),
    )
    if report.long_weight > MAX_UNCERTAIN_WEIGHT:
        return replace(report, reason="long_absence_weight"), finite
    if report.dates < MIN_DATES:
        return replace(report, reason="insufficient_dates"), finite
    if report.effective_sample_size < MIN_EFFECTIVE_SAMPLE:
        return replace(report, reason="low_effective_sample"), finite
    if report.recent_dates < MIN_RECENT_DATES:
        return replace(report, reason="insufficient_recent_dates"), finite
    if (long_weight + pending_weight) / (
        known_weight + pending_weight
    ) > MAX_UNCERTAIN_WEIGHT:
        return replace(report, reason="unresolved_coverage"), finite
    return report, finite


def predict(episodes, resident, generation, departure, now):
    """Fit only rows available before this decision and condition on remaining away."""
    departure, now = departure.astimezone(UTC), now.astimezone(UTC)
    if now < departure:
        return Forecast("before_departure")
    if now - departure >= PLANNER_HORIZON:
        return Forecast("horizon_elapsed")
    local = departure.astimezone(CHICAGO)
    today, minute = local.date(), local_minutes(local)
    history = []
    for row in episodes:
        if (
            row.quality == "provisional"
            # A sub-grace outing never became an absence. It must not consume
            # the one daily vote before a subsequent verified commute.
            or (row.quality == "rejected" and row.reason == "short_absence")
            or row.resident != resident
            or row.generation != generation
            or not departure - RETENTION <= row.departure < departure
            or row.known >= now
            or row.weekday != today.weekday()
        ):
            continue
        day = row.departure.astimezone(CHICAGO).date()
        if day < today and day.weekday() == today.weekday():
            history.append((day, row))

    report, finite = sample_cohort(history, today, minute, departure, now, COHORTS[0])
    if report.reason:
        report, finite = sample_cohort(
            history, today, minute, departure, now, COHORTS[1]
        )
    if report.reason:
        return report
    ordered = sorted(finite, key=lambda sample: sample.arrival)
    q10, q25, q50, q90 = (
        weighted_quantile(ordered, fraction) for fraction in (0.1, 0.25, 0.5, 0.9)
    )
    chronological = sorted(finite, key=lambda sample: sample.day)
    shift = abs(
        median(sample.civil_minutes for sample in chronological[-3:])
        - median(sample.civil_minutes for sample in chronological[-8:-3])
    )
    width = (q90 - q10).total_seconds() / 60
    report = replace(
        report,
        q10=q10,
        q25=q25,
        q50=q50,
        q90=q90,
        window_minutes=width,
        drift_minutes=shift,
    )
    if width > MAX_WINDOW_MINUTES:
        return replace(report, reason="wide_window")
    if shift > MAX_SHIFT_MINUTES:
        return replace(report, reason="schedule_shift")

    local_q25 = q25.astimezone(CHICAGO)
    rounded = local_q25.time().replace(
        minute=local_q25.minute // 15 * 15,
        second=0,
        microsecond=0,
    )
    deadline, adjustment = civil_occurrence(local_q25.date(), rounded.isoformat())
    if deadline <= now:
        return replace(report, reason="deadline_elapsed")
    return replace(
        report,
        deadline=deadline,
        dst_adjustments=tuple(sorted({*report.dst_adjustments, adjustment}))
        if adjustment
        else report.dst_adjustments,
    )
