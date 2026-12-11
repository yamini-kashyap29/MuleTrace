"""Deterministic, causal risk-evidence propagation over synthetic settlements."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from mulenet.trace_contracts import (
    LifecycleEvent,
    RiskSignal,
    validate_event_stream,
)

DIRECT_HIGH_RISK_DEMO_THRESHOLD = 0.5

AmountWeightMode = Literal[
    "WEIGHTED_BY_REFERENCE_AMOUNT",
    "UNWEIGHTED_NO_APPROVED_REFERENCE",
    "UNWEIGHTED_AMOUNT_UNAVAILABLE",
    "LOCAL_ONLY",
    "MIXED",
    "NOT_APPLICABLE",
]


@dataclass(frozen=True)
class PropagationStep:
    event_id: str
    txn_id: str
    effective_ts: int
    src_token: str
    dst_token: str
    upstream_risk: float
    amount_weight: float
    decay_factor: float
    candidate_risk: float
    delta_t_sec: int
    amount_weight_mode: AmountWeightMode


@dataclass(frozen=True)
class EvidencePath:
    source_token: str
    source_observed_ts: int
    source_observation_order: int | None
    source_score: float
    source_model_name: str
    source_model_version: str
    source_evidence_source: str
    source_reason_codes: tuple[str, ...]
    token_path: tuple[str, ...]
    txn_ids: tuple[str, ...]
    steps: tuple[PropagationStep, ...]
    risk_score: float
    hop_depth: int
    reason_codes: tuple[str, ...]


@dataclass(frozen=True)
class TokenPropagation:
    local_risk: float | None
    propagated_risk: float | None
    combined_risk: None
    evidence_path: tuple[EvidencePath, ...]
    supporting_txn_ids: tuple[str, ...]
    observed_ts: int | None
    hop_depth: int
    decay_applied: bool
    amount_weight_mode: AmountWeightMode
    reason_codes: tuple[str, ...]
    limitations: tuple[str, ...]


@dataclass(frozen=True)
class _ActiveEvidence:
    source: RiskSignal
    score: float
    token_path: tuple[str, ...]
    txn_ids: tuple[str, ...]
    steps: tuple[PropagationStep, ...]
    last_ts: int
    last_order: int | None
    reason_codes: frozenset[str]


def _validate_number(
    name: str,
    value: int | float,
    *,
    minimum: float,
    maximum: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number.")
    try:
        normalized = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be finite.") from exc
    if not math.isfinite(normalized) or normalized < minimum:
        raise ValueError(f"{name} must be finite and at least {minimum}.")
    if maximum is not None and normalized > maximum:
        raise ValueError(f"{name} must be no greater than {maximum}.")
    return normalized


def _validate_params(
    as_of_ts: int,
    tau_sec: int | float,
    attenuation: int | float,
    max_hops: int,
    amount_reference_paise: int | None,
) -> tuple[float, float]:
    if isinstance(as_of_ts, bool) or not isinstance(as_of_ts, int) or as_of_ts < 0:
        raise ValueError("as_of_ts must be a non-negative integer.")
    tau = _validate_number("tau_sec", tau_sec, minimum=0.0)
    if tau == 0:
        raise ValueError("tau_sec must be greater than zero.")
    attenuation_value = _validate_number(
        "attenuation", attenuation, minimum=0.0, maximum=1.0
    )
    if isinstance(max_hops, bool) or not isinstance(max_hops, int) or max_hops < 0:
        raise ValueError("max_hops must be a non-negative integer.")
    if amount_reference_paise is not None and (
        isinstance(amount_reference_paise, bool)
        or not isinstance(amount_reference_paise, int)
        or amount_reference_paise <= 0
    ):
        raise ValueError("amount_reference_paise must be a positive integer or None.")
    return tau, attenuation_value


def _signal_fingerprint(signal: RiskSignal) -> str:
    payload = signal.model_dump()
    payload["approved_reason_codes"] = sorted(signal.approved_reason_codes)
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _normalize_signals(
    risk_map: Mapping[str, RiskSignal | Mapping | Sequence[RiskSignal | Mapping]],
) -> tuple[list[RiskSignal], set[str], dict[str, set[str]]]:
    if not isinstance(risk_map, Mapping):
        raise ValueError("risk_map must map account tokens to timestamped risk signals.")

    signals: list[RiskSignal] = []
    tokens: set[str] = set()
    limitations: dict[str, set[str]] = {}
    seen_signals: set[str] = set()

    for token, value in risk_map.items():
        if not isinstance(token, str) or not token.strip():
            raise ValueError("risk_map keys must be non-empty account tokens.")
        tokens.add(token)
        if isinstance(value, (RiskSignal, Mapping)):
            candidates = [value]
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            candidates = list(value)
        else:
            raise ValueError(f"risk_map entry for {token!r} must contain risk signals.")

        for candidate in candidates:
            signal = RiskSignal.model_validate(candidate)
            if signal.account_token != token:
                raise ValueError(
                    f"risk_map key {token!r} does not match the signal account token."
                )
            if not math.isfinite(signal.score):
                raise ValueError("risk signal scores must be finite.")
            if signal.propagation_included:
                limitations.setdefault(token, set()).add(
                    "Signal already includes propagated evidence and was excluded to prevent duplicate propagation."
                )
                continue

            fingerprint = _signal_fingerprint(signal)
            if fingerprint in seen_signals:
                continue
            seen_signals.add(fingerprint)
            if signal.evidence_completeness != "COMPLETE":
                limitations.setdefault(token, set()).add(
                    f"Risk signal evidence completeness is {signal.evidence_completeness}."
                )
            if signal.history_completeness != "COMPLETE":
                limitations.setdefault(token, set()).add(
                    f"Risk signal history completeness is {signal.history_completeness}."
                )
            signals.append(signal)

    signals.sort(
        key=lambda signal: (
            signal.observation_ts,
            signal.observation_order is None,
            -1 if signal.observation_order is None else signal.observation_order,
            signal.model_provenance.model_name,
            signal.model_provenance.model_version,
            signal.model_provenance.evidence_source,
            signal.score,
            tuple(sorted(signal.approved_reason_codes)),
            signal.evidence_completeness,
            signal.history_completeness,
            signal.synthetic_data_mode,
        )
    )
    return signals, tokens, limitations


def _validate_token_banks(
    events: Sequence[LifecycleEvent],
    signals: Sequence[RiskSignal],
) -> None:
    bank_by_token: dict[str, str] = {}
    for event in events:
        for token, bank in (
            (event.src_token, event.src_bank),
            (event.dst_token, event.dst_bank),
        ):
            existing = bank_by_token.setdefault(token, bank)
            if existing != bank:
                raise ValueError(f"Lifecycle events assign conflicting banks to token {token!r}.")
    for signal in signals:
        event_bank = bank_by_token.get(signal.account_token)
        if event_bank is not None and signal.bank != event_bank:
            raise ValueError(
                f"Risk signal bank does not match lifecycle bank for token {signal.account_token!r}."
            )


def _signal_precedes_event(signal: RiskSignal, event: LifecycleEvent) -> bool:
    if signal.observation_ts < event.effective_ts:
        return True
    if signal.observation_ts > event.effective_ts:
        return False
    return (
        signal.observation_order is not None
        and signal.observation_order < event.event_order
    )


def _amount_weight(
    event: LifecycleEvent,
    amount_reference_paise: int | None,
) -> tuple[float, AmountWeightMode]:
    if amount_reference_paise is None:
        return 1.0, "UNWEIGHTED_NO_APPROVED_REFERENCE"
    if event.amount_paise is None or event.amount_mode != "EXACT_SYNTHETIC":
        return 1.0, "UNWEIGHTED_AMOUNT_UNAVAILABLE"
    try:
        ratio = event.amount_paise / amount_reference_paise
    except OverflowError:
        ratio = 0.0
    return (
        min(1.0, ratio),
        "WEIGHTED_BY_REFERENCE_AMOUNT",
    )


def _time_decay(delta_t: int, tau_sec: float) -> float:
    try:
        exponent = delta_t / tau_sec
    except OverflowError:
        return 0.0
    if not math.isfinite(exponent):
        return 0.0
    return math.exp(-exponent)


def _direct_path(signal: RiskSignal) -> EvidencePath:
    reasons = set(signal.approved_reason_codes)
    if signal.score >= DIRECT_HIGH_RISK_DEMO_THRESHOLD:
        reasons.add("DIRECT_HIGH_RISK_LINK")
    return EvidencePath(
        source_token=signal.account_token,
        source_observed_ts=signal.observation_ts,
        source_observation_order=signal.observation_order,
        source_score=signal.score,
        source_model_name=signal.model_provenance.model_name,
        source_model_version=signal.model_provenance.model_version,
        source_evidence_source=signal.model_provenance.evidence_source,
        source_reason_codes=tuple(sorted(signal.approved_reason_codes)),
        token_path=(signal.account_token,),
        txn_ids=(),
        steps=(),
        risk_score=signal.score,
        hop_depth=0,
        reason_codes=tuple(sorted(reasons)),
    )


def _path_from_state(state: _ActiveEvidence) -> EvidencePath:
    source = state.source
    return EvidencePath(
        source_token=source.account_token,
        source_observed_ts=source.observation_ts,
        source_observation_order=source.observation_order,
        source_score=source.score,
        source_model_name=source.model_provenance.model_name,
        source_model_version=source.model_provenance.model_version,
        source_evidence_source=source.model_provenance.evidence_source,
        source_reason_codes=tuple(sorted(source.approved_reason_codes)),
        token_path=state.token_path,
        txn_ids=state.txn_ids,
        steps=state.steps,
        risk_score=state.score,
        hop_depth=len(state.steps),
        reason_codes=tuple(sorted(state.reason_codes)),
    )


def _path_sort_key(path: EvidencePath) -> tuple:
    return (
        -path.risk_score,
        path.source_observed_ts,
        path.hop_depth,
        path.source_token,
        path.txn_ids,
        path.token_path,
        path.source_model_name,
        path.source_model_version,
        path.source_evidence_source,
        path.source_observation_order is None,
        -1 if path.source_observation_order is None else path.source_observation_order,
        path.source_reason_codes,
    )


def propagate_risk(
    edges: Sequence[LifecycleEvent | Mapping],
    risk_map: Mapping[str, RiskSignal | Mapping | Sequence[RiskSignal | Mapping]],
    *,
    as_of_ts: int,
    tau_sec: int | float = 3600,
    attenuation: int | float = 0.75,
    max_hops: int = 5,
    amount_reference_paise: int | None = None,
) -> dict[str, TokenPropagation]:
    """Propagate timestamped risk evidence over directed settled transfers.

    The candidate at each hop is ``upstream_risk * attenuation *
    amount_weight * exp(-delta_t / tau_sec)``. ``delta_t`` is the elapsed
    time from the source observation for the first hop, then from the previous
    settlement in that path. Aggregation is max-based; local, propagated, and
    combined risk remain separate. No approved aggregation contract exists, so
    ``combined_risk`` is always ``None``.

    A supplied ``amount_reference_paise`` is treated as a caller-approved
    synthetic reference. Without one, or when an exact event amount is not
    available, that hop is explicitly unweighted.
    """
    tau, attenuation_value = _validate_params(
        as_of_ts,
        tau_sec,
        attenuation,
        max_hops,
        amount_reference_paise,
    )
    if isinstance(edges, (str, bytes)) or not isinstance(edges, Sequence):
        raise ValueError("edges must be a sequence of versioned lifecycle events.")

    events = validate_event_stream(list(edges))
    signals, signal_tokens, limitations_by_token = _normalize_signals(risk_map)
    _validate_token_banks(events, signals)
    all_tokens = set(signal_tokens)
    for event in events:
        all_tokens.update((event.src_token, event.dst_token))
        if event.history_completeness != "COMPLETE":
            limitation = (
                f"Lifecycle history completeness is {event.history_completeness}."
            )
            limitations_by_token.setdefault(event.src_token, set()).add(limitation)
            limitations_by_token.setdefault(event.dst_token, set()).add(limitation)

    observed_signals = [signal for signal in signals if signal.observation_ts <= as_of_ts]
    future_signals = [signal for signal in signals if signal.observation_ts > as_of_ts]
    for signal in future_signals:
        limitations_by_token.setdefault(signal.account_token, set()).add(
            "Future risk signal was excluded at the requested as-of timestamp."
        )

    local_scores: dict[str, list[float]] = {}
    evidence_paths: dict[str, list[EvidencePath]] = {}
    local_reasons: dict[str, set[str]] = {}
    for signal in observed_signals:
        local_scores.setdefault(signal.account_token, []).append(signal.score)
        path = _direct_path(signal)
        evidence_paths.setdefault(signal.account_token, []).append(path)
        local_reasons.setdefault(signal.account_token, set()).update(path.reason_codes)

    settled_events: list[LifecycleEvent] = []
    settled_txn_ids: set[str] = set()
    ignored_nonsettled_tokens: set[str] = set()
    future_event_tokens: set[str] = set()
    for event in events:
        if event.effective_ts > as_of_ts:
            future_event_tokens.update((event.src_token, event.dst_token))
            continue
        if (
            event.event_type == "EXPLICIT_EXIT"
            or event.src_bank == "TRACE_BOUNDARY"
            or event.dst_bank == "TRACE_BOUNDARY"
        ):
            continue
        if event.event_type not in ("SETTLED", "SETTLED_AFTER_HOLD"):
            ignored_nonsettled_tokens.update((event.src_token, event.dst_token))
            continue
        if event.txn_id in settled_txn_ids:
            raise ValueError(
                f"Multiple settled lifecycle events found for transaction {event.txn_id!r}."
            )
        settled_txn_ids.add(event.txn_id)
        settled_events.append(event)

    for token in ignored_nonsettled_tokens:
        limitations_by_token.setdefault(token, set()).add(
            "Pending, held, released, or cancelled events were excluded from settled exposure."
        )
    for token in future_event_tokens:
        limitations_by_token.setdefault(token, set()).add(
            "Future lifecycle events were excluded at the requested as-of timestamp."
        )

    active: dict[str, list[_ActiveEvidence]] = {}
    introduced_signals: set[str] = set()
    for event in settled_events:
        for signal in observed_signals:
            if signal.account_token != event.src_token:
                continue
            fingerprint = _signal_fingerprint(signal)
            if fingerprint not in introduced_signals and _signal_precedes_event(signal, event):
                active.setdefault(signal.account_token, []).append(
                    _ActiveEvidence(
                        source=signal,
                        score=signal.score,
                        token_path=(signal.account_token,),
                        txn_ids=(),
                        steps=(),
                        last_ts=signal.observation_ts,
                        last_order=signal.observation_order,
                        reason_codes=frozenset(_direct_path(signal).reason_codes),
                    )
                )
                introduced_signals.add(fingerprint)
            elif (
                fingerprint not in introduced_signals
                and signal.observation_ts == event.effective_ts
                and signal.observation_order is None
            ):
                limitation = (
                    "Same-timestamp risk signal lacks a comparable observation order; "
                    "propagation across that event was excluded."
                )
                limitations_by_token.setdefault(signal.account_token, set()).add(limitation)
                limitations_by_token.setdefault(event.dst_token, set()).add(limitation)

        upstream_states = tuple(active.get(event.src_token, ()))
        for state in upstream_states:
            if len(state.steps) >= max_hops:
                continue
            if event.txn_id in state.txn_ids or event.dst_token in state.token_path:
                continue
            delta_t = event.effective_ts - state.last_ts
            if delta_t < 0:
                raise ValueError("A risk signal or path cannot precede event time.")
            weight, weight_mode = _amount_weight(event, amount_reference_paise)
            decay = _time_decay(delta_t, tau)
            candidate = state.score * attenuation_value * weight * decay
            if not math.isfinite(candidate) or not 0.0 <= candidate <= 1.0:
                raise ArithmeticError("Risk propagation produced an invalid score.")

            step = PropagationStep(
                event_id=event.event_id,
                txn_id=event.txn_id,
                effective_ts=event.effective_ts,
                src_token=event.src_token,
                dst_token=event.dst_token,
                upstream_risk=state.score,
                amount_weight=weight,
                decay_factor=decay,
                candidate_risk=candidate,
                delta_t_sec=delta_t,
                amount_weight_mode=weight_mode,
            )
            reasons = set(state.reason_codes)
            if event.src_bank != event.dst_bank:
                reasons.add("CROSS_BANK_LINK")
            if delta_t <= tau:
                reasons.add("RECENT_SETTLED_TRANSFER")
            if delta_t > 0:
                reasons.add("TEMPORAL_DECAY_APPLIED")
            if len(state.steps) + 1 >= 2:
                reasons.add("MULTI_HOP_EXPOSURE")

            propagated = _ActiveEvidence(
                source=state.source,
                score=candidate,
                token_path=state.token_path + (event.dst_token,),
                txn_ids=state.txn_ids + (event.txn_id,),
                steps=state.steps + (step,),
                last_ts=event.effective_ts,
                last_order=event.event_order,
                reason_codes=frozenset(reasons),
            )
            active.setdefault(event.dst_token, []).append(propagated)
            evidence_paths.setdefault(event.dst_token, []).append(
                _path_from_state(propagated)
            )
            local_reasons.setdefault(event.dst_token, set()).update(reasons)
            if weight_mode == "UNWEIGHTED_NO_APPROVED_REFERENCE":
                limitations_by_token.setdefault(event.dst_token, set()).add(
                    "Amount weighting was unweighted because no caller-approved reference amount was supplied."
                )
            elif weight_mode == "UNWEIGHTED_AMOUNT_UNAVAILABLE":
                limitations_by_token.setdefault(event.dst_token, set()).add(
                    "Amount weighting was unweighted because exact amount information was unavailable."
                )

    result: dict[str, TokenPropagation] = {}
    for token in sorted(all_tokens):
        paths = evidence_paths.get(token, [])
        paths.sort(key=_path_sort_key)
        local_risk = max(local_scores[token]) if token in local_scores else None
        propagated_scores = [path.risk_score for path in paths if path.hop_depth > 0]
        propagated_risk = max(propagated_scores) if propagated_scores else None
        best_path = paths[0] if paths else None
        supporting_txn_ids = tuple(
            dict.fromkeys(
                txn_id
                for path in paths
                if path.hop_depth > 0
                for txn_id in path.txn_ids
            )
        )
        path_modes = {
            step.amount_weight_mode
            for path in paths
            for step in path.steps
        }
        if not path_modes:
            amount_mode: AmountWeightMode = (
                "LOCAL_ONLY" if local_risk is not None else "NOT_APPLICABLE"
            )
        elif len(path_modes) == 1:
            amount_mode = next(iter(path_modes))
        else:
            amount_mode = "MIXED"

        reasons = set(local_reasons.get(token, set()))
        for path in paths:
            reasons.update(path.reason_codes)
        limitations = {
            "Risk linkage is investigative evidence, not proof of fraud.",
            "No combined risk was calculated; no approved aggregation contract is available.",
        }
        limitations.update(limitations_by_token.get(token, set()))
        result[token] = TokenPropagation(
            local_risk=local_risk,
            propagated_risk=propagated_risk,
            combined_risk=None,
            evidence_path=tuple(paths),
            supporting_txn_ids=supporting_txn_ids,
            observed_ts=None if best_path is None else best_path.source_observed_ts,
            hop_depth=max((path.hop_depth for path in paths), default=0),
            decay_applied=any(
                step.delta_t_sec > 0 for path in paths for step in path.steps
            ),
            amount_weight_mode=amount_mode,
            reason_codes=tuple(sorted(reasons)),
            limitations=tuple(sorted(limitations)),
        )
    return result
