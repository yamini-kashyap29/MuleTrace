from __future__ import annotations

import json
import math
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from api.routers_infra import INTEGRATION_HOOKS  # noqa: E402
from api.trace_adapters import (  # noqa: E402
    TrackCInterventionAdapter,
    register_intervention_adapter,
)
from mulenet.intervention import (  # noqa: E402
    PolicyThresholds,
    evaluate_policy,
)

SCENARIOS_PATH = ROOT / "api" / "mocks" / "scenarios.json"
APPROVED_CODES = {
    "HIGH_WINDOWED_FLOW_THROUGH",
    "LARGE_WINDOWED_FLOW",
    "REPEATED_FLOW_THROUGH",
    "RAPID_FORWARDING",
    "VERY_RAPID_FORWARDING",
    "CLOSE_IN_OUT_MATCH",
    "SHORT_HOLDING_TIME",
    "CROSS_BANK_ACTIVITY",
    "RECENT_ACCOUNT_ACTIVITY",
    "HIGH_TRANSACTION_VELOCITY",
    "UNUSUAL_HOUR_ACTIVITY",
}


def _policy(**overrides) -> dict:
    payload = {
        "account_token": "tok_mock_policy_001",
        "bank_id": "PYTM",
        "combined_risk": 0.2,
        "as_of_ts": 1_765_451_200,
        "evidence_completeness": "COMPLETE",
        "trace_completeness": "COMPLETE",
        "approved_reason_codes": ["RAPID_FORWARDING"],
        "attributed_amount_paise": 1_000,
        "model_provenance": {
            "model_name": "synthetic-hybrid",
            "model_version": "test-1",
            "evidence_source": "policy test",
        },
    }
    payload.update(overrides)
    return evaluate_policy(**payload)


def _scenario_map() -> dict[str, dict]:
    scenarios = json.loads(SCENARIOS_PATH.read_text(encoding="utf-8"))
    return {item["scenario_id"]: item for item in scenarios["scenarios"]}


@pytest.mark.parametrize(
    ("score", "expected"),
    [
        (0.0, "MONITOR"),
        (0.399999, "MONITOR"),
        (0.40, "VERIFY"),
        (0.749999, "VERIFY"),
        (0.75, "RESTRICT"),
        (0.949999, "RESTRICT"),
        (0.95, "RECOMMEND_LIEN"),
        (1.0, "RECOMMEND_LIEN"),
    ],
)
def test_default_policy_tier_boundaries(score: float, expected: str) -> None:
    assert _policy(combined_risk=score)["recommended_level"] == expected


def test_configurable_thresholds_are_applied() -> None:
    thresholds = PolicyThresholds(
        verify_from=0.25,
        restrict_from=0.60,
        recommend_lien_from=0.90,
    )
    assert _policy(combined_risk=0.24, thresholds=thresholds)["recommended_level"] == "MONITOR"
    assert _policy(combined_risk=0.25, thresholds=thresholds)["recommended_level"] == "VERIFY"
    assert _policy(combined_risk=0.60, thresholds=thresholds)["recommended_level"] == "RESTRICT"
    assert _policy(combined_risk=0.90, thresholds=thresholds)["recommended_level"] == "RECOMMEND_LIEN"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"combined_risk": float("nan")},
        {"combined_risk": float("inf")},
        {"combined_risk": float("-inf")},
        {"combined_risk": -0.01},
        {"combined_risk": 1.01},
        {"combined_risk": True},
        {"local_model_risk": float("nan")},
        {"propagated_risk": float("inf")},
    ],
)
def test_invalid_and_nonfinite_scores_are_rejected(kwargs: dict) -> None:
    with pytest.raises(ValueError, match="finite number"):
        _policy(**kwargs)


def test_missing_risk_is_not_replaced_by_zero_or_other_score() -> None:
    result = _policy(
        combined_risk=None,
        local_model_risk=0.89,
        propagated_risk=0.94,
    )
    assert result["status"] == "MISSING_RISK_EVIDENCE"
    assert result["combined_risk"] is None
    assert result["recommended_level"] == "PENDING_REVIEW"
    assert result["workflow_state"] == "PENDING_REVIEW"
    assert result["requires_analyst_review"] is True
    assert result["enforced_level"] == "NONE"
    assert result["auto_settled"] is False
    assert result["ledger_action"] == "NONE"


