"""Recoverable, isolated live-synthetic scenario replay for Track C."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from api.auth import AnalystIdentity, authorize_ledger_action
from api.bank_service import ingest_transaction
from api.db import (
    begin_immediate_with_retry,
    get_hub_connection,
    init_all_databases,
    resolve_db_paths,
)
from api.ledger import DEFAULT_HOLD_TTL_SEC, hold_transaction, settle_transaction
from api.replay import resolve_replay_dir
from mulenet.audit import append_audit_event
from mulenet.privacy import TXN_MSG_TYPE, sign_message
from scripts.init_banks import initialize_banking_databases

SCENARIO_SESSION_PREFIX = "track_c_"
_SCENARIO_LOCKS_GUARD = threading.Lock()
_SCENARIO_LOCKS: dict[str, threading.RLock] = {}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS scenario_replay_operations (
    operation_id TEXT PRIMARY KEY,
    scenario_id TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    start_cursor INTEGER NOT NULL,
    mode TEXT NOT NULL,
    max_events INTEGER NOT NULL,
    status TEXT NOT NULL,
    response_json TEXT,
    created_ts INTEGER NOT NULL,
    updated_ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS scenario_replay_steps (
    scenario_id TEXT NOT NULL,
    step INTEGER NOT NULL,
    txn_id TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT,
    updated_ts INTEGER NOT NULL,
    PRIMARY KEY (scenario_id, step),
    UNIQUE (scenario_id, txn_id)
);
CREATE TABLE IF NOT EXISTS scenario_risk_signals (
    signal_id TEXT PRIMARY KEY,
    scenario_id TEXT NOT NULL,
    account_token TEXT NOT NULL,
    token_version TEXT NOT NULL,
    bank_id TEXT NOT NULL,
    observation_ts INTEGER NOT NULL,
    observation_order INTEGER NOT NULL,
    score REAL NOT NULL,
    approved_reason_codes_json TEXT NOT NULL,
    evidence_completeness TEXT NOT NULL,
    history_completeness TEXT NOT NULL,
    propagation_included INTEGER NOT NULL,
    model_name TEXT NOT NULL,
    model_version TEXT NOT NULL
);
"""

SCENARIO_PLANS: dict[str, dict[str, Any]] = {
    "SCN-04": {
        "seed_txn_id": "SCN04_TXN_001",
        "risk_signal": {
            "signal_id": "SCN04_RISK_001",
            "bank_id": "SBIN",
            "account_id": "SBIN_SCN04_TARGET",
            "score": 0.89,
            "reason_codes": ["HIGH_TRANSACTION_VELOCITY"],
            "evidence_completeness": "PARTIAL",
            "history_completeness": "COMPLETE",
            "propagation_included": True,
            "model_name": "scenario-risk",
            "model_version": "fixture-1",
        },
        "steps": (
            {
                "src_bank": "HDFC",
                "dst_bank": "SBIN",
                "src_account": "HDFC_SCN04_ORIGIN",
                "dst_account": "SBIN_SCN04_TARGET",
                "amount_paise": 2_000_000,
                "channel": "UPI",
                "operation": "SETTLE",
                "relative_offset_sec": 0,
            },
            {
                "src_bank": "SBIN",
                "dst_bank": "SBIN",
                "src_account": "SBIN_SCN04_TARGET",
                "dst_account": "SBIN0000002",
                "amount_paise": 700_000,
                "channel": "IMPS",
                "operation": "SETTLE",
                "relative_offset_sec": 120,
            },
            {
                "src_bank": "SBIN",
                "dst_bank": "SBIN",
                "src_account": "SBIN0000002",
                "dst_account": "SBIN_SCN04_TARGET",
                "amount_paise": 500_000,
                "channel": "UPI",
                "operation": "SETTLE",
                "relative_offset_sec": 240,
            },
            {
                "src_bank": "SBIN",
                "dst_bank": "ICIC",
                "src_account": "SBIN_SCN04_TARGET",
                "dst_account": "ICIC0000002",
                "amount_paise": 300_000,
                "channel": "IMPS",
                "operation": "SETTLE",
                "relative_offset_sec": 360,
            },
        ),
    },
    "SCN-05": {
        "seed_txn_id": "SCN05_TXN_001",
        "risk_signal": {
            "signal_id": "SCN05_RISK_001",
            "bank_id": "PYTM",
            "account_id": "PYTM_SCN05_TARGET",
            "score": 0.974,
            "reason_codes": ["RAPID_FORWARDING"],
            "evidence_completeness": "COMPLETE",
            "history_completeness": "COMPLETE",
            "propagation_included": True,
            "model_name": "scenario-risk",
            "model_version": "fixture-1",
        },
        "steps": (
            {
                "src_bank": "HDFC",
                "dst_bank": "PYTM",
                "src_account": "HDFC_SCN05_ORIGIN",
                "dst_account": "PYTM_SCN05_TARGET",
                "amount_paise": 15_000_000,
                "channel": "IMPS",
                "operation": "SETTLE",
                "relative_offset_sec": 0,
            },
            {
                "src_bank": "PYTM",
                "dst_bank": "ICIC",
                "src_account": "PYTM_SCN05_TARGET",
                "dst_account": "ICIC0000001",
                "amount_paise": 11_500_000,
                "channel": "IMPS",
                "operation": "INGEST",
                "relative_offset_sec": 120,
            },
        ),
    },
    "SCN-06": {
        "seed_txn_id": "SCN06_TXN_001",
        "risk_signal": None,
        "steps": (
            {
                "src_bank": "HDFC",
                "dst_bank": "PYTM",
                "src_account": "HDFC_SCN06_ORIGIN",
                "dst_account": "PYTM0000001",
                "amount_paise": 20_000_000,
                "channel": "IMPS",
                "operation": "SETTLE",
                "relative_offset_sec": 0,
            },
            {
                "src_bank": "PYTM",
                "dst_bank": "ICIC",
                "src_account": "PYTM0000001",
                "dst_account": "ICIC0000001",
                "amount_paise": 11_500_000,
                "channel": "IMPS",
                "operation": "HOLD",
                "hold_ttl_sec": DEFAULT_HOLD_TTL_SEC,
                "relative_offset_sec": 120,
            },
            {
                "src_bank": "PYTM",
                "dst_bank": "SBIN",
                "src_account": "PYTM0000001",
                "dst_account": "SBIN0000001",
                "amount_paise": 7_500_000,
                "channel": "IMPS",
                "operation": "SETTLE",
                "relative_offset_sec": 240,
            },
            {
                "src_bank": "SBIN",
                "dst_bank": "PYTM",
                "src_account": "SBIN0000001",
                "dst_account": "PYTM0000001",
                "amount_paise": 5_000_000,
                "channel": "IMPS",
                "operation": "SETTLE",
                "relative_offset_sec": 360,
            },
            {
                "src_bank": "PYTM",
                "dst_bank": "PYTM",
                "src_account": "PYTM0000001",
                "dst_account": "PYTM_SCN06_EXIT_PROXY",
                "amount_paise": 4_000_000,
                "channel": "UPI",
                "operation": "SETTLE",
                "relative_offset_sec": 540,
                "trace_exit": True,
            },
        ),
    },
}


