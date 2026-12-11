"""Compatibility adapters for Track C tracing and intervention hooks."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, MutableMapping
from typing import Any

from mulenet.intervention import (
    PolicyThresholds,
    SyntheticDataMode,
    evaluate_policy,
)
from mulenet.privacy import SUPPORTED_BANKS


def _unix_time() -> int:
    return int(time.time())


class TrackCInterventionAdapter:
    """Adapt the existing hook to the pure policy without inventing evidence.

    The ``risk_score`` argument is expected to be the trusted score supplied by
    the configured risk-prediction integration. This adapter does not invoke a
    model with absent features and does not infer a trace from latest-state
    edges.
    """

    def __init__(
        self,
        *,
        thresholds: PolicyThresholds | None = None,
        synthetic_data_mode: SyntheticDataMode = "MOCK",
        default_bank_id: str | None = None,
        clock: Callable[[], int] = _unix_time,
    ) -> None:
        if synthetic_data_mode not in ("MOCK", "LIVE_SYNTHETIC"):
            raise ValueError("synthetic_data_mode must be MOCK or LIVE_SYNTHETIC")
        if default_bank_id is not None and default_bank_id not in SUPPORTED_BANKS:
            raise ValueError(f"unsupported default_bank_id: {default_bank_id!r}")
        if not callable(clock):
            raise ValueError("clock must be callable")
        self.thresholds = thresholds or PolicyThresholds()
        self.synthetic_data_mode = synthetic_data_mode
        self.default_bank_id = default_bank_id
        self.clock = clock

    def _resolve_bank(self, account_token: str, edges: list[dict[str, Any]]) -> str | None:
        banks: set[str] = set()
        for edge in edges:
            if not isinstance(edge, Mapping):
                raise ValueError("edges must contain mapping objects")
            if edge.get("src_token") == account_token:
                bank = edge.get("src_bank")
                if not isinstance(bank, str) or bank not in SUPPORTED_BANKS:
                    raise ValueError("matching source edge has no supported bank ID")
                banks.add(bank)
            if edge.get("dst_token") == account_token:
                bank = edge.get("dst_bank")
                if not isinstance(bank, str) or bank not in SUPPORTED_BANKS:
                    raise ValueError("matching destination edge has no supported bank ID")
                banks.add(bank)
        if len(banks) > 1:
            raise ValueError("edges associate the account token with conflicting banks")
        edge_bank = next(iter(banks), None)
        if self.default_bank_id is not None and edge_bank not in (None, self.default_bank_id):
            raise ValueError("edge bank conflicts with configured default_bank_id")
        return edge_bank or self.default_bank_id

    def recommend_action(
        self,
        account_token: str,
        risk_score: float | None,
        edges: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if not isinstance(edges, list):
            raise ValueError("edges must be a list")
        bank_id = self._resolve_bank(account_token, edges)
        result = evaluate_policy(
            account_token=account_token,
            bank_id=bank_id,
            combined_risk=risk_score,
            local_model_risk=None,
            propagated_risk=None,
            evidence_completeness="UNKNOWN",
            trace_completeness="UNKNOWN",
            approved_reason_codes=(),
            legitimate_activity_indicators=(),
            as_of_ts=self.clock(),
            thresholds=self.thresholds,
            synthetic_data_mode=self.synthetic_data_mode,
        )
        result["edge_count"] = len(edges)
        result["simulated"] = self.synthetic_data_mode == "MOCK"
        result["auto_settled"] = False
        return result


def register_intervention_adapter(
    hooks: MutableMapping[str, Any],
    adapter: object,
) -> object:
    """Replace the intervention hook explicitly without importing its router.

    Pass the application's ``INTEGRATION_HOOKS`` mapping and an adapter that
    implements ``recommend_action``. The replaced adapter is returned so a
    caller or test can restore it deliberately.
    """
    if "intervention_policy" not in hooks:
        raise KeyError("hooks mapping has no intervention_policy entry")
    if not callable(getattr(adapter, "recommend_action", None)):
        raise TypeError("adapter must implement callable recommend_action")
    previous = hooks["intervention_policy"]
    hooks["intervention_policy"] = adapter
    return previous
