"""Evidence collection and the optional experiments inside the Shadow worker."""

from dataclasses import replace
from time import monotonic

from .calibration import calibrate
from .comparison import compare_schedules
from .inputs import HOUR, hour, weather_slot_usable
from .model import Building, advance
from .price_learning import (
    HOUR_SECONDS,
    RETENTION,
    collect_hour,
    local_time,
    trace_prices,
    validate_prices,
)
from .scenario_risk import joint_residuals, rank_scenarios


class ShadowEvidence:
    def __init__(self, history, scope):
        self.history = history
        self.scope = list(scope)
        self.previous = None
        self.thermal = None
        self.origin = None
        self.price_revision = 0

    def revision_key(self):
        calls = self.history.get("stage_calls", ())
        return (
            self.price_revision,
            calls[-1]["id"] if calls else None,
            (self.origin["hour"], self.origin["running"], self.origin["da"])
            if self.origin
            else None,
        )

    def data(self):
        data = self.history.get("shadow_experiments")
        if data is None or data.get("scope") != self.scope:
            data = {
                "scope": self.scope,
                "prices": {"hours": {}},
                "weather": {},
                "episodes": {},
            }
            self.history["shadow_experiments"] = data
        return data

    def observe(
        self,
        snap,
        model,
        slow,
        live,
        da,
        running,
        prices,
        finalized,
        observed_weather,
        revoked=(),
    ):
        if not live:
            self.previous = self.thermal = self.origin = None
            return
        data = self.data()
        changed = collect_hour(
            data["prices"],
            snap.now,
            da,
            running,
            prices.residual,
            prices.count,
            finalized,
            revoked=revoked,
        )
        self.price_revision += int(changed)
        now = snap.now.timestamp()
        start = hour(snap.now).timestamp()
        self.origin = None
        if (
            da.get(hour(snap.now)) is not None
            and running is not None
            and prices.residual is not None
            and 0 < (prices.count or 0) < 12
        ):
            self.origin = {
                "hour": start,
                "da_at": now,
                "da": da[hour(snap.now)],
                "decision_at": now,
                "running": running,
                "decay": prices.residual,
            }
        weather = data["weather"]
        if data.get("pruned") != start:
            data["pruned"] = start
            cutoff = now - RETENTION.total_seconds()
            for key, item in tuple(weather.items()):
                if item["hour"] < cutoff:
                    del weather[key]
            for key, item in tuple(data["episodes"].items()):
                if item["at"] < cutoff:
                    del data["episodes"][key]
        upcoming = next(
            (slot for slot in snap.forecasts if slot.start == hour(snap.now) + HOUR),
            None,
        )
        if (
            weather_slot_usable(upcoming, snap.now)
            and upcoming.price is not None
            and upcoming.price_quality in ("day-ahead", "revised day-ahead")
        ):
            key = str(int(start + HOUR_SECONDS))
            weather.setdefault(
                key,
                {
                    "hour": start + HOUR_SECONDS,
                    "issued": now,
                    "forecast": upcoming.temperature,
                    "price_estimate": upcoming.price,
                },
            )
        current = str(int(start))
        if (
            observed_weather
            and snap.outdoor is not None
            and (row := weather.get(current)) is not None
            and "weather" not in row
        ):
            weather[current] = {
                **row,
                "weather": snap.outdoor - row["forecast"],
                "observed_at": now,
            }
        self.observe_thermal(snap, slow, model, observed_weather, weather)

    def observe_thermal(self, snap, slow, model, observed_weather, weather):
        key = hour(snap.now).timestamp()
        if self.thermal and self.thermal[0] != key:
            start, total, hours = self.thermal
            if hours >= 0.75 and (row := weather.get(str(int(start)))) is not None:
                weather[str(int(start))] = {
                    **row,
                    "thermal": total / hours,
                    "thermal_at": snap.now.timestamp(),
                }
            self.thermal = None
        previous = self.previous
        self.previous = None
        action = snap.thermostat.action
        stage = snap.thermostat.heating_stage
        if (
            not observed_weather
            or slow is None
            or snap.indoor is None
            or snap.outdoor is None
            or any(door is not False for door in snap.doors)
            or not model.supports("heat")
            or action not in ("heating", "idle", "off", "fan", "cooling")
            or action == "cooling"
            and not model.supports("cool")
            or action == "heating"
            and (
                stage not in (1, 2)
                or snap.quality.get("Heating stage") != f"Ecobee stage {stage}"
            )
        ):
            return
        self.previous = (snap, slow, model)
        if previous is None:
            return
        last, mass, then_model = previous
        if (
            hour(last.now).timestamp() != key
            or action != last.thermostat.action
            or stage != last.thermostat.heating_stage
        ):
            return
        hours = (snap.now - last.now) / HOUR
        if not 0 < hours <= 2 / 60:
            return
        predicted = advance(
            then_model,
            Building(last.indoor, mass),
            hours,
            last.outdoor,
            None,
            action == "heating" and stage == 1,
            action == "heating" and stage == 2,
            action == "cooling",
        )
        _, total, duration = self.thermal or (key, 0.0, 0.0)
        self.thermal = key, total + snap.indoor - predicted.air, duration + hours

    def capture(self):
        data = self.history.get("shadow_experiments", {})
        return {
            "calls": tuple(self.history.get("stage_calls", ())),
            "observations": tuple(self.history.get("observations", ())),
            "hourly": tuple(data.get("prices", {}).get("hours", {}).values()),
            "weather": tuple(data.get("weather", {}).values()),
            "episodes": tuple(data.get("episodes", {}).values()),
            "origin": self.origin,
        }

    def remember(self, episode):
        if episode is not None:
            self.data()["episodes"].setdefault(
                local_time(episode["at"]).date().isoformat(), episode
            )