class ScenarioReplayError(ValueError):
    def __init__(self, code: str, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def validate_scenario_id(scenario_id: str) -> str:
    if scenario_id not in SCENARIO_PLANS:
        raise ScenarioReplayError(
            "ERR_SCENARIO_NOT_FOUND", "Only approved scenarios SCN-04, SCN-05, and SCN-06 are available.", 404
        )
    return scenario_id


def scenario_data_dir(
    scenario_id: str,
    replay_dir: str | Path | None = None,
) -> Path:
    validate_scenario_id(scenario_id)
    root = resolve_replay_dir(replay_dir).resolve()
    generation = _active_generation(root, scenario_id)
    return _scenario_generation_dir(root, scenario_id, generation)


def _scenario_generation_dir(root: Path, scenario_id: str, generation: int) -> Path:
    collection = root / "scenarios"
    scenario_root = collection / scenario_id
    candidate = scenario_root / f"session-{generation:08d}"
    expected_collection = collection.resolve()
    expected_scenario_root = scenario_root.resolve()
    resolved = candidate.resolve()
    if (
        expected_collection.parent != root
        or expected_scenario_root.parent != expected_collection
        or expected_scenario_root.name != scenario_id
        or resolved.parent != expected_scenario_root
        or resolved.name != f"session-{generation:08d}"
    ):
        raise ScenarioReplayError(
            "ERR_SCENARIO_PATH_UNSAFE",
            "Scenario database path is outside its configured isolated session directory.",
            409,
        )
    return resolved


def _manifest_path(root: Path) -> Path:
    return root / ".scenario_sessions.json"


def _load_manifest(root: Path) -> dict[str, Any]:
    path = _manifest_path(root)
    if not path.exists():
        return {"version": 1, "active_generations": {}, "reset_operations": {}}
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ScenarioReplayError(
            "ERR_SCENARIO_STATE_INVALID", "Scenario session registry is unreadable.", 503
        ) from exc
    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        raise ScenarioReplayError(
            "ERR_SCENARIO_STATE_INVALID", "Scenario session registry has an unsupported format.", 503
        )
    active = manifest.get("active_generations")
    resets = manifest.get("reset_operations")
    if not isinstance(active, dict) or not isinstance(resets, dict):
        raise ScenarioReplayError(
            "ERR_SCENARIO_STATE_INVALID", "Scenario session registry is malformed.", 503
        )
    for key, generation in active.items():
        if (
            key not in SCENARIO_PLANS
            or isinstance(generation, bool)
            or not isinstance(generation, int)
            or not 0 <= generation < 1_000_000_000
        ):
            raise ScenarioReplayError(
                "ERR_SCENARIO_STATE_INVALID", "Scenario session registry has an invalid generation.", 503
            )
    for key, operations in resets.items():
        if key not in SCENARIO_PLANS or not isinstance(operations, dict):
            raise ScenarioReplayError(
                "ERR_SCENARIO_STATE_INVALID", "Scenario reset registry is malformed.", 503
            )
    return manifest


def _active_generation(root: Path, scenario_id: str) -> int:
    manifest = _load_manifest(root)
    return int(manifest["active_generations"].get(scenario_id, 0))


def _write_manifest(root: Path, manifest: dict[str, Any]) -> None:
    path = _manifest_path(root)
    temporary = root / f".scenario_sessions_{uuid.uuid4().hex}.tmp"
    temporary.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )
    os.replace(temporary, path)


