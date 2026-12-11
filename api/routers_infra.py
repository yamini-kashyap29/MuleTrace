"""
FastAPI infrastructure routes and Member B/C integration hooks (Feature A5).

Exposes:
- ``POST /transactions/ingest`` (authenticated bank event ingestion)
- ``GET  /banks/{bank_code}/status`` (authorized aggregate synthetic bank stats)
- ``GET  /audit`` (authorized tamper-evident hash-chained audit logs)
- ``POST /replay/start`` (authorized controlled synthetic replay)
- ``POST /replay/reset`` (authorized isolated replay session reset)

All routes preserve existing MuleNet endpoints and mount under both ``/`` and ``/api``.
"""

from __future__ import annotations

import os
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
from api.bank_service import TransactionRejectedError, ingest_transaction
from api.db import get_bank_connection, get_hub_connection, init_all_databases, resolve_db_paths
from api.ledger import LedgerError, get_tokenized_edges
from api.replay import reset_replay, resolve_replay_dir, run_replay
from api.scenario_replay import (
    ScenarioReplayError,
    ensure_scenario_context,
    get_scenario_status,
    reset_scenario_replay,
    run_scenario_replay,
    scenario_data_dir,
    validate_scenario_id,
)
from mulenet.audit import query_audit_logs, verify_audit_chain
from mulenet.privacy import SUPPORTED_BANKS, PrivacyConfigError

# ---------------------------------------------------------------------------
# Integration Adapter Interfaces for Members B (ML) & C (Tracing/Intervention)
# ---------------------------------------------------------------------------


class RiskPredictorPort(Protocol):
    """Adapter interface for Member B's local XGBoost + SHAP scorer."""

    def predict_risk(self, bank_id: str, account_token: str, context: dict[str, Any]) -> dict[str, Any]: ...


class InterventionPolicyPort(Protocol):
    """Adapter interface for Member C's propagation and 4-tier policy engine."""

    def recommend_action(
        self,
        account_token: str,
        risk_score: float,
        edges: list[dict[str, Any]],
    ) -> dict[str, Any]: ...


class SimulatedRiskAdapter:
    """Deterministic placeholder used until Member B's XGBoost scorer is wired."""

    def predict_risk(self, bank_id: str, account_token: str, context: dict[str, Any]) -> dict[str, Any]:
        return {
            "simulated": True,
            "model": "simulated_stub",
            "bank_id": bank_id,
            "account_token": account_token,
            "risk_score": None,
            "note": "Simulated adapter: transaction remains pending review.",
        }


class SimulatedInterventionAdapter:
    """Deterministic placeholder used until Member C's intervention module is wired."""

    def recommend_action(
        self,
        account_token: str,
        risk_score: float | None,
        edges: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return {
            "simulated": True,
            "account_token": account_token,
            "recommended_level": "PENDING_REVIEW",
            "auto_settled": False,
            "edge_count": len(edges),
            "note": "Simulated policy hook: missing ML/policy never auto-settles payments.",
        }


# Exported hooks for downstream integration (never exposed as unsecured HTTP routes)
INTEGRATION_HOOKS = {
    "risk_predictor": SimulatedRiskAdapter(),
    "intervention_policy": SimulatedInterventionAdapter(),
    "authorize_ledger_action": authorize_ledger_action,
    "get_tokenized_edges": get_tokenized_edges,
}


# ---------------------------------------------------------------------------
# Strict Request Schemas
# ---------------------------------------------------------------------------


class IngestTransactionRequest(BaseModel):
    """Strict schema preventing client overrides of server time, paths, or authority."""

    model_config = ConfigDict(extra="forbid")

    txn_id: str = Field(min_length=1, max_length=128)
    src_bank: str = Field(min_length=2, max_length=16)
    dst_bank: str = Field(min_length=2, max_length=16)
    src_account: str | None = Field(default=None, min_length=1, max_length=128)
    dst_account: str | None = Field(default=None, min_length=1, max_length=128)
    src_token: str | None = Field(default=None, min_length=1, max_length=128)
    dst_token: str | None = Field(default=None, min_length=1, max_length=128)
    amount_paise: StrictInt
    currency: str = Field(min_length=1, max_length=8)
    channel: str = Field(min_length=1, max_length=32)
    ts: StrictInt
    nonce: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=128)
    auth_key_version: str = Field(min_length=1, max_length=16)
    mac: str = Field(min_length=1, max_length=128)


class ReplayStartRequest(BaseModel):
    """Replay request; ignores any spoofed analyst_id/actor_id in body."""

    model_config = ConfigDict(extra="ignore")

    mode: Literal["step", "run"] = "step"
    max_events: StrictInt = Field(default=5, ge=1, le=50)
    session_id: str = Field(default="default_demo", min_length=1, max_length=64)


class ReplayResetRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    session_id: str = Field(default="default_demo", min_length=1, max_length=64)


class ScenarioReplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    operation_id: StrictStr = Field(
        pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89aAbB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
    )
    expected_generation: StrictInt = Field(ge=0)
    expected_step: StrictInt = Field(ge=0)
    mode: Literal["step", "run"] = "step"
    max_events: StrictInt = Field(default=1, ge=1, le=5)


class ScenarioResetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    operation_id: StrictStr = Field(
        pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89aAbB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
    )
    expected_generation: StrictInt = Field(ge=0)


# ---------------------------------------------------------------------------
# Router & Handlers
# ---------------------------------------------------------------------------

infra_router = APIRouter()


def _data_dir(request: Request) -> Path | None:
    override = getattr(request.app.state, "data_dir", None)
    return Path(override) if override is not None else None


def _replay_dir(request: Request) -> Path | None:
    override = getattr(request.app.state, "replay_dir", None)
    if override is not None:
        return Path(override)
    if os.environ.get("MULETRACE_REPLAY_DIR"):
        return resolve_replay_dir(None)
    return None


def _ensure_initialized(data_dir: Path | None) -> None:
    paths = resolve_db_paths(data_dir)
    if not paths.hub_db.exists():
        init_all_databases(data_dir)


@infra_router.post("/transactions/ingest")
def post_ingest_transaction(
    body: IngestTransactionRequest,
    request: Request,
) -> dict[str, Any]:
    """
    Authenticate, replay-check, and persist a transaction into SQLite without
    premature settlement. Uses server clock and server database paths only.
    """
    data_dir = _data_dir(request)
    _ensure_initialized(data_dir)
    event = body.model_dump(exclude_none=True)

    try:
        res = ingest_transaction(event, replay_mode=False, data_dir=data_dir)
    except TransactionRejectedError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.to_dict()) from exc
    except PrivacyConfigError as exc:
        raise HTTPException(
            status_code=503,
            detail={"error": "ERR_PRIVACY_UNCONFIGURED", "detail": str(exc)},
        ) from exc

    # Omit idempotency_key echo beyond standard privacy-reduced response
    return {
        "txn_id": res["txn_id"],
        "status": res["status"],
        "idempotent_replay": res["idempotent_replay"],
        "amount_paise": res["amount_paise"],
        "currency": res["currency"],
        "src_bank": res["src_bank"],
        "dst_bank": res["dst_bank"],
        "src_account_token": res["src_account_token"],
        "dst_account_token": res["dst_account_token"],
        "token_version": res["token_version"],
        "ts": res["ts"],
        "audit_event_id": res.get("audit_event_id"),
        "assessment": INTEGRATION_HOOKS["intervention_policy"].recommend_action(
            res["src_account_token"],
            None,
            [],
        ),
    }


@infra_router.get("/banks/{bank_code}/status")
def get_bank_status(
    bank_code: str,
    request: Request,
    identity: AnalystIdentity = Depends(require_auditor_or_analyst),
) -> dict[str, Any]:
    """
    Return aggregate synthetic banking metrics without exposing raw account IDs
    or individual customer balances.
    """
    if bank_code not in SUPPORTED_BANKS:
        raise HTTPException(
            status_code=400,
            detail={"error": "ERR_INVALID_BANK", "detail": f"Unsupported bank '{bank_code}'."},
        )

    data_dir = _data_dir(request)
    paths = resolve_db_paths(data_dir)
    if not paths.bank_dbs[bank_code].exists():
        raise HTTPException(
            status_code=404,
            detail={"error": "ERR_BANK_NOT_INITIALIZED", "detail": f"Database for {bank_code} not initialized."},
        )

    conn = get_bank_connection(bank_code, data_dir=data_dir)
    try:
        accounts_count = int(conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0])
        tx_count = int(conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0])
        held_paise = int(
            conn.execute(
                "SELECT COALESCE(SUM(reserved_paise), 0) FROM accounts"
            ).fetchone()[0]
        )
        rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM transactions GROUP BY status"
        ).fetchall()
        status_counts = {str(r["status"]): int(r["cnt"]) for r in rows}
    finally:
        conn.close()

    return {
        "bank_code": bank_code,
        "accounts_count": accounts_count,
        "transactions_count": tx_count,
        "status_counts": status_counts,
        "total_held_paise": held_paise,
        "synthetic_prototype": True,
        "authenticated_as": {
            "analyst_id": identity.analyst_id,
            "role": identity.role,
        },
    }


