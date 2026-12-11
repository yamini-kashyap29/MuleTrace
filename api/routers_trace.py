"""Authenticated trace and analyst case-workflow routes."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal, Protocol

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from api.auth import (
    AnalystIdentity,
    authorize_ledger_action,
    require_analyst,
    require_auditor_or_analyst,
)
from api.db import get_hub_connection, init_all_databases, resolve_db_paths
from api.ledger import (
    DEFAULT_HOLD_TTL_SEC,
    MAX_HOLD_TTL_SEC,
    LedgerError,
    get_tokenized_edges,
    hold_transaction,
    release_hold,
)
from api.trace_cases import (
    CaseStoreError,
    case_for_enforcement_transaction,
    create_case,
    finalize_case_enforcement,
    get_case,
    list_cases,
    update_case_decision,
)
from api.trace_history import (
    AmbiguousHistoryCutoffError,
    HistoryTransactionNotFoundError,
    InvalidAuditChainError,
    InvalidLifecycleHistoryError,
    TraceHistoryError,
    load_trace_history,
)
from api.scenario_replay import (
    ScenarioReplayError,
    ensure_scenario_context,
    scenario_data_dir,
    scenario_exit_classifications,
    scenario_risk_signal,
    scenario_risk_signals,
    validate_scenario_id,
)
from mulenet.intervention import evaluate_policy
from mulenet.trace_contracts import LifecycleEvent
from mulenet.tracer import trace_funds
from mulenet.xgb_model import APPROVED_REASON_CODES

DataContext = Literal[
    "PRIMARY_SYNTHETIC",
    "ISOLATED_REPLAY",
    "MOCK_FIXTURES",
    "SCENARIO_REPLAY",
]
Decision = Literal["APPROVE", "RELEASE", "OVERRIDE"]
_TOKEN_RE = re.compile(r"^tok_[A-Za-z0-9_-]{3,120}$")
_REFERENCE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,160}$")
_OPERATION_ID_PATTERN = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89aAbB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
_APPROVED_CODES = frozenset(APPROVED_REASON_CODES.values())
_LEGITIMATE_CODES = frozenset(
    {"BUSINESS_PEAK", "VERIFIED_LEGITIMATE_ACTIVITY", "INSUFFICIENT_EVIDENCE"}
)
_MOCK_FIXTURE = Path(__file__).resolve().parent / "mocks" / "scenarios.json"
_MOCK_SCENARIOS: dict[str, dict[str, Any]] | None = None


class AccountRestrictionAdapter(Protocol):
    """Track A-owned, idempotent and case-scoped restriction port.

    Implementations must not release restrictions owned by another case and
    must acknowledge externally confirmed changes with the request operation ID.
    No SQL-backed implementation is provided here.
    """

    mode: str

    def apply_restriction(
        self,
        *,
        account_token: str,
        bank_id: str,
        case_id: str,
        operation_id: str,
        analyst_id: str,
        synthetic: bool,
    ) -> dict[str, Any]: ...

    def release_restriction(
        self,
        *,
        account_token: str,
        bank_id: str,
        case_id: str,
        operation_id: str,
        analyst_id: str,
        reason_code: str,
        synthetic: bool,
    ) -> dict[str, Any]: ...


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class EvaluateRequest(StrictRequest):
    seed_txn_id: StrictStr = Field(min_length=1, max_length=160)
    start_ts: StrictInt = Field(ge=0)
    start_order: StrictInt | None = Field(default=None, ge=0)
    as_of_ts: StrictInt = Field(ge=0)
    as_of_order: StrictInt | None = Field(default=None, ge=0)
    data_context: DataContext = "PRIMARY_SYNTHETIC"
    scenario_id: StrictStr | None = Field(default=None, min_length=1, max_length=32)
    operation_id: StrictStr = Field(pattern=_OPERATION_ID_PATTERN)
    legitimate_activity_indicators: list[StrictStr] = Field(default_factory=list, max_length=16)


class DecisionRequest(StrictRequest):
    decision: Decision
    expected_version: StrictInt = Field(ge=1)
    operation_id: StrictStr = Field(pattern=_OPERATION_ID_PATTERN)
    reason_code: StrictStr
    data_context: DataContext = "PRIMARY_SYNTHETIC"
    scenario_id: StrictStr | None = Field(default=None, min_length=1, max_length=32)


class HoldRequest(StrictRequest):
    case_id: StrictStr = Field(min_length=1, max_length=160)
    expected_version: StrictInt = Field(ge=1)
    operation_id: StrictStr = Field(pattern=_OPERATION_ID_PATTERN)
    reason_code: StrictStr
    ttl_sec: StrictInt = Field(
        default=DEFAULT_HOLD_TTL_SEC,
        ge=1,
        le=MAX_HOLD_TTL_SEC,
    )
    data_context: DataContext = "PRIMARY_SYNTHETIC"
    scenario_id: StrictStr | None = Field(default=None, min_length=1, max_length=32)
    synthetic_confirmation: Literal[True]


class ReleaseRequest(StrictRequest):
    case_id: StrictStr = Field(min_length=1, max_length=160)
    expected_version: StrictInt = Field(ge=1)
    operation_id: StrictStr = Field(pattern=_OPERATION_ID_PATTERN)
    reason_code: StrictStr
    data_context: DataContext = "PRIMARY_SYNTHETIC"
    scenario_id: StrictStr | None = Field(default=None, min_length=1, max_length=32)
    synthetic_confirmation: Literal[True]


trace_router = APIRouter()


def _http_error(code: str, message: str, status: int) -> HTTPException:
    return HTTPException(status_code=status, detail={"error": code, "detail": message})


def _token_or_404(value: str) -> str:
    if not _TOKEN_RE.fullmatch(value):
        raise _http_error("ERR_TOKEN_REQUIRED", "Path identifier must be a tokenized account ID.", 404)
    return value


def _validate_scenario_context(
    data_context: DataContext,
    scenario_id: str | None,
) -> None:
    if data_context in ("MOCK_FIXTURES", "SCENARIO_REPLAY") and scenario_id is None:
        raise _http_error(
            "ERR_SCENARIO_REQUIRED",
            f"{data_context} requires an explicit scenario_id.",
            422,
        )
    if data_context not in ("MOCK_FIXTURES", "SCENARIO_REPLAY") and scenario_id is not None:
        raise _http_error(
            "ERR_SCENARIO_CONTEXT_MISMATCH",
            "scenario_id is accepted only with MOCK_FIXTURES or SCENARIO_REPLAY.",
            422,
        )
    if data_context == "SCENARIO_REPLAY" and scenario_id is not None:
        try:
            validate_scenario_id(scenario_id)
        except ScenarioReplayError as exc:
            raise _http_error(exc.code, str(exc), exc.status_code) from exc


def _data_dir(
    request: Request,
    context: DataContext,
    scenario_id: str | None = None,
) -> Path | None:
    if context == "PRIMARY_SYNTHETIC":
        override = getattr(request.app.state, "data_dir", None)
        data_dir = Path(override) if override is not None else None
        if not resolve_db_paths(data_dir).hub_db.exists():
            init_all_databases(data_dir)
        return data_dir
    if context == "ISOLATED_REPLAY":
        override = getattr(request.app.state, "replay_dir", None)
        if override is None:
            raise _http_error(
                "ERR_DATA_CONTEXT_UNAVAILABLE",
                "No isolated replay data context is configured.",
                409,
            )
        data_dir = Path(override)
        if not resolve_db_paths(data_dir).hub_db.exists():
            init_all_databases(data_dir)
        return data_dir
    if context == "SCENARIO_REPLAY":
        if scenario_id is None:
            raise _http_error(
                "ERR_SCENARIO_REQUIRED",
                "SCENARIO_REPLAY requires an explicit scenario_id.",
                422,
            )
        try:
            override = getattr(request.app.state, "replay_dir", None)
            data_dir = scenario_data_dir(scenario_id, override)
            ensure_scenario_context(data_dir, scenario_id)
        except ScenarioReplayError as exc:
            raise _http_error(exc.code, str(exc), exc.status_code) from exc
        return data_dir
    override = getattr(request.app.state, "mock_data_dir", None)
    if override is None:
        raise _http_error(
            "ERR_DATA_CONTEXT_UNAVAILABLE",
            "No isolated mock data context is configured.",
            409,
        )
    data_dir = Path(override)
    if not resolve_db_paths(data_dir).hub_db.exists():
        init_all_databases(data_dir)
    return data_dir


def _mock_scenarios() -> dict[str, dict[str, Any]]:
    global _MOCK_SCENARIOS
    if _MOCK_SCENARIOS is None:
        payload = json.loads(_MOCK_FIXTURE.read_text(encoding="utf-8"))
        _MOCK_SCENARIOS = {
            item["scenario_id"]: item for item in payload.get("scenarios", [])
        }
    return _MOCK_SCENARIOS


def _mock_scenario(scenario_id: str | None) -> dict[str, Any]:
    if scenario_id is None:
        raise _http_error(
            "ERR_SCENARIO_REQUIRED",
            "MOCK_FIXTURES requires an explicit scenario_id.",
            422,
        )
    scenario = _mock_scenarios().get(scenario_id)
    if scenario is None:
        raise _http_error("ERR_SCENARIO_NOT_FOUND", "Mock scenario was not found.", 404)
    return scenario


def _trace_bundle(
    *,
    account_token: str,
    seed_txn_id: str,
    start_ts: int,
    start_order: int | None,
    as_of_ts: int,
    as_of_order: int | None,
    data_context: DataContext,
    scenario_id: str | None,
    data_dir: Path | None,
) -> tuple[dict[str, Any], list[LifecycleEvent], str, dict[str, Any]]:
    if as_of_ts < start_ts:
        raise _http_error("ERR_INVALID_CUTOFF", "as_of_ts cannot precede start_ts.", 422)
    if data_context == "MOCK_FIXTURES":
        scenario = _mock_scenario(scenario_id)
        events = [
            LifecycleEvent.model_validate(item)
            for item in scenario.get("events", [])
        ]
        relevant = [event for event in events if event.txn_id == seed_txn_id]
        if not relevant:
            raise _http_error("ERR_SEED_NOT_FOUND", "Seed transaction is not in this scenario.", 404)
        history_status = "COMPLETE"
        history_details = {
            "audit_chain_verified": None,
            "limitations": ["MOCK_FIXTURES are deterministic examples, not ledger records."],
        }
    else:
        try:
            history = load_trace_history(
                data_dir=data_dir,
                as_of_ts=as_of_ts,
                as_of_order=as_of_order,
                seed_txn_id=seed_txn_id,
                exit_classifications=(
                    scenario_exit_classifications(scenario_id)
                    if data_context == "SCENARIO_REPLAY" and scenario_id is not None
                    else None
                ),
            )
        except HistoryTransactionNotFoundError as exc:
            raise _http_error("ERR_SEED_NOT_FOUND", str(exc), 404) from exc
        except AmbiguousHistoryCutoffError as exc:
            raise _http_error("ERR_AMBIGUOUS_CUTOFF", str(exc), 422) from exc
        except InvalidAuditChainError as exc:
            raise _http_error("ERR_INVALID_AUDIT_CHAIN", str(exc), 409) from exc
        except (InvalidLifecycleHistoryError, TraceHistoryError) as exc:
            raise _http_error("ERR_INVALID_TRACE_HISTORY", str(exc), 409) from exc
        events = list(history.events)
        history_status = history.history_status
        history_details = {
            "audit_chain_verified": history.audit_chain_verified,
            "audit_entries_checked": history.audit_entries_checked,
            "limitations": list(history.limitations),
        }
    try:
        result = trace_funds(
            seed_txn_id,
            start_ts,
            as_of_ts,
            events,
            start_order=start_order,
            as_of_order=as_of_order,
            attribution_method="SEED_PRIORITY",
            amount_mode="EXACT_SYNTHETIC",
        )
    except (ValueError, KeyError) as exc:
        raise _http_error("ERR_TRACE_INVALID", str(exc), 422) from exc
    if result.get("seed_account_token") != account_token:
        raise _http_error("ERR_SEED_ACCOUNT_MISMATCH", "Seed does not belong to this token.", 404)
    result["history_completeness"] = (
        "COMPLETE" if history_status == "COMPLETE" else "PARTIAL"
    )
    result["limitations"] = list(result.get("limitations", [])) + history_details["limitations"]
    return result, events, history_status, history_details


def _reason_codes(values: Any) -> list[str]:
    parsed = values
    if isinstance(values, str):
        try:
            parsed = json.loads(values)
        except json.JSONDecodeError:
            return []
    if isinstance(parsed, dict):
        parsed = list(parsed.values())
    if not isinstance(parsed, list):
        return []
    result: list[str] = []
    for item in parsed:
        code = item.get("code") if isinstance(item, dict) else item
        if isinstance(code, str) and code in _APPROVED_CODES and code not in result:
            result.append(code)
    return result


def _public_mock_signal(signal: dict[str, Any], scenario_id: str) -> dict[str, Any]:
    provenance = signal.get("model_provenance")
    if isinstance(provenance, dict):
        public_provenance = {
            key: provenance[key]
            for key in ("model_name", "model_version")
            if isinstance(provenance.get(key), str)
        }
        public_provenance["evidence_source"] = f"fixture:{scenario_id}"
    else:
        public_provenance = None
    return {
        "account_token": signal.get("account_token"),
        "token_version": signal.get("token_version"),
        "bank": signal.get("bank"),
        "observation_ts": signal.get("observation_ts"),
        "observation_order": signal.get("observation_order"),
        "score": signal.get("score"),
        "model_provenance": public_provenance,
        "approved_reason_codes": _reason_codes(signal.get("approved_reason_codes", [])),
        "propagation_included": signal.get("propagation_included"),
        "evidence_completeness": signal.get("evidence_completeness", "UNKNOWN"),
        "history_completeness": signal.get("history_completeness", "UNKNOWN"),
        "synthetic_data_mode": "MOCK",
    }


def _signal_for_token(
    *,
    account_token: str,
    bank_id: str,
    as_of_ts: int,
    data_context: DataContext,
    scenario_id: str | None,
    data_dir: Path | None,
    as_of_order: int | None = None,
) -> dict[str, Any]:
    if data_context == "MOCK_FIXTURES":
        _validate_scenario_context(data_context, scenario_id)
        scenario = _mock_scenario(scenario_id)
        matches = [
            signal
            for signal in scenario.get("risk_signals", [])
            if signal.get("account_token") == account_token
            and signal.get("bank") == bank_id
            and signal.get("observation_ts", 0) <= as_of_ts
        ]
        return (
            _public_mock_signal(
                dict(max(matches, key=lambda item: item["observation_ts"])),
                scenario_id or "",
            )
            if matches
            else {}
        )

    if data_context == "SCENARIO_REPLAY" and scenario_id is not None:
        return scenario_risk_signal(
            data_dir=data_dir,
            scenario_id=scenario_id,
            account_token=account_token,
            bank_id=bank_id,
            as_of_ts=as_of_ts,
            as_of_order=as_of_order,
        )

    conn = get_hub_connection(data_dir)
    try:
        row = conn.execute(
            """
            SELECT signal_id, account_token, token_version, bank_id, ts_bucket,
                   risk_score, typology_flags_json
            FROM risk_signals
            WHERE account_token = ? AND bank_id = ? AND ts_bucket <= ?
            ORDER BY ts_bucket DESC, signal_id DESC LIMIT 1
            """,
            (account_token, bank_id, as_of_ts),
        ).fetchone()
        if row is None:
            return {}
        return {
            "signal_id": (
                row["signal_id"]
                if isinstance(row["signal_id"], str)
                and _REFERENCE_RE.fullmatch(row["signal_id"])
                else None
            ),
            "account_token": row["account_token"],
            "bank": row["bank_id"],
            "token_version": row["token_version"],
            "observation_ts": row["ts_bucket"],
            "score": row["risk_score"],
            "approved_reason_codes": _reason_codes(row["typology_flags_json"]),
            "propagation_included": None,
            "evidence_completeness": "UNKNOWN",
            "history_completeness": "UNKNOWN",
            "model_provenance": None,
            "synthetic_data_mode": "LIVE_SYNTHETIC",
        }
    finally:
        conn.close()


def _trusted_risk(
    request: Request,
    *,
    token: str,
    bank_id: str,
    signal: dict[str, Any],
    data_context: DataContext,
    scenario_id: str | None = None,
    as_of_ts: int | None = None,
    as_of_order: int | None = None,
) -> dict[str, Any]:
    if data_context == "MOCK_FIXTURES":
        score = signal.get("score")
        return {
            "combined_risk": score,
            "local_model_risk": None,
            "propagated_risk": None,
            "provenance": signal.get("model_provenance"),
            "reason_codes": signal.get("approved_reason_codes", []),
            "evidence_completeness": signal.get("evidence_completeness", "UNKNOWN"),
        }
    provider = getattr(request.app.state, "risk_provider", None)
    if provider is not None:
        predict = getattr(provider, "predict_risk", None)
        if not callable(predict):
            raise _http_error(
                "ERR_RISK_PROVIDER_INVALID",
                "Configured risk provider does not implement predict_risk.",
                503,
            )
        context: dict[str, Any] = {"data_context": data_context}
        if data_context == "SCENARIO_REPLAY":
            context.update(
                {
                    "scenario_id": scenario_id,
                    "as_of_ts": as_of_ts,
                    "as_of_order": as_of_order,
                }
            )
        result = predict(bank_id, token, context)
        if not isinstance(result, dict):
            raise _http_error("ERR_RISK_PROVIDER_INVALID", "Risk provider returned invalid data.", 503)
        if result.get("account_token", token) != token or result.get("bank_id", bank_id) != bank_id:
            raise _http_error("ERR_RISK_BINDING_MISMATCH", "Risk provider returned mismatched identity.", 409)
        if data_context == "SCENARIO_REPLAY" and result.get("simulated") is True:
            result = {}
        elif result:
            if data_context == "SCENARIO_REPLAY":
                observation_ts = result.get("observation_ts")
                observation_order = result.get("observation_order")
                if (
                    isinstance(observation_ts, bool)
                    or not isinstance(observation_ts, int)
                    or observation_ts < 0
                    or as_of_ts is None
                ):
                    raise _http_error(
                        "ERR_RISK_PROVIDER_INVALID",
                        "Scenario risk providers must return an authoritative observation_ts.",
                        503,
                    )
                if observation_ts > as_of_ts or (
                    observation_ts == as_of_ts
                    and as_of_order is not None
                    and (
                        isinstance(observation_order, bool)
                        or not isinstance(observation_order, int)
                        or observation_order > as_of_order
                    )
                ):
                    result = {}
            if result:
                provenance = result.get("model_provenance")
                if isinstance(provenance, dict):
                    provenance = {
                        key: provenance[key]
                        for key in ("model_name", "model_version")
                        if isinstance(provenance.get(key), str)
                    }
                    provenance["evidence_source"] = "configured_risk_provider"
                else:
                    provenance = None
                return {
                    "combined_risk": result.get("combined_risk"),
                    "local_model_risk": result.get("local_model_risk", result.get("risk_score")),
                    "propagated_risk": result.get("propagated_risk"),
                    "provenance": provenance,
                    "reason_codes": result.get("approved_reason_codes", []),
                    "evidence_completeness": result.get("evidence_completeness", "UNKNOWN"),
                    "observation_ts": result.get("observation_ts"),
                    "observation_order": result.get("observation_order"),
                    "propagation_included": result.get("propagation_included"),
                }
    if data_context == "SCENARIO_REPLAY":
        if signal.get("score") is not None:
            return {
                "combined_risk": signal["score"],
                "local_model_risk": None,
                "propagated_risk": None,
                "provenance": signal.get("model_provenance"),
                "reason_codes": signal.get("approved_reason_codes", []),
                "evidence_completeness": signal.get("evidence_completeness", "UNKNOWN"),
                "observation_ts": signal.get("observation_ts"),
                "observation_order": signal.get("observation_order"),
                "propagation_included": signal.get("propagation_included"),
            }
        return {
            "combined_risk": None,
            "local_model_risk": None,
            "propagated_risk": None,
            "provenance": None,
            "reason_codes": [],
            "evidence_completeness": "UNKNOWN",
            "observation_ts": None,
            "observation_order": None,
            "propagation_included": None,
        }
    return {
        "combined_risk": None,
        "local_model_risk": signal.get("score"),
        "propagated_risk": None,
        "provenance": signal.get("model_provenance"),
        "reason_codes": signal.get("approved_reason_codes", []),
        "evidence_completeness": signal.get("evidence_completeness", "UNKNOWN"),
    }


def _target_amount(
    trace_result: dict[str, Any],
    account_token: str,
) -> tuple[int | None, int | None, int | None, str]:
    if trace_result.get("amount_mode") == "EXACT_SYNTHETIC":
        amount = sum(
            int(item["amount_paise"])
            for item in trace_result.get("estimated_fund_locations", [])
            if item.get("account_token") == account_token
            and item.get("location_type") in ("RETAINED_IN_ACCOUNT", "RESERVED_AT_SENDER")
            and isinstance(item.get("amount_paise"), int)
        )
        return amount, None, None, "EXACT_SYNTHETIC"
    amount_range = trace_result.get("seed_amount_range_paise") or {}
    upper = amount_range.get("upper_bound_paise")
    if isinstance(upper, int):
        return None, 0, upper, "BANDED_ESTIMATE"
    return None, None, None, "UNAVAILABLE"


def _check_data_context(case: dict[str, Any], requested: DataContext) -> None:
    if case["data_context"] != requested:
        raise _http_error("ERR_DATA_CONTEXT_MISMATCH", "Case belongs to another data context.", 409)


def _case_error(exc: CaseStoreError) -> HTTPException:
    return _http_error(exc.code, str(exc), exc.status_code)


@trace_router.get("/trace/{account_id}")
def get_trace(
    account_id: str,
    request: Request,
    seed_txn_id: str = Query(..., min_length=1, max_length=160),
    start_ts: int = Query(..., ge=0),
    as_of_ts: int = Query(..., ge=0),
    start_order: int | None = Query(default=None, ge=0),
    as_of_order: int | None = Query(default=None, ge=1),
    data_context: DataContext = "PRIMARY_SYNTHETIC",
    scenario_id: str | None = Query(default=None, min_length=1, max_length=32),
    identity: AnalystIdentity = Depends(require_auditor_or_analyst),
) -> dict[str, Any]:
    del identity
    token = _token_or_404(account_id)
    _validate_scenario_context(data_context, scenario_id)
    data_dir = _data_dir(request, data_context, scenario_id)
    result, _, history_status, history_details = _trace_bundle(
        account_token=token,
        seed_txn_id=seed_txn_id,
        start_ts=start_ts,
        start_order=start_order,
        as_of_ts=as_of_ts,
        as_of_order=as_of_order,
        data_context=data_context,
        scenario_id=scenario_id,
        data_dir=data_dir,
    )
    return {
        "data_context": data_context,
        "history_status": history_status,
        "audit_chain_verified": history_details["audit_chain_verified"],
        "trace": result,
    }


@trace_router.get("/hub/signals")
def get_hub_signals(
    request: Request,
    account_token: str | None = Query(default=None, min_length=1, max_length=128),
    data_context: DataContext = "PRIMARY_SYNTHETIC",
    scenario_id: str | None = Query(default=None, min_length=1, max_length=32),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    identity: AnalystIdentity = Depends(require_auditor_or_analyst),
) -> dict[str, Any]:
    del identity
    if account_token is not None:
        _token_or_404(account_token)
    _validate_scenario_context(data_context, scenario_id)
    data_dir = _data_dir(request, data_context, scenario_id)
    if data_context == "MOCK_FIXTURES":
        scenario = _mock_scenario(scenario_id)
        rows = [
            _public_mock_signal(dict(signal), scenario_id or "")
            for signal in scenario.get("risk_signals", [])
            if account_token is None or signal.get("account_token") == account_token
        ]
        rows.sort(key=lambda item: (item.get("observation_ts", 0), item.get("account_token", "")))
        items = rows[offset : offset + limit]
        total = len(rows)
    elif data_context == "SCENARIO_REPLAY" and scenario_id is not None:
        total, items = scenario_risk_signals(
            data_dir=data_dir,
            scenario_id=scenario_id,
            account_token=account_token,
            limit=limit,
            offset=offset,
        )
    else:
        conn = get_hub_connection(data_dir)
        try:
            where = "WHERE account_token = ?" if account_token else ""
            params: tuple[Any, ...] = (account_token,) if account_token else ()
            total = int(conn.execute(f"SELECT COUNT(*) FROM risk_signals {where}", params).fetchone()[0])
            rows = conn.execute(
                f"""
                SELECT signal_id, account_token, token_version, bank_id, ts_bucket,
                       risk_score, typology_flags_json
                FROM risk_signals {where}
                ORDER BY ts_bucket DESC, signal_id
                LIMIT ? OFFSET ?
                """,
                (*params, limit, offset),
            ).fetchall()
            items = [
                {
                    "signal_id": (
                        row["signal_id"]
                        if isinstance(row["signal_id"], str)
                        and _REFERENCE_RE.fullmatch(row["signal_id"])
                        else None
                    ),
                    "account_token": row["account_token"],
                    "token_version": row["token_version"],
                    "bank": row["bank_id"],
                    "observation_ts": row["ts_bucket"],
                    "score": row["risk_score"],
                    "model_provenance": None,
                    "approved_reason_codes": _reason_codes(row["typology_flags_json"]),
                    "propagation_included": None,
                    "evidence_completeness": "UNKNOWN",
                    "history_completeness": "UNKNOWN",
                    "synthetic_data_mode": "LIVE_SYNTHETIC",
                }
                for row in rows
                if isinstance(row["account_token"], str)
                and _TOKEN_RE.fullmatch(row["account_token"])
            ]
        finally:
            conn.close()
    return {
        "data_context": data_context,
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": items,
    }


@trace_router.post("/interventions/{account_id}/evaluate")
def evaluate_intervention(
    account_id: str,
    body: EvaluateRequest,
    request: Request,
    identity: AnalystIdentity = Depends(require_analyst),
) -> dict[str, Any]:
    token = _token_or_404(account_id)
    _validate_scenario_context(body.data_context, body.scenario_id)
    data_dir = _data_dir(request, body.data_context, body.scenario_id)
    trace_result, events, history_status, _ = _trace_bundle(
        account_token=token,
        seed_txn_id=body.seed_txn_id,
        start_ts=body.start_ts,
        start_order=body.start_order,
        as_of_ts=body.as_of_ts,
        as_of_order=body.as_of_order,
        data_context=body.data_context,
        scenario_id=body.scenario_id,
        data_dir=data_dir,
    )
    seed_events = [
        event
        for event in events
        if event.txn_id == body.seed_txn_id and event.event_type in ("SETTLED", "EXPLICIT_EXIT")
    ]
    if len(seed_events) != 1:
        raise _http_error("ERR_SEED_NOT_SETTLED", "Seed must identify one settled transaction.", 409)
    seed = seed_events[0]
    signal = _signal_for_token(
        account_token=token,
        bank_id=seed.dst_bank,
        as_of_ts=body.as_of_ts,
        data_context=body.data_context,
        scenario_id=body.scenario_id,
        data_dir=data_dir,
        as_of_order=body.as_of_order,
    )
    trusted = _trusted_risk(
        request,
        token=token,
        bank_id=seed.dst_bank,
        signal=signal,
        data_context=body.data_context,
        scenario_id=body.scenario_id,
        as_of_ts=body.as_of_ts,
        as_of_order=body.as_of_order,
    )
    exact_amount, lower_bound, upper_bound, amount_mode = _target_amount(trace_result, token)
    synthetic_mode = "MOCK" if body.data_context == "MOCK_FIXTURES" else "LIVE_SYNTHETIC"
    try:
        policy = evaluate_policy(
            account_token=token,
            bank_id=seed.dst_bank,
            combined_risk=trusted["combined_risk"],
            local_model_risk=trusted["local_model_risk"],
            propagated_risk=trusted["propagated_risk"],
            attributed_amount_paise=exact_amount,
            attributed_amount_lower_bound_paise=lower_bound,
            attributed_amount_upper_bound_paise=upper_bound,
            evidence_completeness=trusted["evidence_completeness"],
            trace_completeness="COMPLETE" if history_status == "COMPLETE" else "PARTIAL",
            approved_reason_codes=trusted["reason_codes"],
            legitimate_activity_indicators=body.legitimate_activity_indicators,
            model_provenance=trusted["provenance"],
            as_of_ts=body.as_of_ts,
            synthetic_data_mode=synthetic_mode,
        )
    except ValueError as exc:
        raise _http_error("ERR_INVALID_POLICY_EVIDENCE", str(exc), 422) from exc

    workflow = (
        "PENDING_ANALYST_AUTH"
        if policy["recommended_level"] in ("RESTRICT", "RECOMMEND_LIEN")
        else "OPEN"
    )
    references = [
        f"event:{event.event_id}"
        for event in events
        if event.txn_id == body.seed_txn_id
    ]
    if signal.get("signal_id"):
        references.append(f"signal:{signal['signal_id']}")
    provenance = policy.get("model_provenance") or {}
    case_data: dict[str, Any] = {
        "account_token": token,
        "bank_id": seed.dst_bank,
        "seed_txn_id": body.seed_txn_id,
        "recommended_level": policy["recommended_level"],
        "enforced_level": policy["enforced_level"],
        "workflow_state": workflow,
        "reason_codes": policy["reason_codes"],
        "evidence_refs": references,
        "amount_mode": amount_mode,
        "score_provenance": provenance,
        "data_context": body.data_context,
        "synthetic_data_mode": synthetic_mode,
    }
    if amount_mode == "EXACT_SYNTHETIC":
        case_data["amount_paise"] = exact_amount
    elif amount_mode == "BANDED_ESTIMATE":
        case_data["amount_lower_bound_paise"] = lower_bound
        case_data["amount_upper_bound_paise"] = upper_bound
    try:
        case, duplicate = create_case(
            case_data,
            operation_id=body.operation_id,
            actor_id=identity.analyst_id,
            data_dir=data_dir,
        )
    except CaseStoreError as exc:
        raise _case_error(exc) from exc
    except ValueError as exc:
        raise _http_error("ERR_INVALID_CASE_METADATA", str(exc), 422) from exc
    return {
        **policy,
        "data_context": body.data_context,
        "case": case,
        "idempotent_replay": duplicate,
        "synthetic_demo": True,
    }


@trace_router.get("/interventions")
def get_interventions(
    request: Request,
    data_context: DataContext = "PRIMARY_SYNTHETIC",
    scenario_id: str | None = Query(default=None, min_length=1, max_length=32),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    identity: AnalystIdentity = Depends(require_auditor_or_analyst),
) -> dict[str, Any]:
    del identity
    _validate_scenario_context(data_context, scenario_id)
    data_dir = _data_dir(request, data_context, scenario_id)
    try:
        total, cases = list_cases(data_dir=data_dir, limit=limit, offset=offset)
    except ValueError as exc:
        raise _http_error("ERR_INVALID_PAGINATION", str(exc), 422) from exc
    return {"data_context": data_context, "total": total, "limit": limit, "offset": offset, "items": cases}


@trace_router.get("/interventions/cases/{case_id}")
def get_intervention_case(
    case_id: str,
    request: Request,
    data_context: DataContext = "PRIMARY_SYNTHETIC",
    scenario_id: str | None = Query(default=None, min_length=1, max_length=32),
    identity: AnalystIdentity = Depends(require_auditor_or_analyst),
) -> dict[str, Any]:
    del identity
    _validate_scenario_context(data_context, scenario_id)
    case = get_case(case_id, data_dir=_data_dir(request, data_context, scenario_id))
    if case is None:
        raise _http_error("ERR_CASE_NOT_FOUND", "Case was not found.", 404)
    _check_data_context(case, data_context)
    return {"data_context": data_context, "case": case}


def _adapter_ack(
    value: Any,
    *,
    operation_id: str,
) -> bool:
    return (
        isinstance(value, dict)
        and value.get("confirmed") is True
        and value.get("operation_id") == operation_id
        and isinstance(value.get("enforcement_reference"), str)
        and bool(_REFERENCE_RE.fullmatch(value["enforcement_reference"]))
    )


def _adapter_terminal_failure(value: Any, *, operation_id: str) -> bool:
    return (
        isinstance(value, dict)
        and value.get("terminal_failure") is True
        and value.get("operation_id") == operation_id
    )


@trace_router.post("/interventions/{case_id}/decision")
def post_intervention_decision(
    case_id: str,
    body: DecisionRequest,
    request: Request,
    identity: AnalystIdentity = Depends(require_analyst),
) -> dict[str, Any]:
    if not (body.data_context == "MOCK_FIXTURES" and body.scenario_id is None):
        _validate_scenario_context(body.data_context, body.scenario_id)
    data_dir = _data_dir(request, body.data_context, body.scenario_id)
    case = get_case(case_id, data_dir=data_dir)
    if case is None:
        raise _http_error("ERR_CASE_NOT_FOUND", "Case was not found.", 404)
    _check_data_context(case, body.data_context)
    if body.reason_code not in _APPROVED_CODES | _LEGITIMATE_CODES:
        raise _http_error("ERR_REASON_CODE", "Decision reason code is not approved.", 422)
    if body.decision in ("RELEASE", "OVERRIDE") and body.reason_code not in _LEGITIMATE_CODES:
        raise _http_error(
            "ERR_CUSTOMER_PROTECTION_REASON_REQUIRED",
            "Release or override requires a legitimate-activity or insufficient-evidence reason.",
            422,
        )
    if body.decision in ("RELEASE", "OVERRIDE") and case["enforced_level"] == "TEMPORARY_HOLD":
        raise _http_error(
            "ERR_CASE_TXN_RELEASE_REQUIRED",
            "Release this case's bound sender reservation through POST /transactions/{txn_id}/release.",
            409,
        )
    if case["last_operation_id"] == body.operation_id:
        if (
            case["decision_status"] != body.decision
            or body.reason_code not in case["reason_codes"]
        ):
            raise _http_error("ERR_IDEMPOTENCY_CONFLICT", "Operation ID was reused.", 409)
        if case["workflow_state"] != "ENFORCEMENT_PENDING":
            status = (
                "CONFIRMED"
                if case["workflow_state"] in ("ENFORCED", "RELEASED", "OVERRIDDEN")
                else "ENFORCEMENT_FAILED"
                if case["workflow_state"] == "ENFORCEMENT_FAILED"
                else "NOT_REQUIRED"
            )
            return {
                "case": case,
                "enforcement_status": status,
                "idempotent_replay": True,
                "synthetic_demo": True,
            }
    if body.decision == "APPROVE":
        if case["workflow_state"] not in ("PENDING_ANALYST_AUTH", "ENFORCEMENT_FAILED", "ENFORCEMENT_PENDING"):
            raise _http_error("ERR_INVALID_CASE_STATE", "Case is not awaiting analyst authorization.", 409)
        if case["recommended_level"] == "RECOMMEND_LIEN":
            workflow_state, enforced_level = "APPROVED", "NONE"
        elif case["recommended_level"] == "RESTRICT":
            workflow_state, enforced_level = "ENFORCEMENT_PENDING", "NONE_PENDING_AUTH"
        else:
            workflow_state, enforced_level = "APPROVED", "NONE"
    else:
        workflow_state = "OVERRIDDEN" if body.decision == "OVERRIDE" else "RELEASED"
        enforced_level = "NONE"
        restriction_may_be_active = (
            case["enforced_level"] == "ACCOUNT_RESTRICTION"
            or (
                case["recommended_level"] == "RESTRICT"
                and case["workflow_state"] in ("ENFORCEMENT_PENDING", "ENFORCEMENT_FAILED")
            )
        )
        if restriction_may_be_active:
            workflow_state = "ENFORCEMENT_PENDING"
            enforced_level = (
                "ACCOUNT_RESTRICTION"
                if case["enforced_level"] == "ACCOUNT_RESTRICTION"
                else "NONE_PENDING_AUTH"
            )

    try:
        updated, duplicate = update_case_decision(
            case_id,
            operation_id=body.operation_id,
            action=body.decision,
            expected_version=body.expected_version,
            reason_code=body.reason_code,
            workflow_state=workflow_state,
            enforced_level=enforced_level,
            actor_id=identity.analyst_id,
            data_dir=data_dir,
        )
    except CaseStoreError as exc:
        raise _case_error(exc) from exc
    if duplicate and updated["workflow_state"] not in (
        "ENFORCEMENT_PENDING",
        "ENFORCEMENT_FAILED",
    ):
        return {
            "case": updated,
            "idempotent_replay": True,
            "enforcement_status": "UNCHANGED",
            "synthetic_demo": True,
        }

    if body.decision == "APPROVE" and case["recommended_level"] == "RECOMMEND_LIEN":
        return {
            "case": updated,
            "enforcement_status": "SYNTHETIC_LIEN_RECOMMENDATION_ONLY",
            "synthetic_demo": True,
        }
    if body.decision == "APPROVE" and case["recommended_level"] != "RESTRICT":
        return {"case": updated, "enforcement_status": "NOT_REQUIRED", "synthetic_demo": True}
    if body.decision != "APPROVE" and workflow_state != "ENFORCEMENT_PENDING":
        return {"case": updated, "enforcement_status": "NOT_REQUIRED", "synthetic_demo": True}

    adapter: AccountRestrictionAdapter | None = getattr(request.app.state, "restriction_adapter", None)
    if adapter is None:
        return {
            "case": updated,
            "enforcement_status": "ENFORCEMENT_UNAVAILABLE",
            "detail": "No Track A account restriction adapter is registered.",
            "synthetic_demo": True,
        }
    if body.data_context == "MOCK_FIXTURES" and getattr(adapter, "mode", None) != "MOCK":
        return {
            "case": updated,
            "enforcement_status": "ENFORCEMENT_UNAVAILABLE",
            "detail": "Mock fixture enforcement requires a clearly labeled MOCK adapter.",
            "synthetic_demo": True,
        }
    if body.data_context != "MOCK_FIXTURES" and getattr(adapter, "mode", None) == "MOCK":
        return {
            "case": updated,
            "enforcement_status": "ENFORCEMENT_UNAVAILABLE",
            "detail": "A MOCK adapter cannot enforce in a live synthetic data context.",
            "synthetic_demo": True,
        }
    try:
        if body.decision == "APPROVE":
            raw_ack = adapter.apply_restriction(
                account_token=case["account_token"],
                bank_id=case["bank_id"],
                case_id=case_id,
                operation_id=body.operation_id,
                analyst_id=identity.analyst_id,
                synthetic=True,
            )
        else:
            raw_ack = adapter.release_restriction(
                account_token=case["account_token"],
                bank_id=case["bank_id"],
                case_id=case_id,
                operation_id=body.operation_id,
                analyst_id=identity.analyst_id,
                reason_code=body.reason_code,
                synthetic=True,
            )
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "error": "ERR_ENFORCEMENT_PENDING",
                "detail": "Adapter outcome is unknown; case remains pending for idempotent reconciliation.",
                "case": updated,
                "synthetic_demo": True,
            },
        ) from exc
    if _adapter_terminal_failure(raw_ack, operation_id=body.operation_id):
        failed_level = "ACCOUNT_RESTRICTION" if body.decision != "APPROVE" else "NONE"
        try:
            updated = finalize_case_enforcement(
                case_id,
                operation_id=body.operation_id,
                workflow_state="ENFORCEMENT_FAILED",
                enforced_level=failed_level,
                enforcement_state="FAILED",
                actor_id=identity.analyst_id,
                data_dir=data_dir,
            )
        except CaseStoreError as exc:
            raise _case_error(exc) from exc
        return {
            "case": updated,
            "enforcement_status": "ENFORCEMENT_FAILED",
            "synthetic_demo": True,
        }
    if not _adapter_ack(raw_ack, operation_id=body.operation_id):
        return {
            "case": updated,
            "enforcement_status": "ENFORCEMENT_PENDING",
            "detail": "Adapter did not provide a matching confirmed acknowledgement.",
            "synthetic_demo": True,
        }

    final_state = (
        "ENFORCED"
        if body.decision == "APPROVE"
        else "OVERRIDDEN"
        if body.decision == "OVERRIDE"
        else "RELEASED"
    )
    final_level = "ACCOUNT_RESTRICTION" if body.decision == "APPROVE" else "NONE"
    try:
        updated = finalize_case_enforcement(
            case_id,
            operation_id=body.operation_id,
            workflow_state=final_state,
            enforced_level=final_level,
            enforcement_state="PENDING" if body.decision == "APPROVE" else "RELEASED",
            actor_id=identity.analyst_id,
            data_dir=data_dir,
            enforcement_reference=raw_ack["enforcement_reference"],
        )
    except CaseStoreError as exc:
        raise _case_error(exc) from exc
    return {"case": updated, "enforcement_status": "CONFIRMED", "synthetic_demo": True}


def _validate_case_transaction(
    *,
    txn_id: str,
    case: dict[str, Any],
    data_dir: Path | None,
) -> dict[str, Any]:
    edges = get_tokenized_edges(data_dir=data_dir)
    matches = [edge for edge in edges if edge["txn_id"] == txn_id]
    if len(matches) != 1:
        raise _http_error("ERR_TXN_NOT_FOUND", "Transaction was not found in tokenized ledger history.", 404)
    edge = matches[0]
    if edge["src_token"] != case["account_token"] or edge["src_bank"] != case["bank_id"]:
        raise _http_error("ERR_CASE_TXN_MISMATCH", "Transaction is not bound to the case account.", 409)
    return edge


@trace_router.post("/transactions/{txn_id}/hold")
def post_transaction_hold(
    txn_id: str,
    body: HoldRequest,
    request: Request,
    identity: AnalystIdentity = Depends(require_analyst),
) -> dict[str, Any]:
    if body.data_context == "MOCK_FIXTURES":
        raise _http_error("ERR_ENFORCEMENT_UNAVAILABLE", "Mock fixtures have no mutable ledger.", 409)
    if not (body.data_context == "MOCK_FIXTURES" and body.scenario_id is None):
        _validate_scenario_context(body.data_context, body.scenario_id)
    data_dir = _data_dir(request, body.data_context, body.scenario_id)
    case = get_case(body.case_id, data_dir=data_dir)
    if case is None:
        raise _http_error("ERR_CASE_NOT_FOUND", "Case was not found.", 404)
    _check_data_context(case, body.data_context)
    if body.reason_code not in _APPROVED_CODES | _LEGITIMATE_CODES:
        raise _http_error("ERR_REASON_CODE", "Hold reason code is not approved.", 422)
    edge = _validate_case_transaction(txn_id=txn_id, case=case, data_dir=data_dir)
    binding = case_for_enforcement_transaction(txn_id, data_dir=data_dir)
    if (
        edge["status"] == "HELD"
        and binding is not None
        and binding["case_id"] == body.case_id
        and case["workflow_state"] == "ENFORCED"
        and case["last_operation_id"] == body.operation_id
    ):
        return {
            "case": case,
            "enforcement_status": "UNCHANGED",
            "idempotent_replay": True,
            "synthetic_demo": True,
        }
    if case["workflow_state"] not in (
        "PENDING_ANALYST_AUTH",
        "APPROVED",
        "ENFORCEMENT_FAILED",
        "ENFORCEMENT_PENDING",
    ):
        raise _http_error("ERR_INVALID_CASE_STATE", "Case is not eligible for a transaction hold.", 409)
    if edge["status"] == "HELD":
        if binding is None or binding["case_id"] != body.case_id:
            raise _http_error("ERR_CASE_TXN_MISMATCH", "Existing hold is not bound to this case.", 409)
    elif edge["status"] != "VALIDATED_PENDING_PROCESSING":
        raise _http_error("ERR_INVALID_TXN_STATE", "Only a pending transaction can be held.", 409)
    try:
        pending, duplicate = update_case_decision(
            body.case_id,
            operation_id=body.operation_id,
            action="HOLD",
            expected_version=body.expected_version,
            reason_code=body.reason_code,
            workflow_state="ENFORCEMENT_PENDING",
            enforced_level="NONE_PENDING_AUTH",
            actor_id=identity.analyst_id,
            data_dir=data_dir,
            enforcement_txn_id=txn_id,
        )
    except CaseStoreError as exc:
        raise _case_error(exc) from exc
    if duplicate and pending["workflow_state"] not in (
        "ENFORCEMENT_PENDING",
        "ENFORCEMENT_FAILED",
    ):
        return {"case": pending, "enforcement_status": "UNCHANGED", "idempotent_replay": True}
    authority = authorize_ledger_action(identity, "HOLD", "track_c_transaction_hold")
    try:
        result = hold_transaction(
            txn_id,
            edge["src_bank"],
            reason="Track C analyst-authorized synthetic review hold",
            ttl_sec=body.ttl_sec,
            authority=authority,
            data_dir=data_dir,
        )
    except LedgerError as exc:
        try:
            failed = finalize_case_enforcement(
                body.case_id,
                operation_id=body.operation_id,
                workflow_state="ENFORCEMENT_FAILED",
                enforced_level="NONE_PENDING_AUTH",
                enforcement_state="FAILED",
                actor_id=identity.analyst_id,
                data_dir=data_dir,
            )
        except CaseStoreError:
            failed = pending
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error": exc.code, "detail": exc.detail, "case": failed},
        ) from exc
    try:
        case_after = finalize_case_enforcement(
            body.case_id,
            operation_id=body.operation_id,
            workflow_state="ENFORCED",
            enforced_level="TEMPORARY_HOLD",
            enforcement_state="HELD",
            actor_id=identity.analyst_id,
            data_dir=data_dir,
            enforcement_reference=result.get("audit_event_id"),
        )
    except CaseStoreError as exc:
        raise _case_error(exc) from exc
    return {
        "case": case_after,
        "enforcement_status": "CONFIRMED",
        "ledger_result": {
            "txn_id": result["txn_id"],
            "status": result["status"],
            "reservation_bank": result["reservation_bank"],
            "hold_expires_ts": result["hold_expires_ts"],
            "sender_reserved_paise": result["sender_reserved_paise"],
            "destination_credited_paise": 0,
        },
        "synthetic_demo": True,
    }


@trace_router.post("/transactions/{txn_id}/release")
def post_transaction_release(
    txn_id: str,
    body: ReleaseRequest,
    request: Request,
    identity: AnalystIdentity = Depends(require_analyst),
) -> dict[str, Any]:
    if body.data_context == "MOCK_FIXTURES":
        raise _http_error("ERR_ENFORCEMENT_UNAVAILABLE", "Mock fixtures have no mutable ledger.", 409)
    if not (body.data_context == "MOCK_FIXTURES" and body.scenario_id is None):
        _validate_scenario_context(body.data_context, body.scenario_id)
    if body.reason_code not in _LEGITIMATE_CODES:
        raise _http_error(
            "ERR_CUSTOMER_PROTECTION_REASON_REQUIRED",
            "Hold release requires a legitimate-activity or insufficient-evidence reason.",
            422,
        )
    data_dir = _data_dir(request, body.data_context, body.scenario_id)
    case = get_case(body.case_id, data_dir=data_dir)
    if case is None:
        raise _http_error("ERR_CASE_NOT_FOUND", "Case was not found.", 404)
    _check_data_context(case, body.data_context)
    bound_case = case_for_enforcement_transaction(txn_id, data_dir=data_dir)
    if bound_case is None or bound_case["case_id"] != body.case_id:
        raise _http_error("ERR_CASE_TXN_MISMATCH", "Hold does not belong to this case.", 409)
    edge = _validate_case_transaction(txn_id=txn_id, case=case, data_dir=data_dir)
    if edge["status"] == "HELD" and edge["reservation_bank"] != edge["src_bank"]:
        raise _http_error("ERR_NOT_CASE_HELD", "Reservation is not held at the sender.", 409)
    if edge["status"] == "RELEASED" and case["workflow_state"] == "RELEASED":
        if case["last_operation_id"] == body.operation_id:
            return {
                "case": case,
                "enforcement_status": "UNCHANGED",
                "idempotent_replay": True,
                "synthetic_demo": True,
            }
    elif edge["status"] not in ("HELD", "RELEASED"):
        raise _http_error("ERR_NOT_CASE_HELD", "No active sender reservation belongs to this case.", 409)
    try:
        pending, duplicate = update_case_decision(
            body.case_id,
            operation_id=body.operation_id,
            action="RELEASE",
            expected_version=body.expected_version,
            reason_code=body.reason_code,
            workflow_state="ENFORCEMENT_PENDING",
            enforced_level="TEMPORARY_HOLD",
            actor_id=identity.analyst_id,
            data_dir=data_dir,
            enforcement_txn_id=txn_id,
        )
    except CaseStoreError as exc:
        raise _case_error(exc) from exc
    if duplicate and pending["workflow_state"] not in (
        "ENFORCEMENT_PENDING",
        "ENFORCEMENT_FAILED",
    ):
        return {"case": pending, "enforcement_status": "UNCHANGED", "idempotent_replay": True}
    authority = authorize_ledger_action(identity, "RELEASE_HOLD", "track_c_customer_protection_release")
    try:
        result = release_hold(
            txn_id,
            edge["src_bank"],
            reason="Track C analyst-authorized legitimate-customer release",
            authority=authority,
            data_dir=data_dir,
        )
    except LedgerError as exc:
        try:
            failed = finalize_case_enforcement(
                body.case_id,
                operation_id=body.operation_id,
                workflow_state="ENFORCEMENT_FAILED",
                enforced_level="TEMPORARY_HOLD",
                enforcement_state="FAILED",
                actor_id=identity.analyst_id,
                data_dir=data_dir,
            )
        except CaseStoreError:
            failed = pending
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error": exc.code, "detail": exc.detail, "case": failed},
        ) from exc
    try:
        case_after = finalize_case_enforcement(
            body.case_id,
            operation_id=body.operation_id,
            workflow_state="RELEASED",
            enforced_level="NONE",
            enforcement_state="RELEASED",
            actor_id=identity.analyst_id,
            data_dir=data_dir,
            enforcement_reference=result.get("audit_event_id"),
        )
    except CaseStoreError as exc:
        raise _case_error(exc) from exc
    return {
        "case": case_after,
        "enforcement_status": "RELEASED",
        "ledger_result": {
            "txn_id": result["txn_id"],
            "status": result["status"],
            "reservation_bank": edge["reservation_bank"],
            "sender_reserved_paise": result["sender_reserved_paise"],
            "destination_credited_paise": 0,
        },
        "synthetic_demo": True,
    }