@contextmanager
def _scenario_lock(replay_dir: str | Path | None, scenario_id: str) -> Iterator[None]:
    root = resolve_replay_dir(replay_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    lock_key = f"{root}:{scenario_id}"
    with _SCENARIO_LOCKS_GUARD:
        thread_lock = _SCENARIO_LOCKS.setdefault(lock_key, threading.RLock())
    with thread_lock:
        with _file_scenario_lock(root, scenario_id):
            yield


@contextmanager
def _file_scenario_lock(root: Path, scenario_id: str) -> Iterator[None]:
    lock_path = root / f".scenario_{scenario_id}.lock"
    with lock_path.open("a+b") as lock_file:
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"\0")
            lock_file.flush()
        lock_file.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            lock_file.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def ensure_scenario_context(data_dir: Path, scenario_id: str) -> None:
    paths = resolve_db_paths(data_dir)
    if not paths.hub_db.exists():
        initialize_banking_databases(
            data_dir=data_dir,
            use_fixture_only=True,
            tx_limit=0,
            scenario_id=scenario_id,
        )
    else:
        init_all_databases(data_dir)
        initialize_banking_databases(
            data_dir=data_dir,
            use_fixture_only=True,
            tx_limit=0,
            scenario_id=scenario_id,
        )
    conn = get_hub_connection(data_dir=data_dir)
    try:
        conn.executescript(_SCHEMA)
        now_ts = int(time.time())
        session_id = f"{SCENARIO_SESSION_PREFIX}{scenario_id.lower().replace('-', '_')}"
        conn.execute(
            """
            INSERT OR IGNORE INTO replay_sessions (session_id, cursor, total_events, updated_ts)
            VALUES (?, 0, ?, ?)
            """,
            (session_id, len(SCENARIO_PLANS[scenario_id]["steps"]), now_ts),
        )
        conn.commit()
    finally:
        conn.close()