def test_missing_history_caps_lien_recommendation_and_requires_review() -> None:
    result = _policy(
        combined_risk=0.99,
        evidence_completeness="PARTIAL",
        trace_completeness="UNKNOWN",
        attributed_amount_paise=None,
    )
    assert result["recommended_level"] == "RESTRICT"
    assert result["policy_adjustments"] == ["RECOMMEND_LIEN capped at RESTRICT"]
    assert result["enforced_level"] == "NONE_PENDING_AUTH"
    assert result["workflow_state"] == "PENDING_ANALYST_AUTH"
    assert result["requires_analyst_review"] is True
    assert {"evidence_partial", "trace_unknown"} <= set(result["review_flags"])
    assert result["attributed_amount_paise"] is None


def test_scn04_legitimate_high_activity_keeps_release_path_under_analyst_review() -> None:
    scenario = _scenario_map()["SCN-04"]
    signal = scenario["risk_signals"][0]
    result = evaluate_policy(
        account_token=signal["account_token"],
        bank_id=signal["bank"],
        combined_risk=signal["score"],
        local_model_risk=signal["score"],
        propagated_risk=None,
        evidence_completeness=signal["evidence_completeness"],
        trace_completeness=signal["history_completeness"],
        approved_reason_codes=signal["approved_reason_codes"],
        legitimate_activity_indicators=["BUSINESS_PEAK"],
        model_provenance=signal["model_provenance"],
        as_of_ts=signal["observation_ts"],
    )
    assert result["recommended_level"] == scenario["expected"]["recommended_level"]
    assert result["workflow_state"] == "PENDING_ANALYST_AUTH"
    assert result["enforced_level"] == "NONE_PENDING_AUTH"
    assert result["requires_analyst_review"] is True
    assert result["legitimate_activity_indicators"] == ["BUSINESS_PEAK"]
    assert any("release/override pathway" in item for item in result["review_guidance"])
    assert any("High activity alone is not proof" in item for item in result["limitations"])
    assert result["account_restricted"] is False


def test_scn05_recommends_lien_only_with_complete_corroborating_trace_evidence() -> None:
    scenario = _scenario_map()["SCN-05"]
    signal = scenario["risk_signals"][0]
    result = evaluate_policy(
        account_token=signal["account_token"],
        bank_id=signal["bank"],
        combined_risk=scenario["intervention"]["combined_risk"],
        local_model_risk=signal["score"],
        propagated_risk=None,
        attributed_amount_paise=scenario["intervention"]["attributed_funds_paise"],
        evidence_completeness=signal["evidence_completeness"],
        trace_completeness=signal["history_completeness"],
        approved_reason_codes=signal["approved_reason_codes"],
        model_provenance=signal["model_provenance"],
        as_of_ts=signal["observation_ts"],
    )
    assert result["recommended_level"] == "RECOMMEND_LIEN"
    assert result["attributed_amount_paise"] == 11_500_000
    assert result["enforced_level"] == "NONE_PENDING_AUTH"
    assert result["workflow_state"] == "PENDING_ANALYST_AUTH"
    assert result["requires_analyst_review"] is True
    assert result["account_restricted"] is False
    assert result["auto_settled"] is False


@pytest.mark.parametrize("score", [0.75, 0.95])
def test_high_severity_recommendations_never_enforce_automatically(score: float) -> None:
    result = _policy(combined_risk=score)
    assert result["enforced_level"] == "NONE_PENDING_AUTH"
    assert result["workflow_state"] == "PENDING_ANALYST_AUTH"
    assert result["requires_analyst_review"] is True
    assert result["account_restricted"] is False
    assert result["ledger_action"] == "NONE"


def test_policy_keeps_combined_local_and_propagated_scores_separate() -> None:
    result = _policy(combined_risk=0.5, local_model_risk=0.2, propagated_risk=0.9)
    assert result["combined_risk"] == 0.5
    assert result["local_model_risk"] == 0.2
    assert result["propagated_risk"] == 0.9


def test_banded_attribution_requires_bounds_and_never_uses_a_midpoint() -> None:
    result = _policy(
        combined_risk=0.97,
        attributed_amount_paise=None,
        attributed_amount_lower_bound_paise=100,
        attributed_amount_upper_bound_paise=900,
    )
    assert result["attributed_amount_paise"] is None
    assert result["attributed_amount_range_paise"] == {
        "lower_bound_paise": 100,
        "upper_bound_paise": 900,
    }
    with pytest.raises(ValueError, match="both lower and upper"):
        _policy(
            attributed_amount_paise=None,
            attributed_amount_lower_bound_paise=100,
        )


