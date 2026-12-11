"""Pure, analyst-gated intervention recommendations for synthetic evidence."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from mulenet.privacy import SUPPORTED_BANKS
from mulenet.xgb_model import APPROVED_REASON_CODES

SyntheticDataMode = Literal["MOCK", "LIVE_SYNTHETIC"]
EvidenceCompleteness = Literal["COMPLETE", "PARTIAL", "UNKNOWN"]

_APPROVED_CODES = frozenset(APPROVED_REASON_CODES.values())
_HIGH_ACTIVITY_ONLY_CODES = frozenset(
    {
        "HIGH_WINDOWED_FLOW_THROUGH",
        "LARGE_WINDOWED_FLOW",
        "REPEATED_FLOW_THROUGH",
        "HIGH_TRANSACTION_VELOCITY",
    }
)
_CORROBORATING_CODES = _APPROVED_CODES - _HIGH_ACTIVITY_ONLY_CODES
_LEGITIMATE_ACTIVITY_INDICATORS = frozenset(
    {
        "BUSINESS_PEAK",
        "WEDDING_OR_EVENT_ACTIVITY",
        "SEASONAL_TRADING",
        "KNOWN_RECURRING_ACTIVITY",
        "CUSTOMER_EXPLAINED_ACTIVITY",
    }
)


@dataclass(frozen=True)
class PolicyThresholds:
    """Configurable demonstration cutoffs; these are not calibrated."""

    verify_from: float = 0.40
    restrict_from: float = 0.75
    recommend_lien_from: float = 0.95

    def __post_init__(self) -> None:
        values = (self.verify_from, self.restrict_from, self.recommend_lien_from)
        if any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            for value in values
        ):
            raise ValueError("policy thresholds must be finite numbers")
        if not (0 <= self.verify_from < self.restrict_from < self.recommend_lien_from <= 1):
            raise ValueError(
                "thresholds must satisfy 0 <= verify_from < restrict_from "
                "< recommend_lien_from <= 1"
            )

    def as_dict(self) -> dict[str, float]:
        return {
            "monitor_below": float(self.verify_from),
            "verify_from": float(self.verify_from),
            "restrict_from": float(self.restrict_from),
            "recommend_lien_from": float(self.recommend_lien_from),
        }


DEFAULT_POLICY_THRESHOLDS = PolicyThresholds()


def _validate_score(value: object, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number in [0, 1] or None")
    score = float(value)
    if not math.isfinite(score) or not 0 <= score <= 1:
        raise ValueError(f"{name} must be a finite number in [0, 1] or None")
    return score


def _validate_nonnegative_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _normalise_reason_codes(codes: Iterable[str | Mapping[str, Any]]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in codes:
        if isinstance(item, str):
            code = item
        elif isinstance(item, Mapping):
            if set(item) - {"code", "direction"}:
                raise ValueError("reason-code objects may contain only code and direction")
            code = item.get("code")
            if item.get("direction", "increases_risk") != "increases_risk":
                raise ValueError("only approved risk-increasing reason codes may be used")
        else:
            raise ValueError("reason codes must be strings or approved code objects")
        if not isinstance(code, str) or code not in _APPROVED_CODES:
            raise ValueError(f"unapproved reason code: {code!r}")
        if code not in seen:
            result.append(code)
            seen.add(code)
    return result


def _normalise_legitimate_indicators(indicators: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for indicator in indicators:
        if (
            not isinstance(indicator, str)
            or indicator not in _LEGITIMATE_ACTIVITY_INDICATORS
        ):
            raise ValueError(f"unapproved legitimate-activity indicator: {indicator!r}")
        if indicator not in seen:
            result.append(indicator)
            seen.add(indicator)
    return result


def _normalise_provenance(
    provenance: Mapping[str, Any] | None,
) -> dict[str, str] | None:
    if provenance is None:
        return None
    allowed = ("model_name", "model_version", "evidence_source")
    if set(provenance) - set(allowed):
        raise ValueError("model provenance may contain only approved provenance fields")
    cleaned: dict[str, str] = {}
    for key in allowed:
        value = provenance.get(key)
        if value is not None:
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"model provenance {key} must be a non-empty string")
            cleaned[key] = value.strip()
    return cleaned or None


def _amount_evidence(
    amount_paise: object,
    lower_bound_paise: object,
    upper_bound_paise: object,
) -> tuple[int | None, dict[str, int] | None]:
    if amount_paise is not None:
        if lower_bound_paise is not None or upper_bound_paise is not None:
            raise ValueError("provide either an exact attributed amount or interval bounds")
        return _validate_nonnegative_int(amount_paise, "attributed_amount_paise"), None
    if lower_bound_paise is None and upper_bound_paise is None:
        return None, None
    if lower_bound_paise is None or upper_bound_paise is None:
        raise ValueError("attributed amount intervals require both lower and upper bounds")
    lower = _validate_nonnegative_int(lower_bound_paise, "attributed_amount_lower_bound_paise")
    upper = _validate_nonnegative_int(upper_bound_paise, "attributed_amount_upper_bound_paise")
    if upper < lower:
        raise ValueError("attributed amount upper bound must be at least its lower bound")
    return None, {"lower_bound_paise": lower, "upper_bound_paise": upper}


def _base_level(score: float, thresholds: PolicyThresholds) -> str:
    if score < thresholds.verify_from:
        return "MONITOR"
    if score < thresholds.restrict_from:
        return "VERIFY"
    if score < thresholds.recommend_lien_from:
        return "RESTRICT"
    return "RECOMMEND_LIEN"


def evaluate_policy(
    *,
    account_token: str,
    bank_id: str | None,
    combined_risk: float | None,
    as_of_ts: int,
    local_model_risk: float | None = None,
    propagated_risk: float | None = None,
    attributed_amount_paise: int | None = None,
    attributed_amount_lower_bound_paise: int | None = None,
    attributed_amount_upper_bound_paise: int | None = None,
    evidence_completeness: EvidenceCompleteness = "UNKNOWN",
    trace_completeness: EvidenceCompleteness = "UNKNOWN",
    approved_reason_codes: Iterable[str | Mapping[str, Any]] = (),
    legitimate_activity_indicators: Iterable[str] = (),
    model_provenance: Mapping[str, Any] | None = None,
    thresholds: PolicyThresholds = DEFAULT_POLICY_THRESHOLDS,
    synthetic_data_mode: SyntheticDataMode = "MOCK",
) -> dict[str, Any]:
    """Evaluate a recommendation without accessing or mutating financial state.

    ``combined_risk`` is trusted input from the integration/scoring layer. Local
    and propagated risk are reported separately and are never aggregated here.
    """
    if not isinstance(account_token, str) or not account_token.strip():
        raise ValueError("account_token must be a non-empty token")
    if bank_id is not None and bank_id not in SUPPORTED_BANKS:
        raise ValueError(f"unsupported bank_id: {bank_id!r}")
    as_of_ts = _validate_nonnegative_int(as_of_ts, "as_of_ts")
    combined = _validate_score(combined_risk, "combined_risk")
    local = _validate_score(local_model_risk, "local_model_risk")
    propagated = _validate_score(propagated_risk, "propagated_risk")
    if not isinstance(thresholds, PolicyThresholds):
        raise ValueError("thresholds must be a PolicyThresholds instance")
    if evidence_completeness not in ("COMPLETE", "PARTIAL", "UNKNOWN"):
        raise ValueError("evidence_completeness must be COMPLETE, PARTIAL, or UNKNOWN")
    if trace_completeness not in ("COMPLETE", "PARTIAL", "UNKNOWN"):
        raise ValueError("trace_completeness must be COMPLETE, PARTIAL, or UNKNOWN")
    if synthetic_data_mode not in ("MOCK", "LIVE_SYNTHETIC"):
        raise ValueError("synthetic_data_mode must be MOCK or LIVE_SYNTHETIC")

    exact_amount, amount_range = _amount_evidence(
        attributed_amount_paise,
        attributed_amount_lower_bound_paise,
        attributed_amount_upper_bound_paise,
    )
    reason_codes = _normalise_reason_codes(approved_reason_codes)
    legitimate_indicators = _normalise_legitimate_indicators(
        legitimate_activity_indicators
    )
    provenance = _normalise_provenance(model_provenance)
    limitations: list[str] = []
    adjustments: list[str] = []
    confidence_gaps: list[str] = []
    review_guidance: list[str] = []

    if evidence_completeness != "COMPLETE":
        confidence_gaps.append(f"evidence_{evidence_completeness.lower()}")
        limitations.append(
            f"Evidence completeness is {evidence_completeness.lower()}; analyst review must account for missing evidence."
        )
    if trace_completeness != "COMPLETE":
        confidence_gaps.append(f"trace_{trace_completeness.lower()}")
        limitations.append(
            f"Trace completeness is {trace_completeness.lower()}; no exact fund-location claim is implied."
        )
    if reason_codes and set(reason_codes).issubset(_HIGH_ACTIVITY_ONLY_CODES):
        limitations.append("High activity alone is not proof of money muling.")
    if legitimate_indicators:
        limitations.append(
            "Legitimate-activity indicators require analyst consideration and neither prove nor disprove risk."
        )
        review_guidance.append(
            "Consider the legitimate-activity context and release/override pathway before authorization."
        )
    if provenance is None and combined is not None:
        limitations.append("Model provenance was not supplied with the trusted combined risk.")

    status = "EVALUATED"
    level = "PENDING_REVIEW"
    workflow_state = "PENDING_REVIEW"
    enforced_level = "NONE"
    requires_review = True
    if combined is None:
        status = "MISSING_RISK_EVIDENCE"
        limitations.append(
            "Trusted combined-risk evidence is missing; local and propagated scores are not substituted or combined."
        )
    elif bank_id is None:
        status = "MISSING_BANK_CONTEXT"
        limitations.append(
            "Bank context is unavailable; a policy tier cannot be assigned safely."
        )
    else:
        level = _base_level(combined, thresholds)
        if level == "RECOMMEND_LIEN":
            attributed_lower = (
                exact_amount
                if exact_amount is not None
                else amount_range["lower_bound_paise"]
                if amount_range is not None
                else None
            )
            gate_failures = []
            if evidence_completeness != "COMPLETE":
                gate_failures.append("complete risk evidence")
            if trace_completeness != "COMPLETE":
                gate_failures.append("complete trace history")
            if attributed_lower is None or attributed_lower <= 0:
                gate_failures.append("positive lower bound for attributed funds")
            if not set(reason_codes).intersection(_CORROBORATING_CODES):
                gate_failures.append("corroborating approved reason codes")
            if gate_failures:
                level = "RESTRICT"
                adjustments.append("RECOMMEND_LIEN capped at RESTRICT")
                limitations.append(
                    "RECOMMEND_LIEN was capped at RESTRICT because required evidence was missing: "
                    + ", ".join(gate_failures)
                    + "."
                )

        if level in ("RESTRICT", "RECOMMEND_LIEN"):
            enforced_level = "NONE_PENDING_AUTH"
            workflow_state = "PENDING_ANALYST_AUTH"
            requires_review = True
        elif level == "VERIFY":
            workflow_state = "PENDING_VERIFICATION"
            requires_review = True
        else:
            workflow_state = "MONITORING"
            requires_review = bool(confidence_gaps or legitimate_indicators)
            if requires_review:
                workflow_state = "PENDING_EVIDENCE_REVIEW"

    return {
        "status": status,
        "account_token": account_token,
        "bank_id": bank_id,
        "as_of_ts": as_of_ts,
        "recommended_level": level,
        "enforced_level": enforced_level,
        "workflow_state": workflow_state,
        "requires_analyst_review": requires_review,
        "combined_risk": combined,
        "local_model_risk": local,
        "propagated_risk": propagated,
        "attributed_amount_paise": exact_amount,
        "attributed_amount_range_paise": amount_range,
        "attributed_amount_mode": (
            "EXACT_SYNTHETIC"
            if exact_amount is not None
            else "BANDED_ESTIMATE"
            if amount_range is not None
            else None
        ),
        "reason_codes": reason_codes,
        "evidence_completeness": evidence_completeness,
        "trace_completeness": trace_completeness,
        "legitimate_activity_indicators": legitimate_indicators,
        "model_provenance": provenance,
        "policy_thresholds": thresholds.as_dict(),
        "policy_adjustments": adjustments,
        "review_flags": confidence_gaps,
        "review_guidance": review_guidance,
        "limitations": limitations,
        "synthetic_data_mode": synthetic_data_mode,
        "synthetic_demo": True,
        "auto_settled": False,
        "account_restricted": False,
        "ledger_action": "NONE",
    }
