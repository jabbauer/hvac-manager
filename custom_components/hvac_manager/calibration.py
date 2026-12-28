"""Chronological, stage-specific furnace experiments for the Shadow simulator."""

from dataclasses import dataclass, replace
from itertools import groupby
from math import ceil, sqrt
from statistics import mean, median

import numpy as np

from .model import Building, Model, advance, train
from .stage_recovery import MAX_GAP, MIN_WINDOW, WARMUP, verified_stage

TRAIN_MIN = 12
RARE_TRAIN_MIN = 2
HOLDOUT_MIN = 3
APPLICABILITY = 10.0
STAGES = (1, 2)


@dataclass(frozen=True)
class Calibration:
    approach: str
    gap: float
    stages: tuple
    baseline: Model
    terms: dict

    def heat(self, stage, air, outdoor, elapsed):
        if (
            stage not in self.stages
            or elapsed < WARMUP.total_seconds() / 60
            or abs(air - outdoor - self.gap) > APPLICABILITY
        ):
            return None
        baseline = self.baseline.thermal
        if self.approach == "residual":
            field = "small" if stage == 1 else "large"
            return {
                **baseline,
                field: baseline.get(field, 0.0) + self.terms[stage],
            }
        return self.terms


def windows(call, gap=None):
    """Verified contiguous post-warm-up spans and clean post-call observations."""
    warm = call["start"] + WARMUP.total_seconds()
    end = call["end"]

    def assign(pair):
        left, right = pair
        dt = right["at"] - left["at"]
        if (
            not left["valid"]
            or not right["valid"]
            or not 0 < dt <= MAX_GAP.total_seconds()
            or gap is not None
            and any(
                abs(point["air"] - point["outdoor"] - gap) > APPLICABILITY
                for point in pair
            )
        ):
            return None
        if left["at"] >= end + WARMUP.total_seconds() and left["action"] in (
            "idle",
            "off",
            "fan",
        ):
            return 0
        if warm <= left["at"] < end:
            stage = verified_stage(left)
            return stage if stage == verified_stage(right) else None
        return None

    points = call["points"]
    groups = []
    for stage, contiguous in groupby(zip(points, points[1:]), key=assign):
        group = tuple(contiguous)
        if (
            stage == 0
            or stage is not None
            and group[-1][1]["at"] - group[0][0]["at"] >= MIN_WINDOW.total_seconds()
        ):
            groups.append((stage, group))
    return groups


def features(point, stage):
    return {
        "outdoor": point["outdoor"] - point["air"],
        "slow": point["slow"] - point["air"],
        "small": float(stage == 1),
        "large": float(stage == 2),
    }


def fitted_terms(grouped, stages, expired):
    names = (
        "outdoor",
        "slow",
        *("small" if stage == 1 else "large" for stage in stages),
    )
    x, y, weights = [], [], []
    for groups in grouped:
        if expired():
            return None
        pairs = [
            (stage, left, right)
            for stage, group in groups
            if stage == 0 or stage in stages
            for left, right in group
        ]
        total_hours = sum((right["at"] - left["at"]) / 3600 for _, left, right in pairs)
        for stage, left, right in pairs:
            dt = (right["at"] - left["at"]) / 3600
            row = features(left, stage)
            x.append([1.0, *(row[name] for name in names)])
            y.append((right["air"] - left["air"]) / dt)
            weights.append(sqrt(dt / total_hours))
    if len(x) <= len(names) + 1:
        return None
    weight = np.asarray(weights)
    coefficients, _, rank, _ = np.linalg.lstsq(
        np.asarray(x) * weight[:, None], np.asarray(y) * weight, rcond=None
    )
    if rank != len(coefficients) or any(value < 0 for value in coefficients[1:]):
        return None
    terms = dict(zip(("intercept", *names), map(float, coefficients), strict=True))
    if stages == STAGES and terms["large"] < terms["small"]:
        return None
    return terms


def residual_terms(grouped, baseline, stages, expired):
    per_stage = {stage: [] for stage in stages}
    for groups in grouped:
        if expired():
            return None
        totals = {stage: [0.0, 0.0] for stage in stages}
        for stage, group in groups:
            if stage not in totals:
                continue
            first, last = group[0][0], group[-1][1]
            simulated = Building(first["air"], first["slow"])
            for left, right in group:
                simulated = advance(
                    baseline,
                    simulated,
                    (right["at"] - left["at"]) / 3600,
                    left["outdoor"],
                    None,
                    stage == 1,
                    stage == 2,
                )
            totals[stage][0] += last["air"] - simulated.air
            totals[stage][1] += (last["at"] - first["at"]) / 3600
        for stage, (error, hours) in totals.items():
            if hours:
                per_stage[stage].append(error / hours)
    return {
        stage: median(rows) * len(rows) / (len(rows) + 10)
        for stage, rows in per_stage.items()
    }


