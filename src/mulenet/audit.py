"""
Tamper-evident SHA-256 hash-chained audit logging for MuleTrace (Feature A5).

Design notes and limitations:
- Each entry computes ``entry_hash`` over ``prev_hash``, ``seq``, and all
  immutable event fields serialized with canonical JSON.
- Writes inside an active ``BEGIN IMMEDIATE`` / ``ATTACH`` transaction share the
  exact SQLite commit boundary with the financial or operational state change,
  so rolled-back operations leave zero misleading audit records.
- Accurately described as **tamper-evident**, not immutable or non-repudiable:
  because the chain is stored locally without an external signature or anchor,
  it detects in-chain edits, insertions, and intermediate deletions, but cannot
  detect a full-database rewrite or tail truncation performed by someone with
  direct filesystem write access to SQLite.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import time
import uuid
from typing import Any

GENESIS_PREV_HASH = "0" * 64

# Prohibited keys and raw customer-identifier patterns in shared audit records.
_FORBIDDEN_KEYS: frozenset[str] = frozenset(
    {
        "mac",
        "secret",
        "password",
        "credential",
        "token_key",
        "auth_key",
        "authorization",
        "customer_statement",
        "raw_account_id",
        "account_id",
        "src_account",
        "dst_account",
        "kyc_score",
    }
)
_RAW_ACCOUNT_RE = re.compile(r"\b(?:HDFC|ICIC|PYTM|SBIN)\d{6,}\b")
_SECRET_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class AuditSanitizationError(ValueError):
    """Raised if caller attempts to log raw PII, secrets, or credentials."""


def _scan_prohibited(obj: Any, path: str = "details") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in _FORBIDDEN_KEYS:
                raise AuditSanitizationError(
                    f"Prohibited audit field '{k}' at {path}; never log raw IDs or secrets."
                )
            _scan_prohibited(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for i, item in enumerate(obj):
            _scan_prohibited(item, f"{path}[{i}]")
    elif isinstance(obj, str):
        if _RAW_ACCOUNT_RE.search(obj):
            raise AuditSanitizationError(
                f"Prohibited raw account identifier pattern detected at {path}."
            )
        if _SECRET_HEX_RE.match(obj) and path != "details":
            # Allow sha256 hashes only when explicitly keyed as hash/digest fields
            leaf = path.rsplit(".", 1)[-1].lower()
            if "hash" not in leaf and "sha256" not in leaf and "digest" not in leaf:
                raise AuditSanitizationError(
                    f"Potential 32-byte secret hex material detected at {path}."
                )


def _compute_entry_hash(
    seq: int,
    event_id: str,
    timestamp: int,
    actor_type: str,
    actor_id: str,
    action: str,
    target_type: str,
    target_id: str,
    details_json: str,
    prev_hash: str,
) -> str:
    canonical = json.dumps(
        [
            seq,
            event_id,
            timestamp,
            actor_type,
            actor_id,
            action,
            target_type,
            target_id,
            details_json,
            prev_hash,
        ],
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def append_audit_event(
    conn: sqlite3.Connection,
    *,
    actor_type: str,
    actor_id: str,
    action: str,
    target_type: str,
    target_id: str,
    details: dict[str, Any] | None = None,
    timestamp: int | None = None,
    event_id: str | None = None,
    schema: str = "main",
) -> dict[str, Any]:
    """
    Append one tamper-evident hash-chained audit record to ``{schema}.audit_logs``.

    Must run inside an active ``BEGIN IMMEDIATE`` transaction so concurrent
    writers serialize cleanly and financial updates share one atomic commit.
    """
    for label, val in (
        ("actor_type", actor_type),
        ("actor_id", actor_id),
        ("action", action),
        ("target_type", target_type),
        ("target_id", target_id),
    ):
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"Audit field '{label}' must be a non-empty string.")
        if _RAW_ACCOUNT_RE.search(val):
            raise AuditSanitizationError(
                f"Prohibited raw account identifier in audit field '{label}'."
            )

    clean_details = dict(details or {})
    _scan_prohibited(clean_details)

    ts_val = int(time.time()) if timestamp is None else int(timestamp)
    if ts_val < 0:
        raise ValueError("Audit timestamp must be non-negative.")

    evt_id = event_id or f"evt_{uuid.uuid4().hex[:16]}"
    details_json = json.dumps(
        clean_details,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )

    last = conn.execute(
        f"SELECT seq, entry_hash FROM {schema}.audit_logs ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    if last is None:
        next_seq = 1
        prev_hash = GENESIS_PREV_HASH
    else:
        next_seq = int(last["seq"]) + 1
        prev_hash = str(last["entry_hash"])

    entry_hash = _compute_entry_hash(
        next_seq,
        evt_id,
        ts_val,
        actor_type.strip(),
        actor_id.strip(),
        action.strip(),
        target_type.strip(),
        target_id.strip(),
        details_json,
        prev_hash,
    )

    conn.execute(
        f"""
        INSERT INTO {schema}.audit_logs (
            seq, event_id, timestamp, actor_type, actor_id,
            action, target_type, target_id, details_json,
            prev_hash, entry_hash
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            next_seq,
            evt_id,
            ts_val,
            actor_type.strip(),
            actor_id.strip(),
            action.strip(),
            target_type.strip(),
            target_id.strip(),
            details_json,
            prev_hash,
            entry_hash,
        ),
    )

    return {
        "seq": next_seq,
        "event_id": evt_id,
        "timestamp": ts_val,
        "actor_type": actor_type.strip(),
        "actor_id": actor_id.strip(),
        "action": action.strip(),
        "target_type": target_type.strip(),
        "target_id": target_id.strip(),
        "details": clean_details,
        "prev_hash": prev_hash,
        "entry_hash": entry_hash,
    }


