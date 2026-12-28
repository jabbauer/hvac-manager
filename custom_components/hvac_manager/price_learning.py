"""As-of price forecasts and simulated-price replay for Shadow only."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from statistics import mean
from types import SimpleNamespace

from .comparison import economic_winner
from .const import CHICAGO
from .inputs import HOUR, hour, number

HORIZONS = (1, 2, 3, 4)
HOUR_SECONDS = 3600
MIN_PAIRS = 30
HOLDOUT_DAYS = 14
RETENTION = timedelta(days=90)
PENALTIES = (0.00001, 0.0001, 0.001, 0.01, 0.1, 1.0)
METHODS = ("decay", "day_ahead", "learned")


def local_time(stamp):
    return datetime.fromtimestamp(stamp, UTC).astimezone(CHICAGO)


def unambiguous(stamp):
    local = local_time(stamp)
    return local.replace(fold=0).utcoffset() == local.replace(fold=1).utcoffset()


def origin_supported(row):
    return (
        row.get("running") is not None
        and row.get("decay") is not None
        and row.get("da") is not None
        and row["hour"] <= row["decision_at"] < row["hour"] + HOUR_SECONDS
        and row["da_at"] <= row["decision_at"]
        and unambiguous(row["hour"])
    )


def paired_rows(rows, horizon, known_before, *, training):
    seconds = horizon * HOUR_SECONDS
    for start, origin in rows.items():
        end = start + seconds
        target = rows.get(end)
        if (
            target is None
            or target.get("da") is None
            or target.get("final_at", float("inf")) >= known_before
            or target["final_at"] < end + HOUR_SECONDS
            or not origin_supported(origin)
            or origin["decision_at"] >= known_before
            or target["da_at"] > origin["decision_at"]
            or not unambiguous(end)
            or local_time(start).utcoffset() != local_time(end).utcoffset()
            or training
            and not start + HOUR_SECONDS
            <= origin.get("final_at", float("inf"))
            < known_before
        ):
            continue
        yield origin, target


def ridge(pairs, penalty):
    samples = [
        (origin["final"] - origin["da"], row["final"] - row["da"])
        for origin, row in pairs
    ]
    result = sum(a * b for a, b in samples) / (sum(a * a for a, _ in samples) + penalty)
    return max(-1.0, min(1.0, result))


def forecast(method, horizon, da, running, origin_da, decay, betas):
    if method == "learned":
        return da + betas[horizon] * (running - origin_da)
    if method == "decay":
        return da + decay * 2**-horizon
    return da


def choose_penalty(training):
    # Expand the training prefix before the validation decisions. Label vintages
    # published during the fold cannot participate in its coefficient fit.
    folds = []
    for fraction in (0.6, 0.8):
        split = int(len(training) * fraction)
        boundary = training[split][0]["decision_at"]
        known = [
            (a, b)
            for a, b in training[:split]
            if max(a["final_at"], b["final_at"]) < boundary
        ]
        held = training[split : split + max(1, len(training) // 5)]
        if known and held:
            folds.append((known, held))

    def error(penalty):
        return sum(
            abs(
                row["final"]
                - (row["da"] + coefficient * (origin["running"] - origin["da"]))
            )
            for known, held in folds
            for coefficient in (ridge(known, penalty),)
            for origin, row in held
        )

    return min(PENALTIES, key=error) if folds else PENALTIES[-1]


def trace_prices(snapshot, origin, betas):
    """Retain current and beyond-four-hour production prices in Shadow."""
    if (
        not origin
        or not origin_supported(origin)
        or origin["decision_at"] > snapshot.now.timestamp()
        or hour(snapshot.now).timestamp() != origin["hour"]
    ):
        return snapshot
    start = hour(snapshot.now)
    slots = []
    for slot in snapshot.forecasts:
        horizon = int((slot.start - start) / HOUR)
        if (
            horizon in betas
            and slot.da is not None
            and slot.price is not None
            and slot.price_quality in ("day-ahead", "revised day-ahead")
            and unambiguous(slot.start.timestamp())
            and slot.start.astimezone(CHICAGO).utcoffset()
            == snapshot.now.astimezone(CHICAGO).utcoffset()
        ):
            price = forecast(
                "learned",
                horizon,
                slot.da,
                origin["running"],
                origin["da"],
                origin["decay"],
                betas,
            )
            slot = replace(slot, price=price, price_quality="Shadow learned estimate")
        slots.append(slot)
    forecasts = tuple(slots)
    return (
        snapshot
        if forecasts == snapshot.forecasts
        else replace(snapshot, forecasts=forecasts)
    )


def reprice(profile, prices):
    total = 0.0
    for stamp, kwh, gas in profile["usage"]:
        price = prices.get(stamp)
        if gas is None or kwh is None or kwh != 0 and price is None:
            return None
        total += gas + (kwh * price if kwh else 0.0)
    return total


def settled_episode(episode, rows, as_of):
    """Check that every applicable expenditure can be replayed as of the cutoff."""
    origin = episode["origin"]
    if not origin_supported(origin) or not origin["decision_at"] <= episode["at"] < min(
        as_of, origin["hour"] + HOUR_SECONDS
    ):
        return None
    profiles = episode["profiles"]
    if not profiles or profiles[0]["name"] != "reference":
        return None
    issued = {stamp: production for stamp, production, _, _ in episode["prices"]}
    final = {}
    for profile in profiles:
        if not profile["usage"]:
            return None
        for stamp, kwh, gas in profile["usage"]:
            if number(kwh) is None or number(gas) is None:
                return None
            if not kwh or stamp in final:
                continue
            row = rows.get(stamp, {})
            if (
                number(issued.get(stamp)) is None
                or number(row.get("final")) is None
                or not stamp + HOUR_SECONDS <= row.get("final_at", float("inf")) < as_of
                or not unambiguous(stamp)
            ):
                return None
            final[stamp] = row["final"]
    return final


def replay_episode(episode, rows, betas, as_of):
    if (final := settled_episode(episode, rows, as_of)) is None:
        return None
    return score_episode(episode, final, betas)


def score_episode(episode, final, betas):
    origin = episode["origin"]
    profiles = episode["profiles"]
    realized = {profile["name"]: reprice(profile, final) for profile in profiles}
    outcomes = {}
    for method in METHODS:
        curve = {}
        for stamp, production, da, quality in episode["prices"]:
            horizon = (stamp - origin["hour"]) // HOUR_SECONDS
            if (
                method != "decay"
                and horizon in betas
                and da is not None
                and production is not None
                and quality in ("day-ahead", "revised day-ahead")
                and unambiguous(stamp)
                and local_time(stamp).utcoffset()
                == local_time(origin["hour"]).utcoffset()
            ):
                production = forecast(
                    method,
                    horizon,
                    da,
                    origin["running"],
                    origin["da"],
                    origin["decay"],
                    betas,
                )
            curve[stamp] = production
        candidates = []
        for profile in profiles:
            expenditure = reprice(profile, curve)
            if expenditure is None:
                return None
            candidates.append(
                SimpleNamespace(
                    name=profile["name"],
                    cost=expenditure,
                    savings=0.0,
                    comfort_deviation=profile["comfort"],
                    transitions=profile["transitions"],
                    missed=not profile["ready"],
                )
            )
        winner = economic_winner(candidates)
        outcomes[method] = (realized[winner.name], winner.missed)
    return outcomes


def validate_prices(hourly, episodes, as_of, expired=lambda: False):
    rows = {row["hour"]: row for row in hourly if row["da_at"] < as_of}
    report = {
        "status": "inactive",
        "reason": "insufficient_held_out_price_days",
        "hours": len(rows),
        "training_pairs": {},
        "held_out_days": 0,
        "replayed_days": 0,
    }
    pairs = {h: list(paired_rows(rows, h, as_of, training=False)) for h in HORIZONS}
    pair_days = set.intersection(
        *(
            {local_time(a["hour"]).date() for a, _ in series}
            for series in pairs.values()
        )
    )
    if len(pair_days) < HOLDOUT_DAYS or expired():
        return {}, report
    mature = {}
    for episode in sorted(episodes, key=lambda entry: entry["at"]):
        if expired():
            return {}, {**report, "reason": "price_validation_budget"}
        day = local_time(episode["at"]).date()
        if (
            day not in mature
            and (final := settled_episode(episode, rows, as_of)) is not None
        ):
            mature[day] = (episode, final)
    days = sorted(pair_days & mature.keys())
    report.update(mature_episode_days=len(mature), matched_mature_days=len(days))
    if len(days) < HOLDOUT_DAYS:
        return {}, {**report, "reason": "insufficient_matched_simulation_days"}
    selected = days[-HOLDOUT_DAYS:]
    selected_days = set(selected)
    split = selected[0]
    cutoff = datetime.combine(split, datetime.min.time(), tzinfo=CHICAGO).timestamp()
    report["held_out_days"] = HOLDOUT_DAYS
    report["holdout_start"] = cutoff
    report["validation_dates"] = [day.isoformat() for day in selected]
    betas, penalties, errors = {}, {}, {method: [] for method in METHODS}
    horizons = {}
    for h in HORIZONS:
        if expired():
            return {}, {**report, "reason": "price_validation_budget"}
        training = sorted(
            paired_rows(rows, h, cutoff, training=True),
            key=lambda pair: pair[0]["hour"],
        )
        report["training_pairs"][str(h)] = len(training)
        holdout = [
            (a, b) for a, b in pairs[h] if local_time(a["hour"]).date() in selected_days
        ]
        held_days = {local_time(a["hour"]).date() for a, _ in holdout}
        if len(training) < MIN_PAIRS or len(held_days) < HOLDOUT_DAYS:
            return {}, {**report, "reason": "insufficient_matched_price_pairs"}
        penalties[h] = choose_penalty(training)
        betas[h] = ridge(training, penalties[h])
        metrics = {}
        for method in METHODS:
            residuals = [
                abs(
                    b["final"]
                    - forecast(
                        method, h, b["da"], a["running"], a["da"], a["decay"], betas
                    )
                )
                for a, b in holdout
            ]
            errors[method].extend(residuals)
            metrics[method] = mean(residuals)
        horizons[str(h)] = {
            "pairs": len(holdout),
            "days": len(held_days),
            "mae": metrics,
        }
    report.update(
        betas={str(h): b for h, b in betas.items()},
        penalties={str(h): p for h, p in penalties.items()},
        by_horizon=horizons,
        mae={method: mean(values) for method, values in errors.items()},
    )
    outcomes = {method: [] for method in METHODS}
    for day in selected:
        if expired():
            return {}, {**report, "reason": "price_validation_budget"}
        episode, final = mature[day]
        score = score_episode(episode, final, betas)
        if score is None:
            return {}, {**report, "reason": "incomplete_matched_simulation"}
        for method in METHODS:
            outcomes[method].append(score[method])
    report["replayed_days"] = len(selected)
    report["realized_cost"] = {m: sum(cost for cost, _ in outcomes[m]) for m in METHODS}
    report["deadline_misses"] = {
        m: sum(missed for _, missed in outcomes[m]) for m in METHODS
    }
    if (
        report["mae"]["learned"] >= report["mae"]["decay"]
        or report["realized_cost"]["learned"] >= report["realized_cost"]["decay"]
        or report["deadline_misses"]["learned"] > report["deadline_misses"]["decay"]
    ):
        return {}, {**report, "reason": "price_holdout_did_not_improve"}
    return betas, {**report, "status": "active", "reason": None}


def collect_hour(
    history, now, da, running, decay, count, finalized, *, masked=False, revoked=()
):
    """An additive archive. Existing accounting/effective tariff precedence is untouched."""
    stamp = now.timestamp()
    start = hour(now).timestamp()
    if history.get("pruned") != start:
        history["pruned"] = start
        cutoff = stamp - RETENTION.total_seconds()
        for key, item in tuple(history["hours"].items()):
            if item["hour"] < cutoff:
                del history["hours"][key]
    rows = history["hours"]
    changed = False
    for target in revoked:
        if target >= start and rows.pop(str(int(target)), None) is not None:
            changed = True
    if not masked:
        for when, price in da.items():
            target = when.timestamp()
            if (
                start <= target <= start + 36 * HOUR_SECONDS
                and unambiguous(target)
                and number(price) is not None
            ):
                key = str(int(target))
                if rows.get(key, {}).get("da") is None:
                    rows[key] = {
                        **rows.get(key, {}),
                        "hour": target,
                        "da": price,
                        "da_at": stamp,
                    }
        current = rows.get(str(int(start)))
        if (
            current is not None
            and current.get("da") is not None
            and 1 <= (count or 0) < 12
            and running is not None
            and decay is not None
            and "decision_at" not in current
        ):
            rows[str(int(start))] = {
                **current,
                "running": running,
                "decay": decay,
                "decision_at": stamp,
            }
    for when, settlement in finalized.items():
        target = when.timestamp()
        key = str(int(target))
        if (item := rows.get(key)) is not None and target < start:
            value, provenance = settlement
            if provenance.startswith("finalized supply") and number(value) is not None:
                if (
                    value != item.get("final")
                    or item.get("label_source") == "last_average"
                ):
                    rows[key] = {
                        **item,
                        "final": value,
                        "final_at": stamp,
                        "label_source": "verified",
                        "blocked": False,
                    }
                    changed = True
            else:
                rows[key] = {
                    key: value
                    for key, value in item.items()
                    if key not in ("final", "final_at", "label_source")
                } | {"blocked": True}
                changed = True
    return changed


def preview_prices(hourly, now, expired=lambda: False):
    """Fit an observation-only challenger even before enough economic replays exist."""
    rows = {r["hour"]: r for r in hourly if r["da_at"] < now}
    result = {
        "close_hours": sum(r.get("final_at", now) < now for r in rows.values()),
        "forecast_status": "collecting",
    }
    pairs = {h: list(paired_rows(rows, h, now, training=False)) for h in HORIZONS}
    days = sorted(
        set.intersection(
            *(
                {local_time(a["hour"]).date() for a, _ in group}
                for group in pairs.values()
            )
        )
    )
    days = [day for day in days if day < local_time(now).date()]
    if len(days) < 4:
        return result
    selected = days[-3:]
    cutoff = datetime.combine(
        selected[0], datetime.min.time(), tzinfo=CHICAGO
    ).timestamp()
    betas = {}
    errors = {m: [] for m in METHODS}
    for h in HORIZONS:
        if expired():
            return result
        train = sorted(
            paired_rows(rows, h, cutoff, training=True),
            key=lambda pair: pair[0]["hour"],
        )
        if len(train) < MIN_PAIRS:
            return result
        betas[h] = ridge(train, choose_penalty(train))
        for a, b in pairs[h]:
            if local_time(a["hour"]).date() not in selected:
                continue
            for m in METHODS:
                predicted = forecast(
                    m, h, b["da"], a["running"], a["da"], a["decay"], betas
                )
                errors[m].append(abs(predicted - b["final"]))
    mae = {m: mean(e) for m, e in errors.items()}
    result.update(
        forecast_status="preview"
        if mae["learned"] < mae["decay"]
        else "decay_preferred",
        preview_mae=mae,
        preview_days=len(selected),
        preview_pairs=len(errors["learned"]),
        preview_dates=[day.isoformat() for day in selected],
        preview_betas={str(h): b for h, b in betas.items()},
    )
    return result