def replay_call(call, baseline, profile=None):
    points = call["points"]
    first = points[0]
    nominal = conservative = Building(first["air"], first["slow"])
    errors, nominal_deadline, conservative_deadline, covered = [], [], [], []
    exposure = dict.fromkeys(STAGES, 0.0)
    target = first["target"]
    for left, right in zip(points, points[1:]):
        hours = (right["at"] - left["at"]) / 3600
        if (
            not 0 < hours <= MAX_GAP.total_seconds() / 3600
            or not left["valid"]
            or not right["valid"]
        ):
            return None
        stage = verified_stage(left)
        heating = left["action"] == "heating"
        if left["target"] != target and left["at"] < call["end"]:
            return None
        elapsed = (left["at"] - call["start"]) / 60
        adjusted = lower_adjusted = None
        if profile and stage in profile.stages and stage == verified_stage(right):
            adjusted = profile.heat(stage, nominal.air, left["outdoor"], elapsed)
            lower_adjusted = profile.heat(
                stage, conservative.air, left["outdoor"], elapsed
            )
            # Observed temperatures qualify the validation vote without
            # steering either prediction.
            if (
                adjusted is not None
                and lower_adjusted is not None
                and all(
                    abs(point["air"] - point["outdoor"] - profile.gap) <= APPLICABILITY
                    for point in (left, right)
                )
            ):
                exposure[stage] += right["at"] - left["at"]

        def advance_replay(state, lower, terms):
            # Unknown stages and opening warm-up retain the clean baseline.
            # The unknown call-size bucket uses predicted, not observed, air.
            size = stage or (2 if target is not None and target - state.air >= 2 else 1)
            if terms is None and "large" not in baseline.thermal:
                size = 1
            return advance(
                baseline,
                state,
                hours,
                left["outdoor"],
                None,
                heating and size == 1,
                heating and size == 2,
                conservative=lower,
                thermal=terms,
            )

        nominal = advance_replay(nominal, False, adjusted)
        conservative = advance_replay(conservative, True, lower_adjusted)
        errors.append(nominal.air - right["air"])
        if target is not None and right["at"] >= call["end"]:
            nominal_deadline.append(nominal.air)
            conservative_deadline.append(conservative.air)
            covered.append(conservative.air <= right["air"] + 0.05)
    if not errors or not nominal_deadline:
        return None
    return {
        "mae": mean(map(abs, errors)),
        "bias": mean(errors),
        "deadline_miss": any(abs(temp - target) > 1 for temp in nominal_deadline),
        "conservative_miss": any(
            abs(temp - target) > 1 for temp in conservative_deadline
        ),
        "covered": all(covered),
        "exposure": exposure,
    }


def score_calls(calls, baseline, profile, expired):
    scores = {}
    for call in calls:
        if expired():
            return None
        score = replay_call(call, baseline, profile)
        if score is not None:
            scores[call["id"]] = score
    return scores


def summarize(rows):
    n = len(rows)
    if not n:
        return None
    coverage = mean(row["covered"] for row in rows)
    z2 = 1.96**2
    center = (coverage + z2 / (2 * n)) / (1 + z2 / n)
    half = 1.96 * sqrt(coverage * (1 - coverage) / n + z2 / (4 * n**2)) / (1 + z2 / n)
    return {
        "calls": n,
        "mae": mean(row["mae"] for row in rows),
        "bias": mean(row["bias"] for row in rows),
        "coverage": coverage,
        "coverage_95": (max(0.0, center - half), min(1.0, center + half)),
        "deadline_misses": sum(row["deadline_miss"] for row in rows),
        "conservative_misses": sum(row["conservative_miss"] for row in rows),
    }


def improves(adjusted, baseline):
    return (
        baseline["mae"] > 0
        and adjusted["mae"] <= 0.9 * baseline["mae"]
        and adjusted["deadline_misses"] <= baseline["deadline_misses"]
        and adjusted["conservative_misses"] <= baseline["conservative_misses"]
    )