def prepare(snapshot, settings, evidence, expired):
    now = snapshot.now.timestamp()
    gap = (
        snapshot.indoor - snapshot.outdoor
        if None not in (snapshot.indoor, snapshot.outdoor)
        else None
    )
    calibration, stage_report = (
        None,
        {
            "status": "inactive",
            "reason": "unsupported_conditions",
            "training_calls": {"1": 0, "2": 0},
        },
    )
    if gap is not None and snapshot.intended_mode == "heat":
        calibration, stage_report = calibrate(
            evidence["calls"],
            evidence["observations"],
            gap=gap,
            as_of=now,
            source=settings.get("stage_source"),
            expired=expired,
        )
    betas, price_report = validate_prices(
        evidence["hourly"], evidence["episodes"], now, expired
    )
    current = evidence["origin"]
    if current is not None and current["decision_at"] > now:
        current = None
    adjusted = trace_prices(snapshot, current, betas) if betas else snapshot
    if betas and adjusted is snapshot:
        price_report = {
            **price_report,
            "status": "inactive",
            "reason": "missing_current_hour_evidence",
        }
    return (
        adjusted,
        {**settings, "_shadow_calibration": calibration},
        {"calibration": stage_report, "prices": price_report},
    )


def plausible_staging(settings):
    native = settings.get("ecobee_thresholds") or {}
    variants = []
    rule = native.get("staging_rule")
    if rule in (None, "unverified"):
        # The displayed timer and unverified cloud differential are never used
        # as thresholds. Only explicitly entered alternative fields qualify.
        variants.extend(
            {**native, "staging_rule": kind}
            for kind, field in (
                ("temperature", "heat_stage_2_temp_delta"),
                ("runtime", "heat_stage_1_max_runtime"),
            )
            if native.get(field) is not None
        )
    elif (
        native.get("reverse_staging") in (None, "unverified")
        and native.get("heat_differential") is not None
    ):
        variants.extend({**native, "reverse_staging": mode} for mode in ("on", "off"))
    return tuple(variants)