def test_only_allowlisted_reason_codes_and_safe_provenance_are_returned() -> None:
    result = _policy(
        approved_reason_codes=[
            {"code": "RAPID_FORWARDING", "direction": "increases_risk"}
        ],
    )
    assert result["reason_codes"] == ["RAPID_FORWARDING"]
    assert all(code in APPROVED_CODES for code in result["reason_codes"])
    assert "feature" not in result["model_provenance"]
    with pytest.raises(ValueError, match="unapproved reason code"):
        _policy(approved_reason_codes=["RAW_SHAP_FEATURE"])
    with pytest.raises(ValueError, match="provenance fields"):
        _policy(model_provenance={"model_name": "model", "raw_shap_values": [1.0]})


def test_invalid_thresholds_and_activity_indicators_are_rejected() -> None:
    with pytest.raises(ValueError, match="thresholds must satisfy"):
        PolicyThresholds(verify_from=0.8, restrict_from=0.7, recommend_lien_from=0.95)
    with pytest.raises(ValueError, match="finite"):
        PolicyThresholds(verify_from=math.nan)
    with pytest.raises(ValueError, match="unapproved legitimate"):
        _policy(legitimate_activity_indicators=["customer free-text"])


def test_policy_evaluation_has_no_database_side_effects(monkeypatch, tmp_path: Path) -> None:
    def reject_db(*args, **kwargs):
        raise AssertionError(
            f"policy evaluation must not connect to a database: args={args!r}, kwargs={kwargs!r}"
        )

    monkeypatch.setattr(sqlite3, "connect", reject_db)
    before = set(tmp_path.iterdir())
    first = _policy()
    second = _policy()
    assert first == second
    assert set(tmp_path.iterdir()) == before


def test_adapter_handles_current_missing_risk_ingestion_hook() -> None:
    adapter = TrackCInterventionAdapter(clock=lambda: 1_765_451_200)
    result = adapter.recommend_action("tok_mock_ingest_001", None, [])
    assert result["status"] == "MISSING_RISK_EVIDENCE"
    assert result["recommended_level"] == "PENDING_REVIEW"
    assert result["workflow_state"] == "PENDING_REVIEW"
    assert result["combined_risk"] is None
    assert result["bank_id"] is None
    assert result["edge_count"] == 0
    assert result["auto_settled"] is False
    assert result["account_restricted"] is False


def test_adapter_uses_supplied_tokenized_edge_bank_but_not_edge_amount_as_attribution() -> None:
    adapter = TrackCInterventionAdapter(clock=lambda: 1_765_451_200)
    result = adapter.recommend_action(
        "tok_mock_ingest_001",
        0.5,
        [
            {
                "src_token": "tok_mock_ingest_001",
                "dst_token": "tok_mock_other_001",
                "src_bank": "PYTM",
                "dst_bank": "ICIC",
                "amount_paise": 99_000_000,
                "status": "SETTLED",
            }
        ],
    )
    assert result["bank_id"] == "PYTM"
    assert result["recommended_level"] == "VERIFY"
    assert result["attributed_amount_paise"] is None
    assert result["trace_completeness"] == "UNKNOWN"


def test_mock_and_live_synthetic_modes_are_explicit() -> None:
    mock = _policy(synthetic_data_mode="MOCK")
    live = _policy(synthetic_data_mode="LIVE_SYNTHETIC")
    assert mock["synthetic_data_mode"] == "MOCK"
    assert live["synthetic_data_mode"] == "LIVE_SYNTHETIC"
    assert mock["synthetic_demo"] is live["synthetic_demo"] is True

    mock_adapter = TrackCInterventionAdapter(
        synthetic_data_mode="MOCK",
        clock=lambda: 1_765_451_200,
    )
    live_adapter = TrackCInterventionAdapter(
        synthetic_data_mode="LIVE_SYNTHETIC",
        clock=lambda: 1_765_451_200,
    )
    assert mock_adapter.recommend_action("tok_mock_1", None, [])["simulated"] is True
    live_result = live_adapter.recommend_action("tok_live_1", None, [])
    assert live_result["simulated"] is False
    assert live_result["synthetic_demo"] is True


def test_explicit_registration_replaces_and_returns_existing_hook(monkeypatch) -> None:
    previous = INTEGRATION_HOOKS["intervention_policy"]
    monkeypatch.setitem(INTEGRATION_HOOKS, "intervention_policy", previous)
    adapter = TrackCInterventionAdapter(clock=lambda: 100)
    replaced = register_intervention_adapter(INTEGRATION_HOOKS, adapter)
    assert replaced is previous
    assert INTEGRATION_HOOKS["intervention_policy"] is adapter


def test_registration_rejects_an_incompatible_adapter() -> None:
    with pytest.raises(TypeError, match="recommend_action"):
        register_intervention_adapter({"intervention_policy": object()}, object())