@infra_router.get("/audit")
def get_audit_logs(
    request: Request,
    verify_chain: bool = True,
    action: str | None = None,
    data_context: Literal["PRIMARY_SYNTHETIC", "ISOLATED_REPLAY", "SCENARIO_REPLAY"] = "PRIMARY_SYNTHETIC",
    scenario_id: str | None = Query(default=None, min_length=1, max_length=32),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    identity: AnalystIdentity = Depends(require_auditor_or_analyst),
) -> dict[str, Any]:
    """Return authorized, paginated, tamper-evident hash-chained audit logs."""
    if data_context == "SCENARIO_REPLAY":
        if scenario_id is None:
            raise HTTPException(
                status_code=422,
                detail={"error": "ERR_SCENARIO_REQUIRED", "detail": "SCENARIO_REPLAY requires scenario_id."},
            )
        try:
            validate_scenario_id(scenario_id)
        except ScenarioReplayError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"error": exc.code, "detail": str(exc)},
            ) from exc
        data_dir = scenario_data_dir(scenario_id, _replay_dir(request))
        ensure_scenario_context(data_dir, scenario_id)
    elif scenario_id is not None:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "ERR_SCENARIO_CONTEXT_MISMATCH",
                "detail": "scenario_id is accepted only with SCENARIO_REPLAY.",
            },
        )
    elif data_context == "ISOLATED_REPLAY":
        replay_dir = _replay_dir(request)
        if replay_dir is None:
            raise HTTPException(
                status_code=409,
                detail={"error": "ERR_DATA_CONTEXT_UNAVAILABLE", "detail": "No replay context is configured."},
            )
        data_dir = replay_dir
    else:
        data_dir = _data_dir(request)
    paths = resolve_db_paths(data_dir)
    if not paths.hub_db.exists():
        init_all_databases(data_dir)

    conn = get_hub_connection(data_dir=data_dir)
    try:
        total, items = query_audit_logs(
            conn, action=action, limit=limit, offset=offset
        )
        verification = (
            verify_audit_chain(conn)
            if verify_chain
            else {"chain_valid": None, "checked_count": 0, "first_invalid_seq": None, "reason": None}
        )
    finally:
        conn.close()

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "chain_valid": verification["chain_valid"],
        "checked_count": verification["checked_count"],
        "first_invalid_seq": verification["first_invalid_seq"],
        "chain_reason": verification["reason"],
        "chain_guarantee": "tamper_evident_unanchored_sha256_chain",
        "data_context": data_context,
        "scenario_id": scenario_id,
        "authenticated_as": {
            "analyst_id": identity.analyst_id,
            "role": identity.role,
        },
        "items": items,
    }


@infra_router.post("/replay/start")
def post_replay_start(
    body: ReplayStartRequest,
    request: Request,
    identity: AnalystIdentity = Depends(require_analyst),
) -> dict[str, Any]:
    """Advance controlled synthetic replay in step or bounded run mode."""
    try:
        return run_replay(
            identity,
            mode=body.mode,
            max_events=body.max_events,
            session_id=body.session_id,
            replay_dir=_replay_dir(request),
        )
    except PrivacyConfigError as exc:
        raise HTTPException(
            status_code=503,
            detail={"error": "ERR_PRIVACY_UNCONFIGURED", "detail": str(exc)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": "ERR_INVALID_REPLAY", "detail": str(exc)}) from exc


@infra_router.post("/replay/reset")
def post_replay_reset(
    body: ReplayResetRequest,
    request: Request,
    identity: AnalystIdentity = Depends(require_analyst),
) -> dict[str, Any]:
    """Reset the isolated synthetic replay session without touching main DBs."""
    try:
        return reset_replay(
            identity,
            session_id=body.session_id,
            replay_dir=_replay_dir(request),
            primary_data_dir=_data_dir(request),
        )
    except PrivacyConfigError as exc:
        raise HTTPException(
            status_code=503,
            detail={"error": "ERR_PRIVACY_UNCONFIGURED", "detail": str(exc)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": "ERR_INVALID_REPLAY", "detail": str(exc)}) from exc


@infra_router.get("/replay/scenarios/{scenario_id}")
def get_scenario_replay_status(
    scenario_id: str,
    request: Request,
    identity: AnalystIdentity = Depends(require_auditor_or_analyst),
) -> dict[str, Any]:
    del identity
    try:
        return get_scenario_status(
            scenario_id=scenario_id,
            replay_dir=_replay_dir(request),
        )
    except ScenarioReplayError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error": exc.code, "detail": str(exc)},
        ) from exc


@infra_router.post("/replay/scenarios/{scenario_id}/start")
def post_scenario_replay_start(
    scenario_id: str,
    body: ScenarioReplayRequest,
    request: Request,
    identity: AnalystIdentity = Depends(require_analyst),
) -> dict[str, Any]:
    try:
        return run_scenario_replay(
            identity,
            scenario_id=scenario_id,
            operation_id=body.operation_id,
            expected_generation=body.expected_generation,
            expected_step=body.expected_step,
            mode=body.mode,
            max_events=body.max_events,
            replay_dir=_replay_dir(request),
        )
    except ScenarioReplayError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error": exc.code, "detail": str(exc)},
        ) from exc
    except PrivacyConfigError as exc:
        raise HTTPException(
            status_code=503,
            detail={"error": "ERR_PRIVACY_UNCONFIGURED", "detail": str(exc)},
        ) from exc
    except LedgerError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error": exc.code, "detail": exc.detail},
        ) from exc


@infra_router.post("/replay/scenarios/{scenario_id}/reset")
def post_scenario_replay_reset(
    scenario_id: str,
    body: ScenarioResetRequest,
    request: Request,
    identity: AnalystIdentity = Depends(require_analyst),
) -> dict[str, Any]:
    try:
        return reset_scenario_replay(
            identity,
            scenario_id=scenario_id,
            operation_id=body.operation_id,
            expected_generation=body.expected_generation,
            replay_dir=_replay_dir(request),
            primary_data_dir=_data_dir(request),
        )
    except ScenarioReplayError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error": exc.code, "detail": str(exc)},
        ) from exc