def staging_sensitivity(
    snap,
    comparison,
    model,
    settings,
    gas,
    bounds,
    occupied,
    schedules,
    deadline,
    cancelled,
):
    variants = plausible_staging(settings) if snap.intended_mode == "heat" else ()
    if not variants:
        return comparison, {
            "status": "inactive",
            "reason": "no_supported_alternative_staging_rule",
        }
    base = {
        row.name: (row.nominal_ready, row.conservative_ready)
        for row in comparison.candidates
    }
    economic = any(row.savings is not None for row in comparison.candidates)
    outcomes = []
    for option in variants:
        if monotonic() >= deadline or cancelled is not None and cancelled.is_set():
            outcomes.append(
                {
                    "rule": option.get("staging_rule"),
                    "reverse": option.get("reverse_staging"),
                    "partial": True,
                    "readiness_changed": False,
                }
            )
            break
        trial = compare_schedules(
            snap,
            model,
            {**settings, "ecobee_thresholds": option},
            gas,
            bounds,
            schedules,
            occupied=occupied,
            fixed_horizon=comparison.horizon,
            deadline=deadline,
            cancelled=cancelled,
        )
        outcome = {
            "rule": option.get("staging_rule"),
            "reverse": option.get("reverse_staging"),
            "chosen": trial.chosen,
            "evaluated": trial.evaluated,
            "partial": trial.partial or trial.disposition == "unverified",
            "economic_supported": any(
                row.name == trial.chosen and row.savings is not None
                for row in trial.candidates
            ),
            "readiness_changed": base
            != {
                row.name: (row.nominal_ready, row.conservative_ready)
                for row in trial.candidates
            },
        }
        outcomes.append(outcome)
    if (
        not comparison.partial
        and len(outcomes) == len(variants)
        and all(
            not row["partial"]
            and not row["readiness_changed"]
            and (not economic or row["economic_supported"])
            and row["chosen"] == comparison.chosen
            for row in outcomes
        )
    ):
        return comparison, {"status": "stable", "outcomes": outcomes}
    incomplete = (
        comparison.partial
        or len(outcomes) != len(variants)
        or any(row["partial"] for row in outcomes)
    )
    rows = tuple(
        replace(row, savings=None, reasons=(*row.reasons, "staging_sensitive"))
        for row in comparison.candidates
    )
    return replace(
        comparison,
        chosen="reference",
        candidates=rows,
        disposition="staging_unverified",
    ), {
        "status": "unavailable",
        "reason": "staging_sensitivity_budget"
        if incomplete
        else "staging_changes_ranking_or_readiness",
        "outcomes": outcomes,
    }


def complete(
    original,
    adjusted,
    comparison,
    model,
    settings,
    gas,
    bounds,
    occupied,
    schedules,
    evidence,
    diagnostics,
    profiles,
    deadline,
    cancelled,
):
    if comparison.disposition == "unverified" and not comparison.partial:
        report = {
            name: {**value, "status": "inactive", "reason": "comparison_unavailable"}
            if value["status"] == "active"
            else value
            for name, value in diagnostics.items()
        }
        return (
            comparison,
            {
                **report,
                "risk": {"status": "unavailable", "reason": "comparison_unavailable"},
            },
            None,
        )
    assessed, staging = staging_sensitivity(
        adjusted,
        comparison,
        model,
        settings,
        gas,
        bounds,
        occupied,
        schedules,
        deadline,
        cancelled,
    )
    risk = {"status": "unavailable", "reason": "staging_sensitivity"}
    episode = None
    if staging["status"] != "unavailable":
        origin = evidence["origin"]
        if (
            profiles
            and origin is not None
            and origin["decision_at"] <= original.now.timestamp()
        ):
            episode = {
                "at": original.now.timestamp(),
                "profiles": list(profiles.values()),
                "origin": origin,
                "prices": [
                    (slot.start.timestamp(), slot.price, slot.da, slot.price_quality)
                    for slot in original.forecasts
                    if slot.start < comparison.horizon
                ],
            }
        if monotonic() >= deadline or cancelled is not None and cancelled.is_set():
            return (
                assessed,
                {
                    **diagnostics,
                    "staging": staging,
                    "risk": {"status": "unavailable", "reason": "scenario_budget"},
                },
                episode,
            )
        price_report = diagnostics["prices"]
        assessed, risk = rank_scenarios(
            adjusted,
            assessed,
            model,
            settings,
            gas,
            bounds,
            occupied,
            schedules,
            tuple(joint_residuals(evidence["hourly"], evidence["weather"])),
            None,
            deadline,
            cancelled,
            price_training_cutoff=price_report.get("holdout_start")
            if price_report["status"] == "active"
            else None,
        )
    return assessed, {**diagnostics, "staging": staging, "risk": risk}, episode


def training_expired(deadline, cancelled):
    limit = min(deadline, monotonic() + 1.5)
    return lambda: (
        monotonic() >= limit or (cancelled is not None and cancelled.is_set())
    )
