"""
Controlled synthetic transaction replay for MuleTrace (Feature A5).

Replays a deterministic synthetic cross-bank mule-chain scenario through the
full production security pipeline (HMAC-SHA256 signing, server timestamp check,
fresh nonce generation, idempotency, and audit logging) without bypassing
authentication or exposing secret keys.

Important constraints:
- Operates strictly on an isolated synthetic replay directory (default
  ``data/replay_demo`` or ``MULETRACE_REPLAY_DIR``) so resets never touch
  unrelated banking databases.
- Replayed events are explicitly tagged ``synthetic_demo: True`` and never
  represented as real live bank payments.
- The read-only ML assessment uses that same isolated directory; unavailable
  models or insufficient history remain explicit and never auto-settle.
"""

from __future__ import annotations

import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any

from api.auth import AnalystIdentity
from api.bank_service import ingest_transaction
from api.db import (
    begin_immediate_with_retry,
    get_hub_connection,
    init_all_databases,
    resolve_db_paths,
)
from api.ml_service import assess_account
from mulenet.audit import append_audit_event
from mulenet.privacy import TXN_MSG_TYPE, sign_message
from scripts.init_banks import initialize_banking_databases

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

REPLAY_DIR_ENV = "MULETRACE_REPLAY_DIR"
DEFAULT_REPLAY_DIR = ROOT / "data" / "replay_demo"
DEFAULT_SESSION_ID = "default_demo"

# Deterministic 5-hop synthetic cross-bank mule-chain scenario using fixture accounts
SYNTHETIC_REPLAY_SCENARIO: tuple[dict[str, Any], ...] = (
    {
        "step": 1,
        "src_bank": "HDFC",
        "dst_bank": "PYTM",
        "src_account": "HDFC0000001",
        "dst_account": "PYTM0000001",
        "amount_paise": 1_500_000,   # ₹15,000.00
        "channel": "UPI",
        "synthetic_note": "Hop 1: synthetic origin inflow HDFC -> PYTM",
    },
    {
        "step": 2,
        "src_bank": "PYTM",
        "dst_bank": "ICIC",
        "src_account": "PYTM0000001",
        "dst_account": "ICIC0000001",
        "amount_paise": 1_420_000,   # ₹14,200.00
        "channel": "IMPS",
        "synthetic_note": "Hop 2: rapid cross-bank forward PYTM -> ICIC",
    },
    {
        "step": 3,
        "src_bank": "ICIC",
        "dst_bank": "SBIN",
        "src_account": "ICIC0000001",
        "dst_account": "SBIN0000001",
        "amount_paise": 1_350_000,   # ₹13,500.00
        "channel": "IMPS",
        "synthetic_note": "Hop 3: layering transfer ICIC -> SBIN",
    },
    {
        "step": 4,
        "src_bank": "SBIN",
        "dst_bank": "HDFC",
        "src_account": "SBIN0000001",
        "dst_account": "HDFC0000003",
        "amount_paise": 1_280_000,   # ₹12,800.00
        "channel": "UPI",
        "synthetic_note": "Hop 4: cross-bank return leg SBIN -> HDFC",
    },
    {
        "step": 5,
        "src_bank": "HDFC",
        "dst_bank": "HDFC",
        "src_account": "HDFC0000003",
        "dst_account": "HDFC0000002",
        "amount_paise": 1_200_000,   # ₹12,000.00
        "channel": "UPI",
        "synthetic_note": "Hop 5: synthetic merchant cash-out leg",
    },
)


def resolve_replay_dir(replay_dir: str | Path | None = None) -> Path:
    """Resolve isolated directory dedicated strictly to synthetic replay."""
    if replay_dir is not None:
        return Path(replay_dir)
    env_dir = os.environ.get(REPLAY_DIR_ENV)
    return Path(env_dir) if env_dir else DEFAULT_REPLAY_DIR


