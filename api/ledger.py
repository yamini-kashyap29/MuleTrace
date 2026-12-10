"""
Financial ledger, settlement, and transaction hold operations for MuleTrace (Feature A4).

All operations:
- Operate strictly in integer paise (``1 INR = 100 paise``).
- Enforce ``balance_paise >= 0``, ``reserved_paise >= 0``, and
  ``reserved_paise <= balance_paise`` (available = ``balance_paise - reserved_paise``).
- Execute across source bank, destination bank, and hub databases inside ONE
  SQLite ``BEGIN IMMEDIATE`` transaction and ONE ``COMMIT`` using
  ``ATTACH DATABASE`` in ``DELETE`` rollback-journal mode.
- Read authenticated payment details (amount, sender, receiver, destination
  bank) exclusively from persisted database records, ignoring caller overrides.
- Fail closed unless presented with a valid server-issued
  ``InternalLedgerAuthority`` capability.
"""

from __future__ import annotations

import hmac
import secrets
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from api.db import (
    attached_transaction,
    get_bank_connection,
    get_hub_connection,
    resolve_db_paths,
)

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from mulenet.audit import append_audit_event  # noqa: E402
from mulenet.privacy import SUPPORTED_BANKS  # noqa: E402

DEFAULT_HOLD_TTL_SEC = 86_400       # 24 hours
MAX_HOLD_TTL_SEC = 7 * 86_400       # 7 days upper bound
VALID_AUTH_SCOPES: frozenset[str] = frozenset(
    {"SETTLE", "HOLD", "RELEASE_HOLD", "SETTLE_HELD", "ALL"}
)
BLOCKED_RESTRICTION_STATUSES: frozenset[str] = frozenset({"RESTRICTED", "LIEN_ACTIVE"})

# Per-process server seal; never serialized or accepted from untrusted client strings.
_INTERNAL_PROCESS_SEAL: bytes = secrets.token_bytes(32)


class LedgerError(ValueError):
    """Structured error raised by ledger operations."""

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


@dataclass(frozen=True)
class InternalLedgerAuthority:
    """
    Server-issued authorization capability for internal ledger mutations.

    Client-supplied strings (such as raw ``analyst_id`` or ``actor_id``) and
    high-risk ML recommendations cannot construct a valid authority.
    """

    scope: str
    issued_by: str
    reason: str
    _seal: bytes = field(repr=False)


def issue_internal_authority(
    scope: str,
    reason: str,
    *,
    issued_by: str = "INTERNAL_SYNTHETIC_TEST",
) -> InternalLedgerAuthority:
    """Issue a process-sealed internal capability for synthetic/test ledger calls."""
    if not isinstance(scope, str) or scope not in VALID_AUTH_SCOPES:
        raise LedgerError("ERR_UNAUTHORIZED", 403, f"Invalid authorization scope '{scope}'.")
    if not isinstance(reason, str) or not reason.strip():
        raise LedgerError("ERR_UNAUTHORIZED", 403, "Authorization reason must be non-empty.")
    if not isinstance(issued_by, str) or not issued_by.strip():
        raise LedgerError("ERR_UNAUTHORIZED", 403, "Issuer identifier must be non-empty.")
    return InternalLedgerAuthority(
        scope=scope,
        issued_by=issued_by.strip(),
        reason=reason.strip(),
        _seal=_INTERNAL_PROCESS_SEAL,
    )


def _require_authority(authority: Any, required_scope: str) -> InternalLedgerAuthority:
    if not isinstance(authority, InternalLedgerAuthority):
        raise LedgerError(
            "ERR_UNAUTHORIZED",
            403,
            "Valid server-issued InternalLedgerAuthority is required.",
        )
    if not isinstance(authority._seal, bytes) or not hmac.compare_digest(
        authority._seal, _INTERNAL_PROCESS_SEAL
    ):
        raise LedgerError("ERR_UNAUTHORIZED", 403, "Invalid or forged ledger authority.")
    if authority.scope not in (required_scope, "ALL"):
        raise LedgerError(
            "ERR_UNAUTHORIZED",
            403,
            f"Authority scope '{authority.scope}' does not permit '{required_scope}'.",
        )
    return authority


def _validate_bank(bank_id: str) -> None:
    if not isinstance(bank_id, str) or bank_id not in SUPPORTED_BANKS:
        raise LedgerError("ERR_INVALID_BANK", 400, f"Unsupported bank_id '{bank_id}'.")


