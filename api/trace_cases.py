"""Privacy-reduced persistent case metadata for Track C."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from api.db import (
    begin_immediate_with_retry,
    get_hub_connection,
    init_all_databases,
    resolve_db_paths,
)
from mulenet.audit import append_audit_event, verify_audit_chain
from mulenet.privacy import SUPPORTED_BANKS
from mulenet.xgb_model import APPROVED_REASON_CODES

CASE_STATES = frozenset(
    {
        "OPEN",
        "PENDING_ANALYST_AUTH",
        "APPROVED",
        "ENFORCEMENT_PENDING",
        "ENFORCEMENT_FAILED",
        "ENFORCED",
        "RELEASED",
        "OVERRIDDEN",
    }
)
_LEVELS = frozenset(
    {
        "MONITOR",
        "VERIFY",
        "RESTRICT",
        "RECOMMEND_LIEN",
        "PENDING_REVIEW",
        "NONE",
        "NONE_PENDING_AUTH",
        "TEMPORARY_HOLD",
        "ACCOUNT_RESTRICTION",
    }
)
_REASON_CODES = frozenset(APPROVED_REASON_CODES.values()) | frozenset(
    {
        "BUSINESS_PEAK",
        "VERIFIED_LEGITIMATE_ACTIVITY",
        "INSUFFICIENT_EVIDENCE",
        "ANALYST_APPROVED",
        "ANALYST_RELEASE",
        "ANALYST_OVERRIDE",
    }
)
_TOKEN_RE = re.compile(r"^tok_[A-Za-z0-9_-]{3,120}$")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,160}$")
_PROVENANCE_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")
_JSON_FIELDS = {
    "reason_codes": "reason_codes_json",
    "evidence_refs": "evidence_refs_json",
    "score_provenance": "score_provenance_json",
}


class CaseStoreError(RuntimeError):
    """A safe, structured case-store failure."""

    def __init__(self, code: str, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _require_valid_audit_chain(conn: sqlite3.Connection) -> None:
    verification = verify_audit_chain(conn)
    if not verification["chain_valid"]:
        raise CaseStoreError(
            "ERR_INVALID_AUDIT_CHAIN",
            "Case mutation refused because the hub audit chain is invalid.",
        )


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _now(now_ts: int | None) -> int:
    if now_ts is None:
        return int(time.time())
    if isinstance(now_ts, bool) or not isinstance(now_ts, int) or now_ts < 0:
        raise ValueError("now_ts must be a non-negative integer")
    return now_ts


def _validate_case_input(case: dict[str, Any]) -> None:
    required = {
        "account_token",
        "bank_id",
        "seed_txn_id",
        "recommended_level",
        "enforced_level",
        "workflow_state",
        "reason_codes",
        "evidence_refs",
        "amount_mode",
        "score_provenance",
        "data_context",
        "synthetic_data_mode",
    }
    optional = {
        "case_id",
        "amount_paise",
        "amount_lower_bound_paise",
        "amount_upper_bound_paise",
    }
    if not required.issubset(case) or set(case) - required - optional:
        raise ValueError("case metadata does not match the allowlisted case contract")
    if "case_id" in case and (
        not isinstance(case["case_id"], str)
        or not _IDENTIFIER_RE.fullmatch(case["case_id"])
    ):
        raise ValueError("case_id is invalid")
    if not isinstance(case["account_token"], str) or not _TOKEN_RE.fullmatch(case["account_token"]):
        raise ValueError("account_token must be a tokenized identifier")
    if case["bank_id"] not in SUPPORTED_BANKS:
        raise ValueError("bank_id is unsupported")
    if not isinstance(case["seed_txn_id"], str) or not _IDENTIFIER_RE.fullmatch(case["seed_txn_id"]):
        raise ValueError("seed_txn_id is invalid")
    if case["recommended_level"] not in _LEVELS or case["enforced_level"] not in _LEVELS:
        raise ValueError("case level is unsupported")
    if case["workflow_state"] not in CASE_STATES:
        raise ValueError("workflow_state is unsupported")
    if case["amount_mode"] not in ("EXACT_SYNTHETIC", "BANDED_ESTIMATE", "UNAVAILABLE"):
        raise ValueError("amount_mode is unsupported")
    if case["data_context"] not in (
        "PRIMARY_SYNTHETIC",
        "ISOLATED_REPLAY",
        "MOCK_FIXTURES",
        "SCENARIO_REPLAY",
    ):
        raise ValueError("data_context is unsupported")
    if case["synthetic_data_mode"] not in ("MOCK", "LIVE_SYNTHETIC"):
        raise ValueError("synthetic_data_mode is unsupported")
    codes = case["reason_codes"]
    if not isinstance(codes, list) or any(
        not isinstance(code, str) or code not in _REASON_CODES for code in codes
    ):
        raise ValueError("case reason_codes contain unsupported values")
    if len(codes) != len(set(codes)):
        raise ValueError("case reason_codes must be unique")
    refs = case["evidence_refs"]
    if not isinstance(refs, list) or len(refs) > 500:
        raise ValueError("evidence_refs must be a bounded list")
    if any(not isinstance(ref, str) or not _IDENTIFIER_RE.fullmatch(ref) for ref in refs):
        raise ValueError("evidence_refs must contain allowlisted identifiers")
    if not isinstance(case["score_provenance"], dict):
        raise ValueError("score_provenance must be an allowlisted object")
    provenance = case["score_provenance"]
    if set(provenance) - {"model_name", "model_version", "evidence_source"}:
        raise ValueError("score_provenance contains unsupported fields")
    if any(
        not isinstance(value, str) or not _PROVENANCE_RE.fullmatch(value)
        for value in provenance.values()
    ):
        raise ValueError("score_provenance values must be bounded strings")

    exact = case.get("amount_paise")
    lower = case.get("amount_lower_bound_paise")
    upper = case.get("amount_upper_bound_paise")
    for name, value in (
        ("amount_paise", exact),
        ("amount_lower_bound_paise", lower),
        ("amount_upper_bound_paise", upper),
    ):
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or value < 0
        ):
            raise ValueError(f"{name} must be a non-negative integer")
    if case["amount_mode"] == "EXACT_SYNTHETIC":
        if exact is None or lower is not None or upper is not None:
            raise ValueError("EXACT_SYNTHETIC requires one exact amount only")
    elif case["amount_mode"] == "BANDED_ESTIMATE":
        if exact is not None or lower is None or upper is None or upper < lower:
            raise ValueError("BANDED_ESTIMATE requires ordered uncertainty bounds")
    elif exact is not None or lower is not None or upper is not None:
        raise ValueError("UNAVAILABLE amount mode cannot include amount values")


def ensure_case_schema(data_dir: str | Path | None = None) -> None:
    """Apply Track C's additive, versioned hub metadata migration."""
    paths = resolve_db_paths(data_dir)
    if not paths.hub_db.exists():
        init_all_databases(data_dir)
    else:
        check = get_hub_connection(data_dir)
        try:
            has_audit = check.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_logs'"
            ).fetchone()
        finally:
            check.close()
        if has_audit is None:
            init_all_databases(data_dir)
    conn = get_hub_connection(data_dir)
    try:
        begin_immediate_with_retry(conn)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS track_c_schema_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trace_cases (
                case_id TEXT PRIMARY KEY,
                account_token TEXT NOT NULL,
                bank_id TEXT NOT NULL CHECK(bank_id IN ('HDFC','ICIC','PYTM','SBIN')),
                seed_txn_id TEXT NOT NULL,
                enforcement_txn_id TEXT,
                recommended_level TEXT NOT NULL,
                enforced_level TEXT NOT NULL,
                workflow_state TEXT NOT NULL,
                reason_codes_json TEXT NOT NULL,
                evidence_refs_json TEXT NOT NULL,
                amount_mode TEXT NOT NULL,
                amount_paise INTEGER,
                amount_lower_bound_paise INTEGER,
                amount_upper_bound_paise INTEGER,
                score_provenance_json TEXT NOT NULL,
                data_context TEXT NOT NULL,
                synthetic_data_mode TEXT NOT NULL,
                version INTEGER NOT NULL CHECK(version >= 1),
                decision_status TEXT NOT NULL,
                decision_identity TEXT,
                last_operation_id TEXT NOT NULL,
                enforcement_reference TEXT,
                idempotency_key TEXT NOT NULL UNIQUE,
                created_ts INTEGER NOT NULL CHECK(created_ts >= 0),
                updated_ts INTEGER NOT NULL CHECK(updated_ts >= created_ts)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trace_cases_token_updated "
            "ON trace_cases(account_token, updated_ts DESC)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trace_case_operations (
                operation_id TEXT PRIMARY KEY,
                case_id TEXT NOT NULL REFERENCES trace_cases(case_id),
                operation_type TEXT NOT NULL,
                request_hash TEXT NOT NULL,
                result_json TEXT NOT NULL,
                created_ts INTEGER NOT NULL CHECK(created_ts >= 0)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trace_case_transactions (
                txn_id TEXT PRIMARY KEY,
                case_id TEXT NOT NULL REFERENCES trace_cases(case_id),
                operation_id TEXT NOT NULL,
                enforcement_state TEXT NOT NULL
                    CHECK(enforcement_state IN ('PENDING','HELD','RELEASED','FAILED')),
                updated_ts INTEGER NOT NULL CHECK(updated_ts >= 0)
            )
            """
        )
        case_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(trace_cases)").fetchall()
        }
        if "enforcement_reference" not in case_columns:
            conn.execute("ALTER TABLE trace_cases ADD COLUMN enforcement_reference TEXT")
        conn.execute(
            "INSERT INTO track_c_schema_meta(key, value) VALUES('version', '2') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _case_from_row(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    for public, stored in _JSON_FIELDS.items():
        result[public] = json.loads(result.pop(stored))
    result.pop("idempotency_key", None)
    return result


def _get_case(conn: sqlite3.Connection, case_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM trace_cases WHERE case_id = ?", (case_id,)).fetchone()
    return _case_from_row(row) if row is not None else None


def get_case(case_id: str, *, data_dir: str | Path | None = None) -> dict[str, Any] | None:
    ensure_case_schema(data_dir)
    conn = get_hub_connection(data_dir)
    try:
        return _get_case(conn, case_id)
    finally:
        conn.close()


def list_cases(
    *,
    data_dir: str | Path | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[int, list[dict[str, Any]]]:
    if isinstance(limit, bool) or not 1 <= limit <= 200:
        raise ValueError("limit must be in [1, 200]")
    if isinstance(offset, bool) or offset < 0:
        raise ValueError("offset must be non-negative")
    ensure_case_schema(data_dir)
    conn = get_hub_connection(data_dir)
    try:
        total = int(conn.execute("SELECT COUNT(*) FROM trace_cases").fetchone()[0])
        rows = conn.execute(
            "SELECT * FROM trace_cases ORDER BY updated_ts DESC, case_id LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        return total, [_case_from_row(row) for row in rows]
    finally:
        conn.close()


def create_case(
    case: dict[str, Any],
    *,
    operation_id: str,
    actor_id: str,
    data_dir: str | Path | None = None,
    now_ts: int | None = None,
) -> tuple[dict[str, Any], bool]:
    _validate_case_input(case)
    if not _IDENTIFIER_RE.fullmatch(operation_id) or not _IDENTIFIER_RE.fullmatch(actor_id):
        raise ValueError("operation_id or actor identity is invalid")
    ensure_case_schema(data_dir)
    timestamp = _now(now_ts)
    payload = dict(case)
    payload.setdefault(
        "case_id",
        f"case_{uuid.uuid5(uuid.NAMESPACE_URL, operation_id).hex}",
    )
    _validate_case_input(payload)
    request_hash = hashlib.sha256(_json(case).encode("utf-8")).hexdigest()
    conn = get_hub_connection(data_dir)
    try:
        begin_immediate_with_retry(conn)
        _require_valid_audit_chain(conn)
        prior = conn.execute(
            "SELECT case_id, request_hash FROM trace_case_operations WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()
        if prior is not None:
            if prior["request_hash"] != request_hash:
                raise CaseStoreError("ERR_IDEMPOTENCY_CONFLICT", "Operation ID was reused.")
            existing = _get_case(conn, str(prior["case_id"]))
            if existing is None:
                raise CaseStoreError("ERR_CASE_NOT_FOUND", "Idempotent case record is missing.", 404)
            conn.execute("COMMIT")
            return existing, True
        conn.execute(
            """
            INSERT INTO trace_cases (
                case_id, account_token, bank_id, seed_txn_id, recommended_level,
                enforced_level, workflow_state, reason_codes_json, evidence_refs_json,
                amount_mode, amount_paise, amount_lower_bound_paise,
                amount_upper_bound_paise, score_provenance_json, data_context,
                synthetic_data_mode, version, decision_status, decision_identity,
                last_operation_id, idempotency_key, created_ts, updated_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1,
                      'RECOMMENDATION', NULL, ?, ?, ?, ?)
            """,
            (
                payload["case_id"],
                payload["account_token"],
                payload["bank_id"],
                payload["seed_txn_id"],
                payload["recommended_level"],
                payload["enforced_level"],
                payload["workflow_state"],
                _json(payload["reason_codes"]),
                _json(payload["evidence_refs"]),
                payload["amount_mode"],
                payload.get("amount_paise"),
                payload.get("amount_lower_bound_paise"),
                payload.get("amount_upper_bound_paise"),
                _json(payload["score_provenance"]),
                payload["data_context"],
                payload["synthetic_data_mode"],
                operation_id,
                operation_id,
                timestamp,
                timestamp,
            ),
        )
        stored = _get_case(conn, payload["case_id"])
        if stored is None:
            raise CaseStoreError("ERR_CASE_WRITE", "Case insert did not persist.", 500)
        conn.execute(
            """
            INSERT INTO trace_case_operations
                (operation_id, case_id, operation_type, request_hash, result_json, created_ts)
            VALUES (?, ?, 'CREATE', ?, ?, ?)
            """,
            (operation_id, payload["case_id"], request_hash, _json(stored), timestamp),
        )
        append_audit_event(
            conn,
            actor_type="ANALYST",
            actor_id=actor_id,
            action="TRACE_CASE_CREATED",
            target_type="TRACE_CASE",
            target_id=payload["case_id"],
            details={
                "account_token": payload["account_token"],
                "bank_id": payload["bank_id"],
                "recommended_level": payload["recommended_level"],
                "workflow_state": payload["workflow_state"],
                "operation_id": operation_id,
            },
            timestamp=timestamp,
        )
        conn.execute("COMMIT")
        return stored, False
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def update_case_decision(
    case_id: str,
    *,
    operation_id: str,
    action: str,
    expected_version: int,
    reason_code: str,
    workflow_state: str,
    enforced_level: str,
    actor_id: str,
    data_dir: str | Path | None = None,
    enforcement_txn_id: str | None = None,
    now_ts: int | None = None,
) -> tuple[dict[str, Any], bool]:
    if action not in ("APPROVE", "RELEASE", "OVERRIDE", "HOLD"):
        raise ValueError("unsupported analyst decision")
    if reason_code not in _REASON_CODES:
        raise ValueError("reason_code is not approved")
    if workflow_state not in CASE_STATES or enforced_level not in _LEVELS:
        raise ValueError("case state or enforcement level is unsupported")
    if isinstance(expected_version, bool) or expected_version < 1:
        raise ValueError("expected_version must be positive")
    if not _IDENTIFIER_RE.fullmatch(operation_id) or not _IDENTIFIER_RE.fullmatch(actor_id):
        raise ValueError("operation_id or actor identity is invalid")
    if enforcement_txn_id is not None and not _IDENTIFIER_RE.fullmatch(enforcement_txn_id):
        raise ValueError("enforcement_txn_id is invalid")
    ensure_case_schema(data_dir)
    timestamp = _now(now_ts)
    request_data = {
        "case_id": case_id,
        "action": action,
        "expected_version": expected_version,
        "reason_code": reason_code,
        "workflow_state": workflow_state,
        "enforced_level": enforced_level,
        "enforcement_txn_id": enforcement_txn_id,
    }
    request_hash = hashlib.sha256(_json(request_data).encode("utf-8")).hexdigest()
    conn = get_hub_connection(data_dir)
    try:
        begin_immediate_with_retry(conn)
        _require_valid_audit_chain(conn)
        prior = conn.execute(
            "SELECT case_id, request_hash FROM trace_case_operations WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()
        if prior is not None:
            if prior["case_id"] != case_id or prior["request_hash"] != request_hash:
                raise CaseStoreError("ERR_IDEMPOTENCY_CONFLICT", "Operation ID was reused.")
            existing = _get_case(conn, case_id)
            if existing is None:
                raise CaseStoreError("ERR_CASE_NOT_FOUND", "Case was not found.", 404)
            conn.execute("COMMIT")
            return existing, True
        current = _get_case(conn, case_id)
        if current is None:
            raise CaseStoreError("ERR_CASE_NOT_FOUND", "Case was not found.", 404)
        if current["version"] != expected_version:
            raise CaseStoreError("ERR_CASE_VERSION_CONFLICT", "Case version is stale.")
        permitted_states = {
            "APPROVE": {"PENDING_ANALYST_AUTH", "ENFORCEMENT_PENDING", "ENFORCEMENT_FAILED"},
            "HOLD": {"PENDING_ANALYST_AUTH", "APPROVED", "ENFORCEMENT_PENDING", "ENFORCEMENT_FAILED"},
            "RELEASE": {
                "OPEN",
                "PENDING_ANALYST_AUTH",
                "APPROVED",
                "ENFORCEMENT_PENDING",
                "ENFORCEMENT_FAILED",
                "ENFORCED",
            },
            "OVERRIDE": {
                "OPEN",
                "PENDING_ANALYST_AUTH",
                "APPROVED",
                "ENFORCEMENT_PENDING",
                "ENFORCEMENT_FAILED",
                "ENFORCED",
            },
        }
        if current["workflow_state"] not in permitted_states[action]:
            raise CaseStoreError(
                "ERR_INVALID_CASE_STATE",
                f"Decision {action} is not valid from {current['workflow_state']}.",
            )
        reason_codes = list(current["reason_codes"])
        if reason_code not in reason_codes:
            reason_codes.append(reason_code)

        if enforcement_txn_id is not None:
            bound = conn.execute(
                "SELECT case_id FROM trace_case_transactions WHERE txn_id = ?",
                (enforcement_txn_id,),
            ).fetchone()
            if bound is not None and bound["case_id"] != case_id:
                raise CaseStoreError(
                    "ERR_TRANSACTION_BOUND_TO_OTHER_CASE",
                    "Transaction enforcement is already bound to another case.",
                )
            conn.execute(
                """
                INSERT INTO trace_case_transactions
                    (txn_id, case_id, operation_id, enforcement_state, updated_ts)
                VALUES (?, ?, ?, 'PENDING', ?)
                ON CONFLICT(txn_id) DO UPDATE SET
                    operation_id = excluded.operation_id,
                    enforcement_state = 'PENDING',
                    updated_ts = excluded.updated_ts
                """,
                (enforcement_txn_id, case_id, operation_id, timestamp),
            )
        conn.execute(
            """
            UPDATE trace_cases
            SET workflow_state = ?, enforced_level = ?, decision_status = ?,
                decision_identity = ?, enforcement_txn_id = COALESCE(?, enforcement_txn_id),
                reason_codes_json = ?, version = version + 1,
                last_operation_id = ?, updated_ts = ?
            WHERE case_id = ? AND version = ?
            """,
            (
                workflow_state,
                enforced_level,
                action,
                actor_id,
                enforcement_txn_id,
                _json(reason_codes),
                operation_id,
                timestamp,
                case_id,
                expected_version,
            ),
        )
        if conn.execute("SELECT changes()").fetchone()[0] != 1:
            raise CaseStoreError("ERR_CASE_VERSION_CONFLICT", "Case version is stale.")
        stored = _get_case(conn, case_id)
        assert stored is not None
        conn.execute(
            """
            INSERT INTO trace_case_operations
                (operation_id, case_id, operation_type, request_hash, result_json, created_ts)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (operation_id, case_id, action, request_hash, _json(stored), timestamp),
        )
        append_audit_event(
            conn,
            actor_type="ANALYST",
            actor_id=actor_id,
            action="TRACE_CASE_DECISION",
            target_type="TRACE_CASE",
            target_id=case_id,
            details={
                "decision": action,
                "reason_code": reason_code,
                "workflow_state": workflow_state,
                "enforced_level": enforced_level,
                "version": stored["version"],
                "operation_id": operation_id,
                "enforcement_txn_id": enforcement_txn_id,
            },
            timestamp=timestamp,
        )
        conn.execute("COMMIT")
        return stored, False
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def finalize_case_enforcement(
    case_id: str,
    *,
    operation_id: str,
    workflow_state: str,
    enforced_level: str,
    enforcement_state: str,
    actor_id: str,
    data_dir: str | Path | None = None,
    enforcement_reference: str | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    if workflow_state not in CASE_STATES or enforced_level not in _LEVELS:
        raise ValueError("case state or enforcement level is unsupported")
    if enforcement_state not in ("PENDING", "HELD", "RELEASED", "FAILED"):
        raise ValueError("enforcement_state is unsupported")
    if enforcement_reference is not None and not _IDENTIFIER_RE.fullmatch(
        enforcement_reference
    ):
        raise ValueError("enforcement_reference is invalid")
    ensure_case_schema(data_dir)
    timestamp = _now(now_ts)
    conn = get_hub_connection(data_dir)
    try:
        begin_immediate_with_retry(conn)
        _require_valid_audit_chain(conn)
        current = _get_case(conn, case_id)
        if current is None:
            raise CaseStoreError("ERR_CASE_NOT_FOUND", "Case was not found.", 404)
        if current["last_operation_id"] != operation_id:
            raise CaseStoreError(
                "ERR_CASE_OPERATION_SUPERSEDED",
                "A newer case operation superseded this enforcement acknowledgement.",
            )
        conn.execute(
            """
            UPDATE trace_cases
            SET workflow_state = ?, enforced_level = ?,
                enforcement_reference = COALESCE(?, enforcement_reference),
                version = version + 1, updated_ts = ?
            WHERE case_id = ? AND last_operation_id = ?
            """,
            (
                workflow_state,
                enforced_level,
                enforcement_reference,
                timestamp,
                case_id,
                operation_id,
            ),
        )
        if current["enforcement_txn_id"] is not None:
            conn.execute(
                """
                UPDATE trace_case_transactions
                SET enforcement_state = ?, updated_ts = ?
                WHERE txn_id = ? AND case_id = ?
                """,
                (
                    enforcement_state,
                    timestamp,
                    current["enforcement_txn_id"],
                    case_id,
                ),
            )
        result = _get_case(conn, case_id)
        assert result is not None
        append_audit_event(
            conn,
            actor_type="ANALYST",
            actor_id=actor_id,
            action="TRACE_CASE_ENFORCEMENT_ACKNOWLEDGED",
            target_type="TRACE_CASE",
            target_id=case_id,
            details={
                "operation_id": operation_id,
                "enforcement_state": enforcement_state,
                "workflow_state": workflow_state,
                "enforced_level": enforced_level,
                "enforcement_reference": enforcement_reference,
                "version": result["version"],
            },
            timestamp=timestamp,
        )
        conn.execute("COMMIT")
        return result
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def case_for_enforcement_transaction(
    txn_id: str,
    *,
    data_dir: str | Path | None = None,
) -> dict[str, Any] | None:
    ensure_case_schema(data_dir)
    conn = get_hub_connection(data_dir)
    try:
        row = conn.execute(
            """
            SELECT c.*
            FROM trace_case_transactions t
            JOIN trace_cases c ON c.case_id = t.case_id
            WHERE t.txn_id = ?
            """,
            (txn_id,),
        ).fetchone()
        return _case_from_row(row) if row is not None else None
    finally:
        conn.close()