def stage_effect(stage, adjusted, ablated, reference):
    # Each matched full call supplies one vote, regardless of how many windows
    # exercised this adjustment. The other stage uses the same policy in both arms.
    ids = [
        key
        for key, score in adjusted.items()
        if key in ablated and score["exposure"][stage] >= MIN_WINDOW.total_seconds()
    ]
    with_stage = summarize([adjusted[key] for key in ids])
    without_stage = summarize([ablated[key] for key in ids])
    if not ids:
        reason = "no_eligible_exposure"
    elif len(ids) < (1 if stage == 2 else HOLDOUT_MIN):
        reason = "insufficient_holdout_exposure"
    else:
        reason = (
            None
            if improves(with_stage, without_stage)
            else "stage_holdout_did_not_improve"
        )
    return {
        "calls": len(ids),
        "exposed_minutes": sum(adjusted[key]["exposure"][stage] for key in ids) / 60,
        "adjusted": with_stage,
        "ablated": without_stage,
        "baseline": summarize([reference[key] for key in ids]),
        "reason": reason,
    }


def validate_profile(holdout, baseline, profile, raw, expired):
    singles, effects, choices = {}, {}, []
    raw_summary = summarize(list(raw.values()))
    for stage in profile.stages:
        single = replace(profile, stages=(stage,))
        replay = score_calls(holdout, baseline, single, expired)
        if replay is None:
            return None
        singles[stage] = replay
        effect = effects[stage] = stage_effect(stage, replay, raw, raw)
        summary = summarize(list(replay.values()))
        if (
            effect["reason"] is None
            and summary
            and (
                improves(summary, raw_summary)
                or (
                    stage == 2
                    and effect["calls"] < HOLDOUT_MIN
                    and summary["mae"] <= raw_summary["mae"]
                    and summary["deadline_misses"] <= raw_summary["deadline_misses"]
                    and summary["conservative_misses"]
                    <= raw_summary["conservative_misses"]
                )
            )
        ):
            choices.append((single, summary, {stage: effect}))
    if len(effects) == 2 and all(
        effect["reason"] is None for effect in effects.values()
    ):
        replay = score_calls(holdout, baseline, profile, expired)
        if replay is None:
            return None
        first, second = profile.stages
        joint = {
            first: stage_effect(first, replay, singles[second], raw),
            second: stage_effect(second, replay, singles[first], raw),
        }
        summary = summarize(list(replay.values()))
        for stage, effect in joint.items():
            effects[stage]["joint_ablation"] = effect
        if (
            all(effect["reason"] is None for effect in joint.values())
            and summary
            and improves(summary, raw_summary)
        ):
            choices.append((profile, summary, joint))
    chosen = min(
        choices, key=lambda item: (item[1]["mae"], -len(item[0].stages)), default=None
    )
    return chosen, effects