def verify_audit_chain(
    conn: sqlite3.Connection,
    *,
    schema: str = "main",
) -> dict[str, Any]:
    """
    Verify contiguity, ``prev_hash`` linkage, and SHA-256 ``entry_hash``
    across all rows in ``{schema}.audit_logs``.
    """
    rows = conn.execute(
        f"""
        SELECT seq, event_id, timestamp, actor_type, actor_id,
               action, target_type, target_id, details_json,
               prev_hash, entry_hash
        FROM {schema}.audit_logs
        ORDER BY seq ASC
        """
    ).fetchall()

    expected_seq = 1
    expected_prev = GENESIS_PREV_HASH
    for row in rows:
        seq = int(row["seq"])
        if seq != expected_seq:
            return {
                "chain_valid": False,
                "checked_count": expected_seq - 1,
                "first_invalid_seq": seq,
                "reason": f"Sequence gap detected: expected {expected_seq}, got {seq}.",
            }
        if not hmac.compare_digest(str(row["prev_hash"]), expected_prev):
            return {
                "chain_valid": False,
                "checked_count": seq - 1,
                "first_invalid_seq": seq,
                "reason": f"prev_hash mismatch at seq {seq}.",
            }
        recomputed = _compute_entry_hash(
            seq,
            str(row["event_id"]),
            int(row["timestamp"]),
            str(row["actor_type"]),
            str(row["actor_id"]),
            str(row["action"]),
            str(row["target_type"]),
            str(row["target_id"]),
            str(row["details_json"]),
            str(row["prev_hash"]),
        )
        if not hmac.compare_digest(str(row["entry_hash"]), recomputed):
            return {
                "chain_valid": False,
                "checked_count": seq - 1,
                "first_invalid_seq": seq,
                "reason": f"entry_hash mismatch at seq {seq}.",
            }
        expected_seq += 1
        expected_prev = str(row["entry_hash"])

    return {
        "chain_valid": True,
        "checked_count": len(rows),
        "first_invalid_seq": None,
        "reason": None,
    }


def query_audit_logs(
    conn: sqlite3.Connection,
    *,
    action: str | None = None,
    limit: int = 100,
    offset: int = 0,
    schema: str = "main",
) -> tuple[int, list[dict[str, Any]]]:
    """Return reverse-chronological paginated audit log entries."""
    where = "WHERE action = ?" if action else ""
    params: tuple[Any, ...] = (action,) if action else ()
    total = int(
        conn.execute(
            f"SELECT COUNT(*) FROM {schema}.audit_logs {where}", params
        ).fetchone()[0]
    )
    rows = conn.execute(
        f"""
        SELECT seq, event_id, timestamp, actor_type, actor_id,
               action, target_type, target_id, details_json,
               prev_hash, entry_hash
        FROM {schema}.audit_logs
        {where}
        ORDER BY seq DESC
        LIMIT ? OFFSET ?
        """,
        (*params, limit, offset),
    ).fetchall()

    items = [
        {
            "seq": int(r["seq"]),
            "event_id": r["event_id"],
            "timestamp": int(r["timestamp"]),
            "actor_type": r["actor_type"],
            "actor_id": r["actor_id"],
            "action": r["action"],
            "target_type": r["target_type"],
            "target_id": r["target_id"],
            "details": json.loads(r["details_json"]),
            "prev_hash": r["prev_hash"],
            "entry_hash": r["entry_hash"],
        }
        for r in rows
    ]
    return total, items