def _ensure_replay_ready(rdir: Path, session_id: str) -> int:
    paths = resolve_db_paths(rdir)
    if not paths.hub_db.exists():
        initialize_banking_databases(data_dir=rdir, use_fixture_only=True)
    else:
        init_all_databases(data_dir=rdir)

    conn = get_hub_connection(data_dir=rdir)
    try:
        begin_immediate_with_retry(conn)
        row = conn.execute(
            "SELECT cursor FROM replay_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        other_sessions = conn.execute(
            "SELECT session_id FROM replay_sessions WHERE session_id != ? LIMIT 1",
            (session_id,),
        ).fetchone()
        if other_sessions is not None:
            raise ValueError(
                "The legacy replay directory supports one session only; use the isolated scenario replay API."
            )
        if row is None:
            now_ts = int(time.time())
            conn.execute(
                """
                INSERT INTO replay_sessions (session_id, cursor, total_events, updated_ts)
                VALUES (?, 0, ?, ?)
                """,
                (session_id, len(SYNTHETIC_REPLAY_SCENARIO), now_ts),
            )
            cursor = 0
        else:
            cursor = int(row["cursor"])
        conn.execute("COMMIT")
        return cursor
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def run_replay(
    identity: AnalystIdentity,
    *,
    mode: str = "step",
    max_events: int = 5,
    session_id: str = DEFAULT_SESSION_ID,
    replay_dir: str | Path | None = None,
) -> dict[str, Any]:
    """
    Execute controlled synthetic replay in ``step`` (1 event) or ``run`` mode.

    Fresh timestamps, nonces, transaction IDs, and HMAC signatures are generated
    server-side and never returned in responses.
    """
    if mode not in ("step", "run"):
        raise ValueError("Replay mode must be 'step' or 'run'.")
    if not isinstance(max_events, int) or isinstance(max_events, bool) or not (1 <= max_events <= 50):
        raise ValueError("max_events must be an integer between 1 and 50.")

    rdir = resolve_replay_dir(replay_dir)
    cursor = _ensure_replay_ready(rdir, session_id)
    total = len(SYNTHETIC_REPLAY_SCENARIO)
    count = 1 if mode == "step" else min(max_events, max(0, total - cursor))

    processed: list[dict[str, Any]] = []
    run_tag = secrets.token_hex(3)

    for offset in range(count):
        idx = cursor + offset
        if idx >= total:
            break
        tpl = SYNTHETIC_REPLAY_SCENARIO[idx]
        now_ts = int(time.time())
        step_num = idx + 1
        txn_id = f"REP_{session_id}_{step_num:03d}_{run_tag}"
        payload = {
            "txn_id": txn_id,
            "src_bank": tpl["src_bank"],
            "dst_bank": tpl["dst_bank"],
            "src_account": tpl["src_account"],
            "dst_account": tpl["dst_account"],
            "amount_paise": tpl["amount_paise"],
            "currency": "INR",
            "channel": tpl["channel"],
            "ts": now_ts,
            "nonce": f"rep_n_{step_num:03d}_{secrets.token_hex(6)}",
            "idempotency_key": f"rep_idem_{txn_id}",
            "auth_key_version": "k1",
        }
        payload["mac"] = sign_message(tpl["src_bank"], TXN_MSG_TYPE, payload, key_version="k1")

        # Runs through the real ingestion + HMAC + nonce + idempotency pipeline
        result = ingest_transaction(payload, replay_mode=False, data_dir=rdir, now_ts=now_ts)
        assessment = assess_account(
            result["src_bank"],
            result["src_account_token"],
            result["ts"],
            data_dir=rdir,
        )
        processed.append(
            {
                "step": step_num,
                "txn_id": result["txn_id"],
                "src_bank": result["src_bank"],
                "dst_bank": result["dst_bank"],
                "src_account_token": result["src_account_token"],
                "dst_account_token": result["dst_account_token"],
                "amount_paise": result["amount_paise"],
                "status": result["status"],
                "assessment": assessment,
                "synthetic_note": tpl["synthetic_note"],
            }
        )

    new_cursor = cursor + len(processed)
    now_ts = int(time.time())
    conn = get_hub_connection(data_dir=rdir)
    try:
        begin_immediate_with_retry(conn)
        conn.execute(
            "UPDATE replay_sessions SET cursor = ?, updated_ts = ? WHERE session_id = ?",
            (new_cursor, now_ts, session_id),
        )
        append_audit_event(
            conn,
            actor_type=identity.role,
            actor_id=identity.analyst_id,
            action="REPLAY_EXECUTED",
            target_type="REPLAY_SESSION",
            target_id=session_id,
            details={
                "mode": mode,
                "steps_executed": len(processed),
                "cursor": new_cursor,
                "total_events": total,
                "synthetic_demo": True,
            },
            timestamp=now_ts,
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    return {
        "session_id": session_id,
        "mode": mode,
        "synthetic_demo": True,
        "current_step": new_cursor,
        "total_events": total,
        "remaining_events": max(0, total - new_cursor),
        "events_processed": processed,
    }


def reset_replay(
    identity: AnalystIdentity,
    *,
    session_id: str = DEFAULT_SESSION_ID,
    replay_dir: str | Path | None = None,
    primary_data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """
    Reset ONLY the isolated synthetic replay session directory and state.

    Refuses to delete the primary banking data directory if misconfigured to
    the same path.
    """
    rdir = resolve_replay_dir(replay_dir)
    if rdir.is_symlink():
        raise ValueError("Refusing to reset a replay directory symlink.")
    resolved_replay = rdir.resolve()
    protected_dirs = [resolve_db_paths(None).data_dir.resolve()]
    if primary_data_dir is not None:
        protected_dirs.append(resolve_db_paths(primary_data_dir).data_dir.resolve())
    if (
        resolved_replay == Path(resolved_replay.anchor)
        or any(
            resolved_replay == primary_dir or resolved_replay in primary_dir.parents
            for primary_dir in protected_dirs
        )
    ):
        raise ValueError(
            "Refusing to reset a filesystem root, primary banking directory, or its parent."
        )

    paths = resolve_db_paths(rdir)
    if paths.banks_dir.is_symlink() or paths.banks_dir.resolve().parent != resolved_replay:
        raise ValueError("Refusing to reset a replay bank directory symlink.")
    if paths.hub_db.is_symlink():
        raise ValueError("Refusing to reset a replay hub database symlink.")
    if paths.hub_db.exists():
        conn = get_hub_connection(data_dir=rdir)
        try:
            has_sessions = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'replay_sessions'"
            ).fetchone()
            if has_sessions is not None:
                other_session = conn.execute(
                    "SELECT session_id FROM replay_sessions WHERE session_id != ? LIMIT 1",
                    (session_id,),
                ).fetchone()
                if other_session is not None:
                    raise ValueError(
                        "Refusing to reset a replay directory containing another session."
                    )
        finally:
            conn.close()
    for db_path in [paths.hub_db, *paths.bank_dbs.values()]:
        for file_path in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
            if file_path.is_symlink():
                raise ValueError("Refusing to reset replay database symlinks.")
            if file_path.is_file():
                file_path.unlink()

    initialize_banking_databases(data_dir=rdir, use_fixture_only=True)
    now_ts = int(time.time())
    conn = get_hub_connection(data_dir=rdir)
    try:
        begin_immediate_with_retry(conn)
        conn.execute(
            """
            INSERT INTO replay_sessions (session_id, cursor, total_events, updated_ts)
            VALUES (?, 0, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET cursor = 0, updated_ts = excluded.updated_ts
            """,
            (session_id, len(SYNTHETIC_REPLAY_SCENARIO), now_ts),
        )
        append_audit_event(
            conn,
            actor_type=identity.role,
            actor_id=identity.analyst_id,
            action="REPLAY_RESET",
            target_type="REPLAY_SESSION",
            target_id=session_id,
            details={"synthetic_demo": True},
            timestamp=now_ts,
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    return {
        "reset": True,
        "session_id": session_id,
        "synthetic_demo": True,
        "current_step": 0,
        "total_events": len(SYNTHETIC_REPLAY_SCENARIO),
        "remaining_events": len(SYNTHETIC_REPLAY_SCENARIO),
    }