def calibrate(calls, observations, *, gap, as_of, source, expired=lambda: False):
    """Fit from a bounded local cohort, with the split made before any fit."""
    recorded = sorted(
        (
            call
            for call in calls
            if call["source"] == source and call["points"][-1]["at"] < as_of
        ),
        key=lambda call: call["start"],
    )
    detail = {
        "status": "inactive",
        "reason": "insufficient_independent_calls",
        "recorded_calls": len(recorded),
        "training_calls": {"1": 0, "2": 0},
        "holdout_calls": 0,
        "applicability": (gap - APPLICABILITY, gap + APPLICABILITY),
    }
    clean = [call for call in recorded if call["complete"] and len(call["points"]) >= 2]
    if not clean:
        return None, detail
    split = len(clean) - ceil(len(clean) / 4)
    cutoff = clean[split]["start"]

    def local(call):
        start = call["points"][0]
        return (
            start["valid"]
            and abs(start["air"] - start["outdoor"] - gap) <= APPLICABILITY
        )

    training = [
        call
        for call in clean[:split]
        if call["points"][-1]["at"] < cutoff and local(call)
    ]
    holdout = [call for call in clean[split:] if local(call)]
    detail.update(holdout_calls=len(holdout), holdout_start=cutoff)
    grouped = []
    counts = {stage: 0 for stage in STAGES}
    for call in training:
        if expired():
            return None, {**detail, "reason": "calibration_budget"}
        groups = windows(call, gap)
        grouped.append(groups)
        for stage in set(stage for stage, _ in groups) & set(STAGES):
            counts[stage] += 1
    detail["training_calls"] = {str(stage): n for stage, n in counts.items()}
    detail["holdout_stage_calls"] = dict.fromkeys(map(str, STAGES), 0)
    stages = tuple(
        stage
        for stage in STAGES
        if counts[stage] >= (RARE_TRAIN_MIN if stage == 2 else TRAIN_MIN)
    )
    sparse = 2 in stages and counts[2] < TRAIN_MIN
    detail["rare_stage_2"] = sparse
    detail["minimum_training_calls"] = {"1": TRAIN_MIN, "2": RARE_TRAIN_MIN}
    detail["stage_status"] = {
        str(stage): "insufficient_training_calls"
        for stage in STAGES
        if stage not in stages
    }
    detail["future_automatic_sample_gate"] = dict.fromkeys(map(str, STAGES), False)
    if not stages:
        return None, detail
    sources = {call["sample_source"] for call in training}
    prior = [
        row
        for row in observations
        if row["time"] < cutoff
        and row.get("source") in sources
        and row.get("valid")
        and abs(row["air"] - row["outdoor"] - gap) <= APPLICABILITY
    ]
    baseline = train(Model(), prior)
    if not baseline.supports("heat"):
        return None, {**detail, "reason": "insufficient_training_only_baseline"}
    raw = score_calls(holdout, baseline, None, expired)
    if not raw:
        return None, {
            **detail,
            "reason": "calibration_budget" if expired() else "unusable_holdout",
        }
    validation = {"baseline": {"all": summarize(list(raw.values()))}}
    detail["training_baseline"] = dict(baseline.thermal)
    detail["candidate_terms"] = {}
    detail["stage_validation"] = {}
    validated = []
    for approach, fit in (
        ("residual", lambda: residual_terms(grouped, baseline, stages, expired)),
        ("verified", lambda: fitted_terms(grouped, fit_stages, expired)),
    ):
        # Never fit a free multivariate high-fire model from a few calls.
        fit_stages = stages
        if sparse and approach == "verified":
            fit_stages = tuple(s for s in stages if s != 2)
            if not fit_stages:
                continue
        if (terms := fit()) is None:
            continue
        if approach == "residual":
            if sparse:
                # Simulated envelope losses and one residual vote per call.
                # Shrink toward the training model with two prior calls.
                small = baseline.thermal["small"]
                prior = baseline.thermal.get("large", 0.0)
                n = counts[2]
                estimate = prior + terms[2] * (n + 10) / (n + 2)
                terms[2] = max(small, min(2 * small, estimate)) - prior
            contributions = [
                baseline.thermal.get("small" if stage == 1 else "large", 0.0)
                + terms[stage]
                for stage in stages
            ]
            if min(contributions) < 0 or contributions != sorted(contributions):
                continue
        detail["candidate_terms"][approach] = {
            str(key): value for key, value in terms.items()
        }
        profile = Calibration(approach, gap, fit_stages, baseline, terms)
        evaluated = validate_profile(holdout, baseline, profile, raw, expired)
        if evaluated is None:
            break
        chosen, effects = evaluated
        detail["stage_validation"][approach] = {
            str(stage): effect for stage, effect in effects.items()
        }
        if chosen:
            selected, summary, matched = chosen
            validation[approach] = {
                "all": summary,
                **{str(stage): effect["adjusted"] for stage, effect in matched.items()},
            }
            validated.append((summary["mae"], selected, matched, effects))
    detail["validation"] = validation
    for stage in map(str, stages):
        attempted = [
            trial[stage]
            for trial in detail["stage_validation"].values()
            if stage in trial
        ]
        best_support = max(attempted, key=lambda effect: effect["calls"], default=None)
        if best_support:
            detail["holdout_stage_calls"][stage] = best_support["calls"]
            detail["stage_status"][stage] = (
                best_support["reason"] or "joint_or_full_call_gate"
            )
        else:
            detail["stage_status"][stage] = "no_valid_candidate_fit"
    if expired():
        return None, {**detail, "reason": "calibration_budget"}
    if not validated:
        return None, {**detail, "reason": "holdout_did_not_improve"}
    best = min(value for value, *_ in validated)
    _, selected, matched, tested = next(
        item for item in validated if item[0] <= best + 1e-9
    )
    for stage, effect in matched.items():
        validation["baseline"][str(stage)] = effect["baseline"]
        detail["holdout_stage_calls"][str(stage)] = effect["calls"]
    detail["stage_status"].update(
        {
            str(stage): (
                "active"
                if stage in matched
                else effect["reason"] or "joint_or_full_call_gate"
            )
            for stage, effect in tested.items()
        }
    )
    detail.update(
        status="active",
        reason=None,
        approach=selected.approach,
        applicable_stages=selected.stages,
    )
    chosen_scores = validation[selected.approach]
    detail["future_automatic_sample_gate"].update(
        {
            str(stage): counts[stage] >= 30
            and chosen_scores[str(stage)]["calls"] >= 30
            and chosen_scores[str(stage)]["coverage"] >= 0.9
            for stage in selected.stages
        }
    )
    return selected, detail