def _request_hash(
    *,
    scenario_id: str,
    expected_generation: int,
    expected_step: int,
    mode: str,
    max_events: int,
) -> str:
    payload = json.dumps(
        {
            "scenario_id": scenario_id,
            "expected_generation": expected_generation,
            "expected_step": expected_step,
            "mode": mode,
            "max_events": max_events,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _session_id(scenario_id: str) -> str:
    return f"{SCENARIO_SESSION_PREFIX}{scenario_id.lower().replace('-', '_')}"


def _cursor(conn: sqlite3.Connection, scenario_id: str) -> int:
    row = conn.execute(
        "SELECT cursor FROM replay_sessions WHERE session_id = ?",
        (_session_id(scenario_id),),
    ).fetchone()
    return int(row["cursor"]) if row else 0


def _write_risk_signal(
    *,
    data_dir: Path,
    scenario_id: str,
    plan: dict[str, Any],
    ingestion: dict[str, Any],
) -> None:
    fixture = plan.get("risk_signal")
    if fixture is None:
        return
    account_token = ingestion["dst_account_token"]
    observation_ts = int(time.time())
    conn = get_hub_connection(data_dir=data_dir)
    try:
        begin_immediate_with_retry(conn)
        exists = conn.execute(
            "SELECT 1 FROM scenario_risk_signals WHERE signal_id = ?",
            (fixture["signal_id"],),
        ).fetchone()
        if exists is None:
            audit = append_audit_event(
                conn,
                actor_type="SCENARIO",
                actor_id="scenario_fixture",
                action="SCENARIO_RISK_SIGNAL_OBSERVED",
                target_type="ACCOUNT",
                target_id=account_token,
                details={
                    "scenario_id": scenario_id,
                    "score": fixture["score"],
                    "model_name": fixture["model_name"],
                    "model_version": fixture["model_version"],
                    "approved_reason_codes": fixture["reason_codes"],
                    "synthetic_demo": True,
                },
                timestamp=observation_ts,
            )
            audit_row = conn.execute(
                "SELECT seq FROM audit_logs WHERE event_id = ?",
                (audit["event_id"],),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO scenario_risk_signals (
                    signal_id, scenario_id, account_token, token_version, bank_id,
                    observation_ts, observation_order, score, approved_reason_codes_json,
                    evidence_completeness, history_completeness, propagation_included,
                    model_name, model_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fixture["signal_id"],
                    scenario_id,
                    account_token,
                    "v1",
                    fixture["bank_id"],
                    observation_ts,
                    int(audit_row["seq"]),
                    fixture["score"],
                    json.dumps(fixture["reason_codes"], separators=(",", ":")),
                    fixture["evidence_completeness"],
                    fixture["history_completeness"],
                    int(fixture["propagation_included"]),
                    fixture["model_name"],
                    fixture["model_version"],
                ),
            )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _audit_position(
    *,
    data_dir: Path,
    event_id: str | None,
    txn_id: str,
    action: str,
) -> tuple[int | None, int | None]:
    conn = get_hub_connection(data_dir=data_dir)
    try:
        row = None
        if isinstance(event_id, str):
            row = conn.execute(
                "SELECT seq, timestamp FROM audit_logs WHERE event_id = ?",
                (event_id,),
            ).fetchone()
        if row is None:
            row = conn.execute(
                """
                SELECT seq, timestamp FROM audit_logs
                WHERE target_type = 'TRANSACTION' AND target_id = ? AND action = ?
                ORDER BY seq DESC LIMIT 1
                """,
                (txn_id, action),
            ).fetchone()
        if row is None:
            return None, None
        return int(row["seq"]), int(row["timestamp"])
    finally:
        conn.close()


def _execute_step(
    *,
    identity: AnalystIdentity,
    data_dir: Path,
    scenario_id: str,
    operation_id: str,
    step_index: int,
    template: dict[str, Any],
) -> dict[str, Any]:
    step_num = step_index + 1
    txn_id = f"{scenario_id.replace('-', '')}_TXN_{step_num:03d}"
    now_ts = int(time.time())
    payload: dict[str, Any] = {
        "txn_id": txn_id,
        "src_bank": template["src_bank"],
        "dst_bank": template["dst_bank"],
        "src_account": template["src_account"],
        "dst_account": template["dst_account"],
        "amount_paise": template["amount_paise"],
        "currency": "INR",
        "channel": template["channel"],
        "ts": now_ts,
        "nonce": f"scn_{scenario_id[-2:]}_{step_num}_{uuid.uuid4().hex}",
        "idempotency_key": f"scenario_{scenario_id.replace('-', '').lower()}_{step_num:03d}",
        "auth_key_version": "k1",
    }
    payload["mac"] = sign_message(
        template["src_bank"], TXN_MSG_TYPE, payload, key_version="k1"
    )
    ingestion = ingest_transaction(payload, replay_mode=False, data_dir=data_dir, now_ts=now_ts)
    accepted_order, accepted_ts = _audit_position(
        data_dir=data_dir,
        event_id=ingestion.get("audit_event_id"),
        txn_id=txn_id,
        action="TRANSACTION_ACCEPTED",
    )
    result: dict[str, Any] = {
        "step": step_num,
        "txn_id": txn_id,
        "src_bank": ingestion["src_bank"],
        "dst_bank": ingestion["dst_bank"],
        "src_account_token": ingestion["src_account_token"],
        "dst_account_token": ingestion["dst_account_token"],
        "amount_paise": ingestion["amount_paise"],
        "status": ingestion["status"],
        "operation": template["operation"],
        "effective_ts": accepted_ts or ingestion["ts"],
        "accepted_event_order": accepted_order,
        "scenario_relative_offset_sec": template["relative_offset_sec"],
        "synthetic_demo": True,
    }
    if template["operation"] == "SETTLE":
        authority = authorize_ledger_action(identity, "SETTLE", "track_c_scenario_settlement")
        ledger = settle_transaction(
            txn_id,
            template["src_bank"],
            authority=authority,
            data_dir=data_dir,
        )
        result["status"] = ledger["status"]
        result["effective_ts"] = ledger.get("settled_ts")
        result["ledger_event_order"], _ = _audit_position(
            data_dir=data_dir,
            event_id=ledger.get("audit_event_id"),
            txn_id=txn_id,
            action="TRANSACTION_SETTLED",
        )
        result["destination_credited_paise"] = ledger["amount_paise"]
    elif template["operation"] == "HOLD":
        authority = authorize_ledger_action(identity, "HOLD", "track_c_scenario_hold")
        ledger = hold_transaction(
            txn_id,
            template["src_bank"],
            reason="Approved synthetic scenario transaction-specific review hold",
            ttl_sec=template["hold_ttl_sec"],
            authority=authority,
            data_dir=data_dir,
        )
        result["status"] = ledger["status"]
        result["ledger_event_order"], result["effective_ts"] = _audit_position(
            data_dir=data_dir,
            event_id=ledger.get("audit_event_id"),
            txn_id=txn_id,
            action="TRANSACTION_HELD",
        )
        result["hold_expires_ts"] = ledger.get("hold_expires_ts")
        result["reservation_bank"] = template["src_bank"]
        result["sender_reserved_paise"] = ledger["amount_paise"]
        result["destination_credited_paise"] = 0
    elif template["operation"] == "INGEST":
        result["destination_credited_paise"] = 0
    else:
        raise ScenarioReplayError("ERR_SCENARIO_PLAN_INVALID", "Scenario contains an unsupported operation.", 500)

    if step_index == 0:
        _write_risk_signal(
            data_dir=data_dir,
            scenario_id=scenario_id,
            plan=SCENARIO_PLANS[scenario_id],
            ingestion=ingestion,
        )

    conn = get_hub_connection(data_dir=data_dir)
    try:
        begin_immediate_with_retry(conn)
        append_audit_event(
            conn,
            actor_type=identity.role,
            actor_id=identity.analyst_id,
            action="SCENARIO_REPLAY_STEP_COMPLETED",
            target_type="SCENARIO_STEP",
            target_id=f"{scenario_id}:{step_num}",
            details={
                "scenario_id": scenario_id,
                "step": step_num,
                "txn_id": txn_id,
                "operation": template["operation"],
                "operation_id": operation_id,
                "synthetic_demo": True,
            },
            timestamp=int(time.time()),
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return result


def _complete_step(
    *,
    data_dir: Path,
    scenario_id: str,
    step_num: int,
    txn_id: str,
    result: dict[str, Any],
) -> None:
    conn = get_hub_connection(data_dir=data_dir)
    try:
        begin_immediate_with_retry(conn)
        conn.execute(
            """
            INSERT INTO scenario_replay_steps (
                scenario_id, step, txn_id, status, result_json, updated_ts
            ) VALUES (?, ?, ?, 'COMPLETE', ?, ?)
            ON CONFLICT(scenario_id, step) DO UPDATE SET
                status = 'COMPLETE', result_json = excluded.result_json,
                updated_ts = excluded.updated_ts
            """,
            (
                scenario_id,
                step_num,
                txn_id,
                json.dumps(result, sort_keys=True, separators=(",", ":")),
                int(time.time()),
            ),
        )
        current = _cursor(conn, scenario_id)
        if current == step_num - 1:
            conn.execute(
                "UPDATE replay_sessions SET cursor = ?, updated_ts = ? WHERE session_id = ?",
                (step_num, int(time.time()), _session_id(scenario_id)),
            )
        elif current < step_num:
            raise ScenarioReplayError(
                "ERR_REPLAY_CURSOR_CONFLICT", "Scenario cursor changed during step completion.", 409
            )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _cached_step(data_dir: Path, scenario_id: str, step_num: int) -> dict[str, Any] | None:
    conn = get_hub_connection(data_dir=data_dir)
    try:
        row = conn.execute(
            """
            SELECT result_json FROM scenario_replay_steps
            WHERE scenario_id = ? AND step = ? AND status = 'COMPLETE'
            """,
            (scenario_id, step_num),
        ).fetchone()
        return json.loads(row["result_json"]) if row is not None else None
    finally:
        conn.close()


def run_scenario_replay(
    identity: AnalystIdentity,
    *,
    scenario_id: str,
    operation_id: str,
    expected_generation: int,
    expected_step: int,
    mode: str = "step",
    max_events: int = 1,
    replay_dir: str | Path | None = None,
) -> dict[str, Any]:
    validate_scenario_id(scenario_id)
    if not isinstance(operation_id, str) or not operation_id:
        raise ScenarioReplayError("ERR_INVALID_OPERATION_ID", "operation_id is required.", 422)
    if isinstance(expected_step, bool) or not isinstance(expected_step, int) or expected_step < 0:
        raise ScenarioReplayError("ERR_INVALID_REPLAY_CURSOR", "expected_step must be a non-negative integer.", 422)
    if mode not in ("step", "run") or isinstance(max_events, bool) or not isinstance(max_events, int):
        raise ScenarioReplayError("ERR_INVALID_REPLAY", "Invalid replay mode or event limit.", 422)
    if not 1 <= max_events <= 5:
        raise ScenarioReplayError("ERR_INVALID_REPLAY", "max_events must be between 1 and 5.", 422)

    plan = SCENARIO_PLANS[scenario_id]
    request_hash = _request_hash(
        scenario_id=scenario_id,
        expected_generation=expected_generation,
        expected_step=expected_step,
        mode=mode,
        max_events=max_events,
    )
    with _scenario_lock(replay_dir, scenario_id):
        root = resolve_replay_dir(replay_dir).resolve()
        generation = _active_generation(root, scenario_id)
        if generation != expected_generation:
            raise ScenarioReplayError(
                "ERR_SCENARIO_GENERATION_CONFLICT",
                f"Expected generation {expected_generation}, current generation is {generation}.",
                409,
            )
        data_dir = _scenario_generation_dir(root, scenario_id, generation)
        ensure_scenario_context(data_dir, scenario_id)
        conn = get_hub_connection(data_dir=data_dir)
        try:
            begin_immediate_with_retry(conn)
            operation = conn.execute(
                "SELECT * FROM scenario_replay_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if operation is not None:
                if operation["scenario_id"] != scenario_id or operation["request_hash"] != request_hash:
                    raise ScenarioReplayError(
                        "ERR_IDEMPOTENCY_CONFLICT", "operation_id was reused for a different replay request.", 409
                    )
                if operation["status"] == "COMPLETE":
                    response = json.loads(operation["response_json"])
                    conn.execute("COMMIT")
                    return response
                start_cursor = int(operation["start_cursor"])
            else:
                cursor = _cursor(conn, scenario_id)
                if cursor != expected_step:
                    raise ScenarioReplayError(
                        "ERR_REPLAY_CURSOR_CONFLICT",
                        f"Expected cursor {expected_step}, current cursor is {cursor}.",
                        409,
                    )
                pending = conn.execute(
                    "SELECT operation_id FROM scenario_replay_operations WHERE status = 'PENDING' LIMIT 1"
                ).fetchone()
                if pending is not None:
                    raise ScenarioReplayError(
                        "ERR_REPLAY_RECOVERY_REQUIRED",
                        "A prior replay operation is incomplete; retry it with its original operation_id.",
                        409,
                    )
                start_cursor = cursor
                now_ts = int(time.time())
                conn.execute(
                    """
                    INSERT INTO scenario_replay_operations (
                        operation_id, scenario_id, request_hash, start_cursor,
                        mode, max_events, status, response_json, created_ts, updated_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, 'PENDING', NULL, ?, ?)
                    """,
                    (
                        operation_id,
                        scenario_id,
                        request_hash,
                        start_cursor,
                        mode,
                        max_events,
                        now_ts,
                        now_ts,
                    ),
                )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        target_count = 1 if mode == "step" else max_events
        target_cursor = min(start_cursor + target_count, len(plan["steps"]))
        processed: list[dict[str, Any]] = []
        for step_index in range(start_cursor, target_cursor):
            step_num = step_index + 1
            cached = _cached_step(data_dir, scenario_id, step_num)
            if cached is None:
                template = plan["steps"][step_index]
                txn_id = f"{scenario_id.replace('-', '')}_TXN_{step_num:03d}"
                step_conn = get_hub_connection(data_dir=data_dir)
                try:
                    begin_immediate_with_retry(step_conn)
                    step_conn.execute(
                        """
                        INSERT OR IGNORE INTO scenario_replay_steps (
                            scenario_id, step, txn_id, status, result_json, updated_ts
                        ) VALUES (?, ?, ?, 'PENDING', NULL, ?)
                        """,
                        (scenario_id, step_num, txn_id, int(time.time())),
                    )
                    step_conn.execute("COMMIT")
                except Exception:
                    if step_conn.in_transaction:
                        step_conn.execute("ROLLBACK")
                    raise
                finally:
                    step_conn.close()
                cached = _execute_step(
                    identity=identity,
                    data_dir=data_dir,
                    scenario_id=scenario_id,
                    operation_id=operation_id,
                    step_index=step_index,
                    template=template,
                )
                _complete_step(
                    data_dir=data_dir,
                    scenario_id=scenario_id,
                    step_num=step_num,
                    txn_id=txn_id,
                    result=cached,
                )
            processed.append(cached)

        conn = get_hub_connection(data_dir=data_dir)
        try:
            begin_immediate_with_retry(conn)
            cursor = _cursor(conn, scenario_id)
            response = {
                "scenario_id": scenario_id,
                "generation": generation,
                "session_isolation": "ONE_FIXED_DIRECTORY_PER_SCENARIO_GENERATION",
                "data_context": "SCENARIO_REPLAY",
                "mode": mode,
                "synthetic_demo": True,
                "risk_provenance": (
                    "SCENARIO_FIXTURE"
                    if plan.get("risk_signal") is not None
                    else "NO_RISK_SCORE_AVAILABLE"
                ),
                "scenario_mode": "LIVE_SYNTHETIC_LEDGER",
                "scenario_clock": (
                    "Scenario offsets are display-only; ingestion, ledger, risk-observation, "
                    "and audit timestamps use the server clock."
                ),
                "current_step": cursor,
                "seed_txn_id": plan["seed_txn_id"],
                "total_events": len(plan["steps"]),
                "remaining_events": max(0, len(plan["steps"]) - cursor),
                "operation_id": operation_id,
                "events_processed": processed,
            }
            conn.execute(
                """
                UPDATE scenario_replay_operations
                SET status = 'COMPLETE', response_json = ?, updated_ts = ?
                WHERE operation_id = ? AND request_hash = ?
                """,
                (
                    json.dumps(response, sort_keys=True, separators=(",", ":")),
                    int(time.time()),
                    operation_id,
                    request_hash,
                ),
            )
            conn.execute("COMMIT")
            return response
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def get_scenario_status(
    *,
    scenario_id: str,
    replay_dir: str | Path | None = None,
) -> dict[str, Any]:
    validate_scenario_id(scenario_id)
    with _scenario_lock(replay_dir, scenario_id):
        root = resolve_replay_dir(replay_dir).resolve()
        generation = _active_generation(root, scenario_id)
        data_dir = _scenario_generation_dir(root, scenario_id, generation)
        if not resolve_db_paths(data_dir).hub_db.exists():
            cursor = 0
            processed: list[dict[str, Any]] = []
        else:
            ensure_scenario_context(data_dir, scenario_id)
            conn = get_hub_connection(data_dir=data_dir)
            try:
                cursor = _cursor(conn, scenario_id)
            finally:
                conn.close()
            processed = [
                event
                for step_num in range(1, cursor + 1)
                if (event := _cached_step(data_dir, scenario_id, step_num)) is not None
            ]
    total = len(SCENARIO_PLANS[scenario_id]["steps"])
    return {
        "scenario_id": scenario_id,
        "generation": generation,
        "data_context": "SCENARIO_REPLAY",
        "session_isolation": "ONE_FIXED_DIRECTORY_PER_SCENARIO_GENERATION",
        "synthetic_demo": True,
        "scenario_mode": "LIVE_SYNTHETIC_LEDGER",
        "risk_provenance": (
            "SCENARIO_FIXTURE"
            if SCENARIO_PLANS[scenario_id].get("risk_signal") is not None
            else "NO_RISK_SCORE_AVAILABLE"
        ),
        "current_step": cursor,
        "seed_txn_id": SCENARIO_PLANS[scenario_id]["seed_txn_id"],
        "total_events": total,
        "remaining_events": max(0, total - cursor),
        "events_processed": processed,
    }


def reset_scenario_replay(
    identity: AnalystIdentity,
    *,
    scenario_id: str,
    operation_id: str,
    expected_generation: int,
    replay_dir: str | Path | None = None,
    primary_data_dir: str | Path | None = None,
) -> dict[str, Any]:
    validate_scenario_id(scenario_id)
    with _scenario_lock(replay_dir, scenario_id):
        root = resolve_replay_dir(replay_dir).resolve()
        manifest = _load_manifest(root)
        prior_resets = manifest["reset_operations"].setdefault(scenario_id, {})
        existing_response = prior_resets.get(operation_id)
        if isinstance(existing_response, dict):
            return existing_response
        current_generation = int(manifest["active_generations"].get(scenario_id, 0))
        if current_generation != expected_generation:
            raise ScenarioReplayError(
                "ERR_SCENARIO_GENERATION_CONFLICT",
                f"Expected generation {expected_generation}, current generation is {current_generation}.",
                409,
            )
        generation = current_generation + 1
        data_dir = _scenario_generation_dir(root, scenario_id, generation)
        while data_dir.exists():
            generation += 1
            if generation >= 1_000_000_000:
                raise ScenarioReplayError(
                    "ERR_SCENARIO_GENERATION_EXHAUSTED",
                    "No unused scenario generation is available.",
                    503,
                )
            data_dir = _scenario_generation_dir(root, scenario_id, generation)
        protected = [resolve_db_paths(None).data_dir.resolve()]
        if primary_data_dir is not None:
            protected.append(resolve_db_paths(primary_data_dir).data_dir.resolve())
        if any(data_dir == path or data_dir in path.parents for path in protected):
            raise ScenarioReplayError(
                "ERR_RESET_UNSAFE", "Refusing to create a scenario session over a primary database directory or its parent.", 409
            )
        ensure_scenario_context(data_dir, scenario_id)
        conn = get_hub_connection(data_dir=data_dir)
        try:
            begin_immediate_with_retry(conn)
            append_audit_event(
                conn,
                actor_type=identity.role,
                actor_id=identity.analyst_id,
                action="SCENARIO_REPLAY_RESET",
                target_type="SCENARIO",
                target_id=scenario_id,
                details={"operation_id": operation_id, "synthetic_demo": True},
                timestamp=int(time.time()),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        response = {
            "reset": True,
            "scenario_id": scenario_id,
            "generation": generation,
            "data_context": "SCENARIO_REPLAY",
            "session_isolation": "ONE_FIXED_DIRECTORY_PER_SCENARIO_GENERATION",
            "synthetic_demo": True,
            "scenario_mode": "LIVE_SYNTHETIC_LEDGER",
            "risk_provenance": (
                "SCENARIO_FIXTURE"
                if SCENARIO_PLANS[scenario_id].get("risk_signal") is not None
                else "NO_RISK_SCORE_AVAILABLE"
            ),
            "current_step": 0,
            "seed_txn_id": SCENARIO_PLANS[scenario_id]["seed_txn_id"],
            "total_events": len(SCENARIO_PLANS[scenario_id]["steps"]),
            "remaining_events": len(SCENARIO_PLANS[scenario_id]["steps"]),
        }
        manifest["active_generations"][scenario_id] = generation
        prior_resets[operation_id] = response
        _write_manifest(root, manifest)
    return {
        **response,
    }


def scenario_exit_classifications(scenario_id: str) -> dict[str, dict[str, Any]]:
    validate_scenario_id(scenario_id)
    return {
        f"{scenario_id.replace('-', '')}_TXN_{index:03d}": {
            "classification": "SYNTHETIC_TRACE_BOUNDARY_EXIT_NOT_ACTUAL_LEDGER_EXIT",
            "src_bank": step["src_bank"],
            "dst_bank": step["dst_bank"],
            "amount_paise": step["amount_paise"],
        }
        for index, step in enumerate(SCENARIO_PLANS[scenario_id]["steps"], start=1)
        if step.get("trace_exit") is True
    }


def scenario_risk_signals(
    *,
    data_dir: str | Path | None,
    scenario_id: str,
    account_token: str | None = None,
    as_of_ts: int | None = None,
    as_of_order: int | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[int, list[dict[str, Any]]]:
    validate_scenario_id(scenario_id)
    paths = resolve_db_paths(data_dir)
    if not paths.hub_db.exists():
        return 0, []
    conn = get_hub_connection(data_dir=data_dir)
    try:
        filters = ["scenario_id = ?"]
        params: list[Any] = [scenario_id]
        if account_token is not None:
            filters.append("account_token = ?")
            params.append(account_token)
        if as_of_ts is not None:
            filters.append("observation_ts <= ?")
            params.append(as_of_ts)
        where = " AND ".join(filters)
        rows = conn.execute(
            f"""
            SELECT signal_id, account_token, token_version, bank_id, observation_ts,
                   observation_order, score, approved_reason_codes_json,
                   evidence_completeness, history_completeness, propagation_included,
                   model_name, model_version
            FROM scenario_risk_signals
            WHERE {where}
            ORDER BY observation_ts DESC, observation_order DESC
            """,
            params,
        ).fetchall()
        if as_of_order is not None:
            rows = [
                row
                for row in rows
                if int(row["observation_ts"]) < as_of_ts
                or int(row["observation_order"]) <= as_of_order
            ]
        total = len(rows)
        selected = rows[offset : offset + limit]
        items = [
            {
                "signal_id": row["signal_id"],
                "account_token": row["account_token"],
                "token_version": row["token_version"],
                "bank": row["bank_id"],
                "observation_ts": int(row["observation_ts"]),
                "observation_order": int(row["observation_order"]),
                "score": float(row["score"]),
                "approved_reason_codes": json.loads(row["approved_reason_codes_json"]),
                "evidence_completeness": row["evidence_completeness"],
                "history_completeness": row["history_completeness"],
                "propagation_included": bool(row["propagation_included"]),
                "model_provenance": {
                    "model_name": row["model_name"],
                    "model_version": row["model_version"],
                    "evidence_source": f"scenario_fixture:{scenario_id}",
                },
                "synthetic_data_mode": "LIVE_SYNTHETIC",
            }
            for row in selected
        ]
        return total, items
    finally:
        conn.close()


def scenario_risk_signal(
    *,
    data_dir: str | Path | None,
    scenario_id: str,
    account_token: str,
    bank_id: str,
    as_of_ts: int,
    as_of_order: int | None = None,
) -> dict[str, Any]:
    _, rows = scenario_risk_signals(
        data_dir=data_dir,
        scenario_id=scenario_id,
        account_token=account_token,
        as_of_ts=as_of_ts,
        as_of_order=as_of_order,
        limit=100,
    )
    return next(
        (row for row in rows if row["bank"] == bank_id),
        {},
    )
