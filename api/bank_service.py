"""
Authenticated transaction ingestion, replay protection, and idempotency
service for MuleTrace (Feature A3).

Validation sequence:
1. Reject explicit ``replay_mode=True`` (controlled replay is not enabled).
2. Validate request schema, positive integer ``amount_paise``, and INR currency.
3. Verify bank-specific HMAC-SHA256 signature and sender claim via Feature A1.
4. Enforce server-time timestamp freshness within ``±max_skew_sec`` (300s default).
5. Inside an atomic SQLite transaction (``BEGIN IMMEDIATE``):
   a. Enforce unique ``(bank_id, nonce)`` in both bank and hub ``seen_nonces``.
   b. Check ``(bank_id, idempotency_key)`` against canonical business-payload hash.
   c. Enforce unique ``txn_id`` and persist status ``VALIDATED_PENDING_PROCESSING``
      (no debit/credit settlement occurs in Feature A2+A3).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from api.db import get_bank_connection, get_hub_connection

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from mulenet.privacy import (  # noqa: E402
    SUPPORTED_BANKS,
    TXN_MSG_TYPE,
    tokenize_account,
    verify_message,
)

DEFAULT_MAX_SKEW_SEC = 300
PENDING_STATUS = "VALIDATED_PENDING_PROCESSING"


class TransactionRejectedError(ValueError):
    """Structured domain rejection carrying machine-readable error code and HTTP status."""

    def __init__(self, code: str, status_code: int, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.status_code = status_code
        self.detail = detail

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": self.code,
            "status_code": self.status_code,
            "detail": self.detail,
        }


def validate_timestamp(
    event_ts: int,
    now_ts: int | None = None,
    max_skew_sec: int = DEFAULT_MAX_SKEW_SEC,
) -> int:
    """
    Validate that ``event_ts`` lies within ``±max_skew_sec`` of server time.

    Returns the server timestamp used for evaluation.
    """
    if isinstance(event_ts, bool) or not isinstance(event_ts, int) or event_ts < 0:
        raise TransactionRejectedError(
            "ERR_TS_SKEW", 400, "Timestamp 'ts' must be a non-negative integer."
        )
    if isinstance(max_skew_sec, bool) or not isinstance(max_skew_sec, int) or max_skew_sec < 0:
        raise ValueError("max_skew_sec must be a non-negative integer.")

    server_now = int(time.time()) if now_ts is None else int(now_ts)
    if abs(server_now - event_ts) > max_skew_sec:
        raise TransactionRejectedError(
            "ERR_TS_SKEW",
            400,
            f"Timestamp {event_ts} outside ±{max_skew_sec}s window around server time {server_now}.",
        )
    return server_now


def compute_business_payload_hash(event: dict[str, Any]) -> str:
    """
    Hash business-relevant transaction fields using canonical JSON.

    Includes: ``txn_id``, ``src_bank``, ``dst_bank``, account/token references,
    ``amount_paise``, ``currency``, and ``channel``.
    Excludes transport fields: ``nonce``, ``ts``, ``mac``, ``auth_key_version``,
    and ``idempotency_key``.
    """
    src_ref = event.get("src_account") if event.get("src_account") else event.get("src_token")
    dst_ref = event.get("dst_account") if event.get("dst_account") else event.get("dst_token")
    business_payload = {
        "amount_paise": event["amount_paise"],
        "channel": event["channel"],
        "currency": event["currency"],
        "dst_bank": event["dst_bank"],
        "dst_ref": dst_ref,
        "src_bank": event["src_bank"],
        "src_ref": src_ref,
        "txn_id": event["txn_id"],
    }
    canonical = json.dumps(
        business_payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def consume_nonce(
    conn: sqlite3.Connection,
    bank_id: str,
    nonce: str,
    received_ts: int,
    expires_ts: int,
) -> None:
    """Persist ``(bank_id, nonce)`` or raise ``ERR_REPLAY_NONCE`` if already seen."""
    try:
        conn.execute(
            """
            INSERT INTO seen_nonces (bank_id, nonce, received_ts, expires_ts)
            VALUES (?, ?, ?, ?)
            """,
            (bank_id, nonce, received_ts, expires_ts),
        )
    except sqlite3.IntegrityError as exc:
        raise TransactionRejectedError(
            "ERR_REPLAY_NONCE",
            409,
            f"Nonce '{nonce}' has already been consumed for bank '{bank_id}'.",
        ) from exc


def lookup_idempotency(
    conn: sqlite3.Connection,
    bank_id: str,
    idempotency_key: str,
    payload_sha256: str,
) -> dict[str, Any] | None:
    """
    Check whether ``(bank_id, idempotency_key)`` already exists.

    Returns cached response (with ``idempotent_replay: True``) if payload hash
    matches, raises ``ERR_IDEMPOTENCY_MISMATCH`` if payload hash differs, or
    returns ``None`` for a fresh idempotency key.
    """
    row = conn.execute(
        """
        SELECT payload_sha256, response_json
        FROM idempotency_records
        WHERE bank_id = ? AND idempotency_key = ?
        """,
        (bank_id, idempotency_key),
    ).fetchone()
    if row is None:
        return None
    if row["payload_sha256"] != payload_sha256:
        raise TransactionRejectedError(
            "ERR_IDEMPOTENCY_MISMATCH",
            409,
            f"Idempotency key '{idempotency_key}' was reused with modified business payload.",
        )
    cached = json.loads(row["response_json"])
    cached["idempotent_replay"] = True
    return cached


def _begin_immediate(conn: sqlite3.Connection, retries: int = 5) -> None:
    for attempt in range(retries):
        try:
            conn.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() and attempt < retries - 1:
                time.sleep(0.01 * (attempt + 1))
                continue
            raise


def _validate_request_schema(event: dict[str, Any]) -> None:
    if not isinstance(event, dict):
        raise TransactionRejectedError(
            "ERR_INVALID_REQUEST", 400, "Transaction payload must be a JSON object."
        )

    amount_paise = event.get("amount_paise")
    if isinstance(amount_paise, bool) or not isinstance(amount_paise, int) or amount_paise <= 0:
        raise TransactionRejectedError(
            "ERR_INVALID_AMOUNT", 400, "'amount_paise' must be a positive integer."
        )

    currency = event.get("currency")
    if not isinstance(currency, str) or currency != "INR":
        raise TransactionRejectedError(
            "ERR_INVALID_CURRENCY", 400, "Live prototype accepts 'INR' currency only."
        )

    ts = event.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, int) or ts < 0:
        raise TransactionRejectedError(
            "ERR_TS_SKEW", 400, "Timestamp 'ts' must be a non-negative integer."
        )

    required_strs = (
        "txn_id",
        "src_bank",
        "dst_bank",
        "channel",
        "nonce",
        "idempotency_key",
        "auth_key_version",
        "mac",
    )
    for field in required_strs:
        val = event.get(field)
        if not isinstance(val, str) or not val.strip():
            code = "ERR_INVALID_MAC" if field in ("mac", "auth_key_version") else "ERR_INVALID_REQUEST"
            status = 401 if code == "ERR_INVALID_MAC" else 400
            raise TransactionRejectedError(code, status, f"Missing or invalid field '{field}'.")

    has_src = any(
        isinstance(event.get(k), str) and bool(event.get(k, "").strip())
        for k in ("src_account", "src_token")
    )
    has_dst = any(
        isinstance(event.get(k), str) and bool(event.get(k, "").strip())
        for k in ("dst_account", "dst_token")
    )
    if not has_src or not has_dst:
        raise TransactionRejectedError(
            "ERR_INVALID_REQUEST",
            400,
            "Transaction must include source and destination account or token.",
        )


def _resolve_tokens(event: dict[str, Any], token_version: str) -> tuple[str, str]:
    src_bank = event["src_bank"]
    dst_bank = event["dst_bank"]
    src_token = (
        event["src_token"]
        if isinstance(event.get("src_token"), str) and event["src_token"].startswith("tok_")
        else tokenize_account(src_bank, event["src_account"], version=token_version)
    )
    dst_token = (
        event["dst_token"]
        if isinstance(event.get("dst_token"), str) and event["dst_token"].startswith("tok_")
        else tokenize_account(dst_bank, event["dst_account"], version=token_version)
    )
    return src_token, dst_token


def ingest_transaction(
    event: dict[str, Any],
    replay_mode: bool = False,
    *,
    data_dir: str | Path | None = None,
    now_ts: int | None = None,
    max_skew_sec: int = DEFAULT_MAX_SKEW_SEC,
    token_version: str = "v1",
) -> dict[str, Any]:
    """
    Validate, authenticate, replay-check, and idempotently persist a live
    transaction without performing balance settlement.

    Balances are never modified in Feature A2+A3; accepted transactions receive
    status ``VALIDATED_PENDING_PROCESSING``.
    """
    if replay_mode:
        raise TransactionRejectedError(
            "ERR_REPLAY_MODE_UNSUPPORTED",
            400,
            "Controlled replay simulation is not enabled; replay_mode cannot bypass security.",
        )

    _validate_request_schema(event)

    src_bank = event["src_bank"]
    if not verify_message(
        src_bank,
        TXN_MSG_TYPE,
        event,
        event["mac"],
        event["auth_key_version"],
    ):
        raise TransactionRejectedError(
            "ERR_INVALID_MAC", 401, "Bank HMAC message authentication failed."
        )

    server_now = validate_timestamp(event["ts"], now_ts=now_ts, max_skew_sec=max_skew_sec)
    expires_ts = max(server_now, event["ts"]) + max_skew_sec + 60
    payload_sha256 = compute_business_payload_hash(event)
    src_token, dst_token = _resolve_tokens(event, token_version)

    bank_conn = get_bank_connection(src_bank, data_dir=data_dir)
    hub_conn = get_hub_connection(data_dir=data_dir)

    try:
        _begin_immediate(bank_conn)
        _begin_immediate(hub_conn)

        consume_nonce(bank_conn, src_bank, event["nonce"], server_now, expires_ts)
        consume_nonce(hub_conn, src_bank, event["nonce"], server_now, expires_ts)

        cached = lookup_idempotency(
            bank_conn, src_bank, event["idempotency_key"], payload_sha256
        )
        if cached is not None:
            bank_conn.execute("COMMIT")
            hub_conn.execute("COMMIT")
            return cached

        dst_bank = event["dst_bank"]
        local_src_ref = event.get("src_account") or src_token
        local_dst_ref = (
            event["dst_account"]
            if dst_bank == src_bank and event.get("dst_account")
            else dst_token
        )

        try:
            bank_conn.execute(
                """
                INSERT INTO transactions (
                    txn_id, src_bank, dst_bank, src_account, dst_account,
                    amount_paise, currency, channel, timestamp, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event["txn_id"],
                    src_bank,
                    dst_bank,
                    local_src_ref,
                    local_dst_ref,
                    event["amount_paise"],
                    "INR",
                    event["channel"],
                    event["ts"],
                    PENDING_STATUS,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise TransactionRejectedError(
                "ERR_DUPLICATE_TXN_ID",
                409,
                f"Transaction ID '{event['txn_id']}' already exists.",
            ) from exc

        response: dict[str, Any] = {
            "txn_id": event["txn_id"],
            "status": PENDING_STATUS,
            "idempotent_replay": False,
            "amount_paise": event["amount_paise"],
            "currency": "INR",
            "src_bank": src_bank,
            "dst_bank": dst_bank,
            "src_account_token": src_token,
            "dst_account_token": dst_token,
            "token_version": token_version,
            "idempotency_key": event["idempotency_key"],
            "ts": event["ts"],
        }

        bank_conn.execute(
            """
            INSERT INTO idempotency_records (
                bank_id, idempotency_key, payload_sha256,
                response_json, status_code, created_ts
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                src_bank,
                event["idempotency_key"],
                payload_sha256,
                json.dumps(response, sort_keys=True, separators=(",", ":")),
                200,
                server_now,
            ),
        )

        hub_conn.execute(
            """
            INSERT INTO tokenized_edges (
                edge_id, txn_id, src_token, dst_token, src_bank, dst_bank,
                amount_paise, currency, channel, timestamp, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"edge_{event['txn_id']}",
                event["txn_id"],
                src_token,
                dst_token,
                src_bank,
                dst_bank,
                event["amount_paise"],
                "INR",
                event["channel"],
                event["ts"],
                PENDING_STATUS,
            ),
        )

        bank_conn.execute("COMMIT")
        hub_conn.execute("COMMIT")
        return response
    except Exception:
        if bank_conn.in_transaction:
            bank_conn.execute("ROLLBACK")
        if hub_conn.in_transaction:
            hub_conn.execute("ROLLBACK")
        raise
    finally:
        bank_conn.close()
        hub_conn.close()