def _server_time(now_ts: int | None) -> int:
    if now_ts is None:
        return int(time.time())
    if isinstance(now_ts, bool) or not isinstance(now_ts, int) or now_ts < 0:
        raise LedgerError("ERR_INVALID_REQUEST", 400, "now_ts must be a non-negative integer.")
    return now_ts


def get_account_balance(
    bank_id: str,
    account_id: str,
    *,
    data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Return total, reserved, and available balance (in paise) for one bank account."""
    _validate_bank(bank_id)
    if not isinstance(account_id, str) or not account_id.strip():
        raise LedgerError("ERR_ACCOUNT_NOT_FOUND", 404, "Invalid account_id.")

    conn = get_bank_connection(bank_id, data_dir=data_dir)
    try:
        row = conn.execute(
            """
            SELECT account_id, bank_id, balance_paise, reserved_paise,
                   restriction_status, account_token, token_version
            FROM accounts
            WHERE account_id = ? AND bank_id = ?
            """,
            (account_id, bank_id),
        ).fetchone()
    finally:
        conn.close()

    if row is None:
        raise LedgerError(
            "ERR_ACCOUNT_NOT_FOUND",
            404,
            f"Account '{account_id}' not found in bank '{bank_id}'.",
        )

    bal = int(row["balance_paise"])
    res = int(row["reserved_paise"])
    return {
        "bank_id": row["bank_id"],
        "account_id": row["account_id"],
        "account_token": row["account_token"],
        "token_version": row["token_version"],
        "balance_paise": bal,
        "reserved_paise": res,
        "available_paise": bal - res,
        "restriction_status": row["restriction_status"],
    }


def get_tokenized_edges(
    bank_id: str | None = None,
    *,
    status: str | None = None,
    data_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """
    Query pseudonymous transaction edges and reservation status from hub.db.

    Intended for Member C (tracing and intervention policy) without exposing
    raw customer account identifiers or balances.
    """
    if bank_id is not None:
        _validate_bank(bank_id)
    conn = get_hub_connection(data_dir=data_dir)
    try:
        clauses: list[str] = []
        params: list[Any] = []
        if bank_id is not None:
            clauses.append("(src_bank = ? OR dst_bank = ?)")
            params.extend([bank_id, bank_id])
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"""
            SELECT edge_id, txn_id, src_token, dst_token, src_bank, dst_bank,
                   amount_paise, currency, channel, timestamp, status,
                   reservation_bank, hold_expires_ts, settled_ts
            FROM tokenized_edges
            {where}
            ORDER BY timestamp ASC, txn_id ASC
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _peek_transaction_dst_bank(
    txn_id: str,
    src_bank: str,
    data_dir: str | Path | None,
) -> str:
    if not isinstance(txn_id, str) or not txn_id.strip():
        raise LedgerError("ERR_TXN_NOT_FOUND", 404, "Invalid txn_id.")
    conn = get_bank_connection(src_bank, data_dir=data_dir)
    try:
        row = conn.execute(
            "SELECT dst_bank FROM transactions WHERE txn_id = ? AND src_bank = ?",
            (txn_id, src_bank),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise LedgerError(
            "ERR_TXN_NOT_FOUND",
            404,
            f"Transaction '{txn_id}' not found in originating bank '{src_bank}'.",
        )
    dst_bank = row["dst_bank"]
    _validate_bank(dst_bank)
    return dst_bank


def _load_tx_and_edge(
    conn: sqlite3.Connection,
    txn_id: str,
    src_bank: str,
) -> tuple[sqlite3.Row, sqlite3.Row]:
    tx = conn.execute(
        "SELECT * FROM main.transactions WHERE txn_id = ? AND src_bank = ?",
        (txn_id, src_bank),
    ).fetchone()
    if tx is None:
        raise LedgerError(
            "ERR_TXN_NOT_FOUND",
            404,
            f"Transaction '{txn_id}' not found in bank '{src_bank}'.",
        )
    edge = conn.execute(
        "SELECT * FROM hub.tokenized_edges WHERE txn_id = ?",
        (txn_id,),
    ).fetchone()
    if edge is None:
        raise LedgerError(
            "ERR_INTEGRITY_MISMATCH",
            409,
            f"Hub edge missing for transaction '{txn_id}'.",
        )
    if (
        int(tx["amount_paise"]) != int(edge["amount_paise"])
        or tx["src_bank"] != edge["src_bank"]
        or tx["dst_bank"] != edge["dst_bank"]
    ):
        raise LedgerError(
            "ERR_INTEGRITY_MISMATCH",
            409,
            f"Authenticated transaction '{txn_id}' diverges from hub edge record.",
        )
    return tx, edge


def _load_sender_account(
    conn: sqlite3.Connection,
    src_bank: str,
    src_account_ref: str,
) -> sqlite3.Row:
    row = conn.execute(
        """
        SELECT * FROM main.accounts
        WHERE bank_id = ? AND (account_id = ? OR account_token = ?)
        """,
        (src_bank, src_account_ref, src_account_ref),
    ).fetchone()
    if row is None:
        raise LedgerError(
            "ERR_ACCOUNT_NOT_FOUND",
            404,
            f"Sender account '{src_account_ref}' not found in bank '{src_bank}'.",
        )
    if row["restriction_status"] in BLOCKED_RESTRICTION_STATUSES:
        raise LedgerError(
            "ERR_ACCOUNT_RESTRICTED",
            403,
            f"Sender account status '{row['restriction_status']}' blocks debit.",
        )
    return row


def _load_receiver_account(
    conn: sqlite3.Connection,
    dst_schema: str,
    dst_bank: str,
    dst_account_ref: str,
    dst_token: str,
) -> sqlite3.Row:
    row = conn.execute(
        f"""
        SELECT * FROM {dst_schema}.accounts
        WHERE bank_id = ? AND (account_id = ? OR account_token = ?)
        """,
        (dst_bank, dst_account_ref, dst_token),
    ).fetchone()
    if row is None:
        raise LedgerError(
            "ERR_ACCOUNT_NOT_FOUND",
            404,
            f"Receiver account not found in destination bank '{dst_bank}'.",
        )
    return row


def _execute_settlement(
    txn_id: str,
    src_bank: str,
    *,
    authority: InternalLedgerAuthority,
    expected_initial_status: str,
    check_hold_expiry: bool,
    now_ts: int | None,
    data_dir: str | Path | None,
) -> dict[str, Any]:
    _validate_bank(src_bank)
    server_now = _server_time(now_ts)
    dst_bank = _peek_transaction_dst_bank(txn_id, src_bank, data_dir)

    paths = resolve_db_paths(data_dir)
    attachments: dict[str, Path] = {"hub": paths.hub_db}
    if dst_bank != src_bank:
        attachments["dst_bank_db"] = paths.bank_dbs[dst_bank]
        dst_schema = "dst_bank_db"
    else:
        dst_schema = "main"

    with attached_transaction(
        paths.bank_dbs[src_bank],
        attachments,
        data_dir=paths.data_dir,
    ) as conn:
        tx, edge = _load_tx_and_edge(conn, txn_id, src_bank)
        if tx["dst_bank"] != dst_bank:
            raise LedgerError("ERR_INTEGRITY_MISMATCH", 409, "Destination bank mismatch.")

        current_status = tx["status"]
        if current_status == "SETTLED":
            sender = _load_sender_account(conn, src_bank, tx["src_account"])
            return {
                "txn_id": txn_id,
                "status": "SETTLED",
                "idempotent_replay": True,
                "amount_paise": int(tx["amount_paise"]),
                "src_bank": src_bank,
                "dst_bank": dst_bank,
                "src_account_token": edge["src_token"],
                "dst_account_token": edge["dst_token"],
                "sender_balance_paise": int(sender["balance_paise"]),
                "sender_reserved_paise": int(sender["reserved_paise"]),
                "sender_available_paise": int(sender["balance_paise"]) - int(sender["reserved_paise"]),
                "settled_ts": tx["settled_ts"],
            }

        if current_status == "HISTORICAL_SEED":
            raise LedgerError(
                "ERR_HISTORICAL_TXN",
                409,
                f"Historical seed transaction '{txn_id}' cannot be settled.",
            )

        if current_status != expected_initial_status:
            raise LedgerError(
                "ERR_INVALID_STATE_TRANSITION",
                409,
                f"Cannot transition '{txn_id}' from '{current_status}' via this operation.",
            )

        if check_hold_expiry and tx["hold_expires_ts"] is not None:
            if server_now > int(tx["hold_expires_ts"]):
                raise LedgerError(
                    "ERR_HOLD_EXPIRED",
                    409,
                    f"Hold on '{txn_id}' expired at {tx['hold_expires_ts']} (now={server_now}).",
                )

        amount_paise = int(tx["amount_paise"])
        sender = _load_sender_account(conn, src_bank, tx["src_account"])
        receiver = _load_receiver_account(
            conn, dst_schema, dst_bank, tx["dst_account"], edge["dst_token"]
        )

        if sender["account_id"] == receiver["account_id"] and src_bank == dst_bank:
            raise LedgerError(
                "ERR_INVALID_REQUEST",
                400,
                "Self-transfer settlement between identical accounts is not allowed.",
            )

        sender_bal = int(sender["balance_paise"])
        sender_res = int(sender["reserved_paise"])
        if expected_initial_status == "HELD":
            if sender_res < amount_paise or sender_bal < amount_paise:
                raise LedgerError(
                    "ERR_INSUFFICIENT_FUNDS",
                    409,
                    f"Reserved funds insufficient to settle held transaction '{txn_id}'.",
                )
            cur = conn.execute(
                """
                UPDATE main.accounts
                SET reserved_paise = reserved_paise - ?,
                    balance_paise = balance_paise - ?
                WHERE account_id = ?
                  AND reserved_paise >= ?
                  AND balance_paise >= ?
                """,
                (amount_paise, amount_paise, sender["account_id"], amount_paise, amount_paise),
            )
        else:
            available = sender_bal - sender_res
            if available < amount_paise:
                raise LedgerError(
                    "ERR_INSUFFICIENT_FUNDS",
                    409,
                    f"Available balance {available} paise < required {amount_paise} paise.",
                )
            cur = conn.execute(
                """
                UPDATE main.accounts
                SET balance_paise = balance_paise - ?
                WHERE account_id = ?
                  AND (balance_paise - reserved_paise) >= ?
                """,
                (amount_paise, sender["account_id"], amount_paise),
            )

        if cur.rowcount != 1:
            raise LedgerError("ERR_INSUFFICIENT_FUNDS", 409, "Concurrent debit conflict.")

        cur_dst = conn.execute(
            f"""
            UPDATE {dst_schema}.accounts
            SET balance_paise = balance_paise + ?
            WHERE account_id = ?
            """,
            (amount_paise, receiver["account_id"]),
        )
        if cur_dst.rowcount != 1:
            raise LedgerError("ERR_ACCOUNT_NOT_FOUND", 404, "Failed to credit destination account.")

        conn.execute(
            """
            UPDATE main.transactions
            SET status = 'SETTLED', settled_ts = ?
            WHERE txn_id = ?
            """,
            (server_now, txn_id),
        )

        if dst_bank != src_bank:
            conn.execute(
                """
                INSERT INTO dst_bank_db.transactions (
                    txn_id, src_bank, dst_bank, src_account, dst_account,
                    amount_paise, currency, channel, timestamp, status, settled_ts
                ) VALUES (?, ?, ?, ?, ?, ?, 'INR', ?, ?, 'SETTLED', ?)
                ON CONFLICT(txn_id) DO UPDATE SET
                    status = 'SETTLED',
                    settled_ts = excluded.settled_ts
                """,
                (
                    txn_id,
                    src_bank,
                    dst_bank,
                    edge["src_token"],
                    receiver["account_id"],
                    amount_paise,
                    tx["channel"],
                    int(tx["timestamp"]),
                    server_now,
                ),
            )

        conn.execute(
            """
            UPDATE hub.tokenized_edges
            SET status = 'SETTLED', reservation_bank = NULL, settled_ts = ?
            WHERE txn_id = ?
            """,
            (server_now, txn_id),
        )

        audit_rec = append_audit_event(
            conn,
            actor_type="LEDGER",
            actor_id=authority.issued_by,
            action="TRANSACTION_SETTLED",
            target_type="TRANSACTION",
            target_id=txn_id,
            details={
                "src_bank": src_bank,
                "dst_bank": dst_bank,
                "src_token": edge["src_token"],
                "dst_token": edge["dst_token"],
                "amount_paise": amount_paise,
                "from_held": expected_initial_status == "HELD",
            },
            timestamp=server_now,
            schema="hub",
        )

        updated_sender = conn.execute(
            "SELECT balance_paise, reserved_paise FROM main.accounts WHERE account_id = ?",
            (sender["account_id"],),
        ).fetchone()
        new_bal = int(updated_sender["balance_paise"])
        new_res = int(updated_sender["reserved_paise"])

        return {
            "txn_id": txn_id,
            "status": "SETTLED",
            "idempotent_replay": False,
            "amount_paise": amount_paise,
            "src_bank": src_bank,
            "dst_bank": dst_bank,
            "src_account_token": edge["src_token"],
            "dst_account_token": edge["dst_token"],
            "sender_balance_paise": new_bal,
            "sender_reserved_paise": new_res,
            "sender_available_paise": new_bal - new_res,
            "settled_ts": server_now,
            "audit_event_id": audit_rec["event_id"],
        }


def settle_transaction(
    txn_id: str,
    src_bank: str,
    *,
    authority: InternalLedgerAuthority | None = None,
    data_dir: str | Path | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """
    Settle a ``VALIDATED_PENDING_PROCESSING`` transaction atomically across
    sender bank, receiver bank, and hub DB.
    """
    verified = _require_authority(authority, "SETTLE")
    return _execute_settlement(
        txn_id,
        src_bank,
        authority=verified,
        expected_initial_status="VALIDATED_PENDING_PROCESSING",
        check_hold_expiry=False,
        now_ts=now_ts,
        data_dir=data_dir,
    )


def hold_transaction(
    txn_id: str,
    src_bank: str,
    *,
    reason: str,
    ttl_sec: int = DEFAULT_HOLD_TTL_SEC,
    authority: InternalLedgerAuthority | None = None,
    data_dir: str | Path | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """
    Place a bounded transaction-specific reservation at the sender bank.

    Keeps ``balance_paise`` unchanged, increases ``reserved_paise`` by
    ``amount_paise`` (reducing available balance), and credits ``0`` to the
    receiver.
    """
    verified = _require_authority(authority, "HOLD")
    _validate_bank(src_bank)
    server_now = _server_time(now_ts)

    if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 256:
        raise LedgerError(
            "ERR_INVALID_HOLD_PARAMS", 400, "Hold reason must be 1..256 non-whitespace chars."
        )
    if isinstance(ttl_sec, bool) or not isinstance(ttl_sec, int) or not (0 < ttl_sec <= MAX_HOLD_TTL_SEC):
        raise LedgerError(
            "ERR_INVALID_HOLD_PARAMS",
            400,
            f"ttl_sec must be between 1 and {MAX_HOLD_TTL_SEC} seconds.",
        )

    paths = resolve_db_paths(data_dir)
    with attached_transaction(
        paths.bank_dbs[src_bank],
        {"hub": paths.hub_db},
        data_dir=paths.data_dir,
    ) as conn:
        tx, edge = _load_tx_and_edge(conn, txn_id, src_bank)
        current_status = tx["status"]

        if current_status == "HELD":
            sender = _load_sender_account(conn, src_bank, tx["src_account"])
            bal = int(sender["balance_paise"])
            res = int(sender["reserved_paise"])
            return {
                "txn_id": txn_id,
                "status": "HELD",
                "idempotent_replay": True,
                "amount_paise": int(tx["amount_paise"]),
                "src_bank": src_bank,
                "dst_bank": tx["dst_bank"],
                "src_account_token": edge["src_token"],
                "dst_account_token": edge["dst_token"],
                "reservation_bank": src_bank,
                "hold_reason": tx["hold_reason"],
                "hold_expires_ts": tx["hold_expires_ts"],
                "sender_balance_paise": bal,
                "sender_reserved_paise": res,
                "sender_available_paise": bal - res,
            }

        if current_status == "HISTORICAL_SEED":
            raise LedgerError(
                "ERR_HISTORICAL_TXN",
                409,
                f"Historical seed transaction '{txn_id}' cannot be placed on hold.",
            )

        if current_status != "VALIDATED_PENDING_PROCESSING":
            raise LedgerError(
                "ERR_INVALID_STATE_TRANSITION",
                409,
                f"Cannot hold transaction '{txn_id}' from status '{current_status}'.",
            )

        amount_paise = int(tx["amount_paise"])
        sender = _load_sender_account(conn, src_bank, tx["src_account"])
        available = int(sender["balance_paise"]) - int(sender["reserved_paise"])
        if available < amount_paise:
            raise LedgerError(
                "ERR_INSUFFICIENT_FUNDS",
                409,
                f"Available balance {available} paise < required hold {amount_paise} paise.",
            )

        cur = conn.execute(
            """
            UPDATE main.accounts
            SET reserved_paise = reserved_paise + ?
            WHERE account_id = ?
              AND (balance_paise - reserved_paise) >= ?
            """,
            (amount_paise, sender["account_id"], amount_paise),
        )
        if cur.rowcount != 1:
            raise LedgerError("ERR_INSUFFICIENT_FUNDS", 409, "Concurrent reservation conflict.")

        expires_ts = server_now + ttl_sec
        clean_reason = reason.strip()

        conn.execute(
            """
            UPDATE main.transactions
            SET status = 'HELD', hold_reason = ?, hold_expires_ts = ?
            WHERE txn_id = ?
            """,
            (clean_reason, expires_ts, txn_id),
        )
        conn.execute(
            """
            UPDATE hub.tokenized_edges
            SET status = 'HELD', reservation_bank = ?, hold_expires_ts = ?
            WHERE txn_id = ?
            """,
            (src_bank, expires_ts, txn_id),
        )

        audit_rec = append_audit_event(
            conn,
            actor_type="LEDGER",
            actor_id=verified.issued_by,
            action="TRANSACTION_HELD",
            target_type="TRANSACTION",
            target_id=txn_id,
            details={
                "src_bank": src_bank,
                "src_token": edge["src_token"],
                "dst_token": edge["dst_token"],
                "amount_paise": amount_paise,
                "reservation_bank": src_bank,
                "hold_expires_ts": expires_ts,
            },
            timestamp=server_now,
            schema="hub",
        )

        updated_sender = conn.execute(
            "SELECT balance_paise, reserved_paise FROM main.accounts WHERE account_id = ?",
            (sender["account_id"],),
        ).fetchone()
        bal = int(updated_sender["balance_paise"])
        res = int(updated_sender["reserved_paise"])

        return {
            "txn_id": txn_id,
            "status": "HELD",
            "idempotent_replay": False,
            "amount_paise": amount_paise,
            "src_bank": src_bank,
            "dst_bank": tx["dst_bank"],
            "src_account_token": edge["src_token"],
            "dst_account_token": edge["dst_token"],
            "reservation_bank": src_bank,
            "hold_reason": clean_reason,
            "hold_expires_ts": expires_ts,
            "sender_balance_paise": bal,
            "sender_reserved_paise": res,
            "sender_available_paise": bal - res,
            "audit_event_id": audit_rec["event_id"],
        }


def release_hold(
    txn_id: str,
    src_bank: str,
    *,
    reason: str = "hold_released",
    authority: InternalLedgerAuthority | None = None,
    data_dir: str | Path | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """
    Cancel a held transaction's reservation and restore sender's available
    balance without crediting the destination.
    """
    verified = _require_authority(authority, "RELEASE_HOLD")
    _validate_bank(src_bank)
    server_now = _server_time(now_ts)
    if not isinstance(reason, str) or not reason.strip():
        raise LedgerError("ERR_INVALID_HOLD_PARAMS", 400, "Release reason must be non-empty.")

    paths = resolve_db_paths(data_dir)
    with attached_transaction(
        paths.bank_dbs[src_bank],
        {"hub": paths.hub_db},
        data_dir=paths.data_dir,
    ) as conn:
        tx, edge = _load_tx_and_edge(conn, txn_id, src_bank)
        current_status = tx["status"]

        if current_status == "RELEASED":
            sender = _load_sender_account(conn, src_bank, tx["src_account"])
            bal = int(sender["balance_paise"])
            res = int(sender["reserved_paise"])
            return {
                "txn_id": txn_id,
                "status": "RELEASED",
                "idempotent_replay": True,
                "amount_paise": int(tx["amount_paise"]),
                "src_bank": src_bank,
                "dst_bank": tx["dst_bank"],
                "src_account_token": edge["src_token"],
                "dst_account_token": edge["dst_token"],
                "sender_balance_paise": bal,
                "sender_reserved_paise": res,
                "sender_available_paise": bal - res,
            }

        if current_status == "HISTORICAL_SEED":
            raise LedgerError(
                "ERR_HISTORICAL_TXN",
                409,
                f"Historical seed transaction '{txn_id}' cannot be released.",
            )

        if current_status != "HELD":
            raise LedgerError(
                "ERR_INVALID_STATE_TRANSITION",
                409,
                f"Cannot release hold on '{txn_id}' from status '{current_status}'.",
            )

        amount_paise = int(tx["amount_paise"])
        sender = _load_sender_account(conn, src_bank, tx["src_account"])
        if int(sender["reserved_paise"]) < amount_paise:
            raise LedgerError(
                "ERR_INTEGRITY_MISMATCH",
                409,
                f"Reserved balance < {amount_paise} paise for held transaction '{txn_id}'.",
            )

        cur = conn.execute(
            """
            UPDATE main.accounts
            SET reserved_paise = reserved_paise - ?
            WHERE account_id = ? AND reserved_paise >= ?
            """,
            (amount_paise, sender["account_id"], amount_paise),
        )
        if cur.rowcount != 1:
            raise LedgerError("ERR_INTEGRITY_MISMATCH", 409, "Failed to release reservation.")

        conn.execute(
            """
            UPDATE main.transactions
            SET status = 'RELEASED', hold_reason = ?
            WHERE txn_id = ?
            """,
            (reason.strip(), txn_id),
        )
        conn.execute(
            """
            UPDATE hub.tokenized_edges
            SET status = 'RELEASED', reservation_bank = NULL
            WHERE txn_id = ?
            """,
            (txn_id,),
        )

        audit_rec = append_audit_event(
            conn,
            actor_type="LEDGER",
            actor_id=verified.issued_by,
            action="HOLD_RELEASED",
            target_type="TRANSACTION",
            target_id=txn_id,
            details={
                "src_bank": src_bank,
                "src_token": edge["src_token"],
                "dst_token": edge["dst_token"],
                "amount_paise": amount_paise,
            },
            timestamp=server_now,
            schema="hub",
        )

        updated_sender = conn.execute(
            "SELECT balance_paise, reserved_paise FROM main.accounts WHERE account_id = ?",
            (sender["account_id"],),
        ).fetchone()
        bal = int(updated_sender["balance_paise"])
        res = int(updated_sender["reserved_paise"])

        return {
            "txn_id": txn_id,
            "status": "RELEASED",
            "idempotent_replay": False,
            "amount_paise": amount_paise,
            "src_bank": src_bank,
            "dst_bank": tx["dst_bank"],
            "src_account_token": edge["src_token"],
            "dst_account_token": edge["dst_token"],
            "sender_balance_paise": bal,
            "sender_reserved_paise": res,
            "sender_available_paise": bal - res,
            "audit_event_id": audit_rec["event_id"],
        }


def settle_held_transaction(
    txn_id: str,
    src_bank: str,
    *,
    authority: InternalLedgerAuthority | None = None,
    data_dir: str | Path | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """
    Authorize and settle a ``HELD`` transaction: releases reservation, debits
    sender, credits receiver, and marks ``SETTLED`` atomically.
    """
    verified = _require_authority(authority, "SETTLE_HELD")
    return _execute_settlement(
        txn_id,
        src_bank,
        authority=verified,
        expected_initial_status="HELD",
        check_hold_expiry=True,
        now_ts=now_ts,
        data_dir=data_dir,
    )


def release_expired_holds(
    src_bank: str,
    *,
    authority: InternalLedgerAuthority | None = None,
    data_dir: str | Path | None = None,
    now_ts: int | None = None,
) -> list[dict[str, Any]]:
    """
    Release all expired ``HELD`` reservations for ``src_bank`` without
    permanently locking customer funds.
    """
    _require_authority(authority, "RELEASE_HOLD")
    _validate_bank(src_bank)
    server_now = _server_time(now_ts)

    conn = get_bank_connection(src_bank, data_dir=data_dir)
    try:
        rows = conn.execute(
            """
            SELECT txn_id
            FROM transactions
            WHERE src_bank = ?
              AND status = 'HELD'
              AND hold_expires_ts IS NOT NULL
              AND hold_expires_ts < ?
            ORDER BY hold_expires_ts ASC
            """,
            (src_bank, server_now),
        ).fetchall()
    finally:
        conn.close()

    released: list[dict[str, Any]] = []
    for row in rows:
        released.append(
            release_hold(
                row["txn_id"],
                src_bank,
                reason="hold_expired_controlled_release",
                authority=authority,
                data_dir=data_dir,
                now_ts=server_now,
            )
        )
    return released
