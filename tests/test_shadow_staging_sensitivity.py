from dataclasses import replace
from time import monotonic

import pytest
from test_scheduled_recovery import BOUNDS, GAS, MODEL, OCCUPIED, SETTINGS, cold_return

from custom_components.hvac_manager import shadow_experiments
from custom_components.hvac_manager.recovery import recovery_candidates, search_recovery
from custom_components.hvac_manager.shadow_experiments import staging_sensitivity


def ambiguous_staging_replay():
    snap = replace(cold_return(2), indoor=68)
    evidence = {
        "calls": (),
        "observations": (),
        "hourly": (),
        "weather": (),
        "episodes": (),
        "origin": None,
    }
    settings = {
        **SETTINGS,
        "_shadow_evidence": evidence,
        "ecobee_thresholds": {
            **SETTINGS["ecobee_thresholds"],
            "staging_rule": "unverified",
            "heat_stage_2_temp_delta": 4,
            "heat_stage_1_max_runtime": 120,
            "reverse_staging": "off",
        },
    }
    return snap, settings


def test_full_search_withholds_comfort_winner_on_staging_disagreement():
    snap, settings = ambiguous_staging_replay()
    result = search_recovery(snap, MODEL, settings, GAS, BOUNDS, OCCUPIED, 71)
    staging = result.validation["staging"]
    print("Staging disagreement", result.comparison.chosen, result.selected, staging)
    assert {outcome["rule"]: outcome["chosen"] for outcome in staging["outcomes"]} == {
        "temperature": "reference",
        "runtime": "recovery-9",
    }
    assert result.comparison.disposition == "staging_unverified"
    assert result.comparison.chosen == "reference" and result.selected is None
    assert all(row.savings is None for row in result.comparison.candidates)
    assert result.validation["risk"]["reason"] == "staging_sensitivity"


@pytest.mark.parametrize("incomplete", [False, True])
def test_staging_never_keeps_a_best_effort_winner(monkeypatch, incomplete):
    snap, settings = ambiguous_staging_replay()
    ambiguous = search_recovery(
        snap,
        MODEL,
        {key: value for key, value in settings.items() if key != "_shadow_evidence"},
        GAS,
        BOUNDS,
        OCCUPIED,
        71,
    ).comparison
    assert ambiguous.chosen != "reference" and all(
        row.savings is None for row in ambiguous.candidates
    )
    baseline = replace(ambiguous, disposition="best_effort")

    def alternate(*args, **kwargs):
        return replace(
            baseline,
            partial=incomplete,
            chosen=baseline.chosen if incomplete else "reference",
        )

    monkeypatch.setattr(shadow_experiments, "compare_schedules", alternate)
    result, diagnostic = staging_sensitivity(
        snap,
        baseline,
        MODEL,
        settings,
        GAS,
        BOUNDS,
        OCCUPIED,
        recovery_candidates(snap, OCCUPIED, 71, BOUNDS),
        monotonic() + 2,
        None,
    )
    assert result.disposition == "staging_unverified" and result.chosen == "reference"
    assert diagnostic["reason"] == (
        "staging_sensitivity_budget"
        if incomplete
        else "staging_changes_ranking_or_readiness"
    )
