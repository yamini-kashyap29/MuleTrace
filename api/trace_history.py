"""Audit-backed, read-only transaction lifecycle history for Track C."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Mapping

from mulenet.audit import verify_audit_chain
from mulenet.trace_contracts import LifecycleEvent

from api.db import get_hub_connection

HistoryStatus = Literal[
    "COMPLETE",
    "INCOMPLETE",
    "INVALID_AUDIT_CHAIN",
    "UNSUPPORTED_HISTORICAL_TRANSACTION",
]

_LIFECYCLE_ACTIONS = {
    "TRANSACTION_ACCEPTED",
    "TRANSACTION_HELD",
    "TRANSACTION_SETTLED",
    "HOLD_RELEASED",
}
_EDGE_COLUMNS = (
    "txn_id",
    "src_token",
    "dst_token",
    "src_bank",
    "dst_bank",
    "amount_paise",
    "currency",
    "channel",
    "timestamp",
    "status",
    "reservation_bank",
    "hold_expires_ts",
    "settled_ts",
)


class TraceHistoryError(RuntimeError):
    """Base error for safely rejecting unavailable or inconsistent history."""


class InvalidAuditChainError(TraceHistoryError):
    """Raised when the stored audit chain does not verify."""

    history_status: HistoryStatus = "INVALID_AUDIT_CHAIN"


class InvalidLifecycleHistoryError(TraceHistoryError):
    """Raised when audit metadata conflicts or describes an impossible order."""


class AmbiguousHistoryCutoffError(ValueError):
    """Raised when an audit sequence cannot identify the requested timestamp cutoff."""


class HistoryTransactionNotFoundError(LookupError):
    """Raised when the requested seed transaction is absent from the hub snapshot."""


@dataclass(frozen=True)
class TraceHistoryResult:
    events: tuple[LifecycleEvent, ...]
    history_status: HistoryStatus
    limitations: tuple[str, ...]
    audit_chain_verified: bool
    audit_entries_checked: int
    as_of_ts: int
    as_of_order: int | None
    unsupported_historical_txn_ids: tuple[str, ...]


def _validate_request(
    as_of_ts: int,
    as_of_order: int | None,
    seed_txn_id: str | None,
) -> None:
    if isinstance(as_of_ts, bool) or not isinstance(as_of_ts, int) or as_of_ts < 0:
        raise ValueError("as_of_ts must be a non-negative integer.")
    if as_of_order is not None and (
        isinstance(as_of_order, bool)
        or not isinstance(as_of_order, int)
        or as_of_order < 1
    ):
        raise ValueError("as_of_order must be a positive audit sequence number.")
    if seed_txn_id is not None and (
        not isinstance(seed_txn_id, str) or not seed_txn_id.strip()
    ):
        raise ValueError("seed_txn_id must be a non-empty string when supplied.")


def _audit_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT seq, event_id, timestamp, action, target_type, target_id, details_json
        FROM audit_logs
        WHERE action IN (?, ?, ?, ?)
          AND target_type = 'TRANSACTION'
        ORDER BY seq ASC
        """,
        (
            "TRANSACTION_ACCEPTED",
            "TRANSACTION_HELD",
            "TRANSACTION_SETTLED",
            "HOLD_RELEASED",
        ),
    ).fetchall()


def _parse_details(row: sqlite3.Row) -> dict:
    try:
        details = json.loads(row["details_json"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise InvalidLifecycleHistoryError(
            f"Audit event at sequence {row['seq']} has invalid lifecycle metadata."
        ) from exc
    if not isinstance(details, dict):
        raise InvalidLifecycleHistoryError(
            f"Audit event at sequence {row['seq']} has invalid lifecycle metadata."
        )
    return details


def _check_common_metadata(details: dict, edge: dict, audit_row: sqlite3.Row) -> None:
    if audit_row["action"] in ("TRANSACTION_ACCEPTED", "TRANSACTION_SETTLED") and (
        "dst_bank" not in details
    ):
        raise InvalidLifecycleHistoryError(
            f"Audit event at sequence {audit_row['seq']} lacks destination bank metadata."
        )
    expected: dict[str, str | int] = {
        "src_bank": edge["src_bank"],
        "src_token": edge["src_token"],
        "dst_token": edge["dst_token"],
        "amount_paise": edge["amount_paise"],
    }
    if "dst_bank" in details:
        expected["dst_bank"] = edge["dst_bank"]
    for key, value in expected.items():
        actual = details.get(key)
        if key == "amount_paise":
            matches = isinstance(actual, int) and not isinstance(actual, bool) and actual == value
        else:
            matches = isinstance(actual, str) and actual == value
        if not matches:
            raise InvalidLifecycleHistoryError(
                f"Audit event at sequence {audit_row['seq']} conflicts with tokenized transaction metadata."
            )
    if audit_row["target_id"] != edge["txn_id"]:
        raise InvalidLifecycleHistoryError(
            f"Audit event at sequence {audit_row['seq']} has a conflicting transaction identifier."
        )


def _normalized_event(
    audit_row: sqlite3.Row,
    details: dict,
    edge: dict,
    *,
    event_type: str,
    history_completeness: str,
    reservation_bank: str | None = None,
    hold_expires_ts: int | None = None,
    exit_classification: str | None = None,
) -> LifecycleEvent:
    action = audit_row["action"]
    amount = int(edge["amount_paise"])
    explicit_exit = event_type == "EXPLICIT_EXIT"
    trace_boundary = exit_classification is not None
    base = {
        "contract_version": "1.0",
        "event_id": audit_row["event_id"],
        "event_order": int(audit_row["seq"]),
        "txn_id": edge["txn_id"],
        "event_type": event_type,
        "effective_ts": int(audit_row["timestamp"]),
        "initiated_ts": int(edge["timestamp"]),
        "src_token": edge["src_token"],
        "dst_token": "tok_trace_boundary_scn06" if trace_boundary else edge["dst_token"],
        "src_bank": edge["src_bank"],
        "dst_bank": "TRACE_BOUNDARY" if trace_boundary else edge["dst_bank"],
        "currency": edge["currency"],
        "amount_paise": amount,
        "amount_mode": "EXACT_SYNTHETIC",
        "channel": edge["channel"],
        "token_version": None,
        "reservation_bank": reservation_bank,
        "hold_expires_ts": hold_expires_ts,
        "reservation_evidence": event_type
        in ("HELD", "RELEASED", "SETTLED_AFTER_HOLD"),
        "sender_reserved_paise": amount
        if event_type == "HELD"
        else 0
        if event_type in ("RELEASED", "SETTLED_AFTER_HOLD")
        else None,
        "destination_credited_paise": (
            amount if event_type in ("SETTLED", "SETTLED_AFTER_HOLD") else 0
        ),
        "synthetic_data_mode": "LIVE_SYNTHETIC",
        "history_source": f"hub.audit_logs:{action}",
        "history_completeness": history_completeness,
        "source_ledger_status": {
            "ACCEPTED": "VALIDATED_PENDING_PROCESSING",
            "HELD": "HELD",
            "RELEASED": "RELEASED",
            "SETTLED": "SETTLED",
            "SETTLED_AFTER_HOLD": "SETTLED",
            "EXPLICIT_EXIT": "SETTLED",
        }[event_type],
        "exit_classification": exit_classification,
    }
    if trace_boundary:
        if explicit_exit:
            base["destination_credited_paise"] = 0
        base["history_source"] = (
            f"hub.audit_logs:{action};approved_scenario_trace_boundary"
        )
    if event_type == "HELD":
        if details.get("reservation_bank") != edge["src_bank"]:
            raise InvalidLifecycleHistoryError(
                f"Hold event at sequence {audit_row['seq']} lacks sender reservation metadata."
            )
        hold_expires = details.get("hold_expires_ts")
        if isinstance(hold_expires, bool) or not isinstance(hold_expires, int):
            raise InvalidLifecycleHistoryError(
                f"Hold event at sequence {audit_row['seq']} has invalid expiry metadata."
            )
        base["hold_expires_ts"] = hold_expires
        base["reservation_bank"] = edge["src_bank"]
    elif event_type in ("RELEASED", "SETTLED_AFTER_HOLD"):
        base["reservation_bank"] = reservation_bank or edge["src_bank"]
        base["hold_expires_ts"] = hold_expires_ts
    return LifecycleEvent.model_validate(base)


def _cutoff_includes(
    row: sqlite3.Row,
    as_of_ts: int,
    as_of_order: int | None,
) -> bool:
    timestamp = int(row["timestamp"])
    if timestamp < as_of_ts:
        return True
    if timestamp > as_of_ts:
        return False
    return as_of_order is None or int(row["seq"]) <= as_of_order


def load_trace_history(
    *,
    data_dir: str | Path | None,
    as_of_ts: int,
    as_of_order: int | None = None,
    seed_txn_id: str | None = None,
    exit_classifications: Mapping[str, Mapping[str, Any]] | None = None,
) -> TraceHistoryResult:
    """Load normalized lifecycle events from one verified hub snapshot.

    ``data_dir`` is an internal server-resolved database location; this module
    exposes no HTTP interface for clients to select database paths.
    """
    _validate_request(as_of_ts, as_of_order, seed_txn_id)
    approved_exits = exit_classifications or {}
    conn = get_hub_connection(data_dir=data_dir)
    try:
        conn.execute("BEGIN")
        edges = [
            dict(row)
            for row in conn.execute(
                f"SELECT {', '.join(_EDGE_COLUMNS)} FROM tokenized_edges ORDER BY txn_id"
            ).fetchall()
        ]
        audit_check = verify_audit_chain(conn)
        if not audit_check["chain_valid"]:
            raise InvalidAuditChainError(
                "The hub audit chain failed verification "
                f"at sequence {audit_check['first_invalid_seq']}: {audit_check['reason']}"
            )
        all_audit_rows = _audit_rows(conn)
        last_lifecycle_ts: int | None = None
        for row in all_audit_rows:
            timestamp = int(row["timestamp"])
            if last_lifecycle_ts is not None and timestamp < last_lifecycle_ts:
                raise InvalidLifecycleHistoryError(
                    f"Lifecycle audit timestamp regressed at sequence {row['seq']}."
                )
            last_lifecycle_ts = timestamp

        if as_of_order is not None:
            order_row = conn.execute(
                "SELECT timestamp FROM audit_logs WHERE seq = ?", (as_of_order,)
            ).fetchone()
            if order_row is None or int(order_row["timestamp"]) != as_of_ts:
                raise AmbiguousHistoryCutoffError(
                    "as_of_order must identify an audit entry at as_of_ts."
                )

        edge_by_txn = {edge["txn_id"]: edge for edge in edges}
        if seed_txn_id is not None and seed_txn_id not in edge_by_txn:
            raise HistoryTransactionNotFoundError(
                f"Seed transaction {seed_txn_id!r} is absent from tokenized hub history."
            )

        audit_by_txn: dict[str, list[sqlite3.Row]] = {}
        orphaned_actions = 0
        for row in all_audit_rows:
            txn_id = row["target_id"]
            if txn_id not in edge_by_txn:
                orphaned_actions += 1
                continue
            audit_by_txn.setdefault(txn_id, []).append(row)

        limitations: list[str] = [
            "The local audit chain is unanchored and tamper-evident, not immutable; tail truncation or full-database rewrite cannot be detected."
        ]
        if orphaned_actions:
            limitations.append(
                "One or more lifecycle audit actions have no matching tokenized edge."
            )

        unsupported_ids: list[str] = []
        incomplete_ids: set[str] = set()
        per_txn_events: dict[str, list[LifecycleEvent]] = {}

        for txn_id, edge in edge_by_txn.items():
            if edge["status"] == "HISTORICAL_SEED":
                unsupported_ids.append(txn_id)
                continue
            txn_rows = audit_by_txn.get(txn_id, [])
            if not txn_rows:
                incomplete_ids.add(txn_id)
                continue

            if not str(edge["src_token"]).startswith("tok_") or not str(
                edge["dst_token"]
            ).startswith("tok_"):
                raise InvalidLifecycleHistoryError(
                    "Tokenized edge contains a non-token account reference."
                )
            timeline: list[tuple[sqlite3.Row, dict, str]] = []
            state = "ACCEPTED"
            seen_acceptance = False
            had_hold = False
            prior_reservation_expiry: int | None = None
            for row in txn_rows:
                timestamp = int(row["timestamp"])
                if timestamp < int(edge["timestamp"]) and row["action"] == "TRANSACTION_ACCEPTED":
                    raise InvalidLifecycleHistoryError(
                        f"Acceptance audit timestamp precedes transaction initiation at sequence {row['seq']}."
                    )
                details = _parse_details(row)
                _check_common_metadata(details, edge, row)
                action = row["action"]
                exit_info = approved_exits.get(txn_id)
                if exit_info is not None and (
                    edge["src_bank"] != exit_info.get("src_bank")
                    or edge["dst_bank"] != exit_info.get("dst_bank")
                    or int(edge["amount_paise"]) != exit_info.get("amount_paise")
                ):
                    raise InvalidLifecycleHistoryError(
                        f"Approved trace-boundary transaction {txn_id!r} conflicts with its scenario definition."
                    )

                if action == "TRANSACTION_ACCEPTED":
                    if seen_acceptance or len(timeline) != 0:
                        raise InvalidLifecycleHistoryError(
                            f"Duplicate or out-of-order acceptance audit for transaction {txn_id!r}."
                        )
                    if details.get("status") != "VALIDATED_PENDING_PROCESSING":
                        raise InvalidLifecycleHistoryError(
                            f"Acceptance audit at sequence {row['seq']} has an unsupported status."
                        )
                    seen_acceptance = True
                    state = "ACCEPTED"
                    event_type = "ACCEPTED"
                elif action == "TRANSACTION_HELD":
                    if state != "ACCEPTED":
                        raise InvalidLifecycleHistoryError(
                            f"Hold audit at sequence {row['seq']} follows an impossible lifecycle state."
                        )
                    hold_expiry = details.get("hold_expires_ts")
                    if (
                        isinstance(hold_expiry, bool)
                        or not isinstance(hold_expiry, int)
                        or hold_expiry != edge["hold_expires_ts"]
                    ):
                        raise InvalidLifecycleHistoryError(
                            f"Hold audit at sequence {row['seq']} conflicts with reservation metadata."
                        )
                    if (
                        details.get("reservation_bank") != edge["src_bank"]
                    ):
                        raise InvalidLifecycleHistoryError(
                            f"Hold audit at sequence {row['seq']} conflicts with reservation metadata."
                        )
                    if timestamp > hold_expiry:
                        raise InvalidLifecycleHistoryError(
                            f"Hold audit at sequence {row['seq']} occurs after its expiry."
                        )
                    state = "HELD"
                    had_hold = True
                    prior_reservation_expiry = int(details["hold_expires_ts"])
                    event_type = "HELD"
                elif action == "HOLD_RELEASED":
                    if state in ("SETTLED", "RELEASED"):
                        raise InvalidLifecycleHistoryError(
                            f"Release audit at sequence {row['seq']} follows an impossible lifecycle state."
                        )
                    if state != "HELD":
                        incomplete_ids.add(txn_id)
                    state = "RELEASED"
                    event_type = "RELEASED"
                else:
                    from_held = details.get("from_held")
                    if not isinstance(from_held, bool):
                        raise InvalidLifecycleHistoryError(
                            f"Settlement audit at sequence {row['seq']} lacks from_held provenance."
                        )
                    if from_held:
                        if state in ("SETTLED", "RELEASED"):
                            raise InvalidLifecycleHistoryError(
                                f"Held settlement audit at sequence {row['seq']} follows an impossible lifecycle state."
                            )
                        if state != "HELD":
                            incomplete_ids.add(txn_id)
                        state = "SETTLED"
                        event_type = "SETTLED_AFTER_HOLD"
                    else:
                        if state == "HELD":
                            raise InvalidLifecycleHistoryError(
                                f"Settlement audit at sequence {row['seq']} conflicts with the held lifecycle state."
                            )
                        if state != "ACCEPTED":
                            raise InvalidLifecycleHistoryError(
                                f"Settlement audit at sequence {row['seq']} follows an impossible lifecycle state."
                            )
                        state = "SETTLED"
                        event_type = "SETTLED"

                    if exit_info is not None and event_type == "SETTLED":
                        event_type = "EXPLICIT_EXIT"

                    if edge["settled_ts"] is None or int(edge["settled_ts"]) != timestamp:
                        incomplete_ids.add(txn_id)

                if event_type in ("HELD", "RELEASED", "SETTLED_AFTER_HOLD"):
                    reservation_bank = edge["src_bank"]
                    expiry = (
                        prior_reservation_expiry
                        if event_type != "HELD"
                        else int(details["hold_expires_ts"])
                    )
                else:
                    reservation_bank = None
                    expiry = None
                timeline.append((row, details, event_type))
                per_txn_events.setdefault(txn_id, []).append(
                    _normalized_event(
                        row,
                        details,
                        edge,
                        event_type=event_type,
                        history_completeness="COMPLETE",
                        reservation_bank=reservation_bank,
                        hold_expires_ts=expiry,
                        exit_classification=(
                            str(exit_info["classification"])
                            if exit_info is not None
                            else None
                        ),
                    )
                )

            if not seen_acceptance:
                incomplete_ids.add(txn_id)
            expected_status = {
                "ACCEPTED": ("VALIDATED_PENDING_PROCESSING", "PENDING_REVIEW_HOLD"),
                "HELD": ("HELD",),
                "RELEASED": ("RELEASED",),
                "SETTLED": ("SETTLED",),
            }[state]
            if edge["status"] not in expected_status:
                incomplete_ids.add(txn_id)
            if state == "HELD":
                if edge["reservation_bank"] != edge["src_bank"]:
                    incomplete_ids.add(txn_id)
            elif edge["reservation_bank"] is not None:
                incomplete_ids.add(txn_id)
            if had_hold and edge["hold_expires_ts"] != prior_reservation_expiry:
                incomplete_ids.add(txn_id)
            if not had_hold and edge["hold_expires_ts"] is not None:
                incomplete_ids.add(txn_id)
            if state != "SETTLED" and edge["settled_ts"] is not None:
                incomplete_ids.add(txn_id)

        if unsupported_ids:
            limitations.append(
                "Historical seed edges have no supported audit-backed lifecycle and were not emitted as new settled credits."
            )
        if incomplete_ids:
            limitations.append(
                "One or more tokenized edge states lack matching complete lifecycle audit evidence; edge status was not used to invent events."
            )
        if not all_audit_rows:
            limitations.append("No supported lifecycle audit events were captured.")

        if seed_txn_id is not None and seed_txn_id in unsupported_ids:
            return TraceHistoryResult(
                events=(),
                history_status="UNSUPPORTED_HISTORICAL_TRANSACTION",
                limitations=tuple(limitations),
                audit_chain_verified=True,
                audit_entries_checked=int(audit_check["checked_count"]),
                as_of_ts=as_of_ts,
                as_of_order=as_of_order,
                unsupported_historical_txn_ids=(seed_txn_id,),
            )

        history_status: HistoryStatus = (
            "INCOMPLETE"
            if incomplete_ids or unsupported_ids or orphaned_actions or not edges or not all_audit_rows
            else "COMPLETE"
        )
        normalized_events = [
            event
            for txn_id, txn_events in per_txn_events.items()
            for event in txn_events
            if _cutoff_includes(
                next(row for row in audit_by_txn[txn_id] if row["event_id"] == event.event_id),
                as_of_ts,
                as_of_order,
            )
        ]
        if history_status == "INCOMPLETE":
            normalized_events = [
                event.model_copy(update={"history_completeness": "PARTIAL"})
                if event.txn_id in incomplete_ids or event.txn_id in unsupported_ids
                else event
                for event in normalized_events
            ]
        normalized_events.sort(key=lambda event: (event.effective_ts, event.event_order))
        return TraceHistoryResult(
            events=tuple(normalized_events),
            history_status=history_status,
            limitations=tuple(limitations),
            audit_chain_verified=True,
            audit_entries_checked=int(audit_check["checked_count"]),
            as_of_ts=as_of_ts,
            as_of_order=as_of_order,
            unsupported_historical_txn_ids=tuple(sorted(unsupported_ids)),
        )
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            raise TraceHistoryError(
                "Hub lifecycle tables are missing; initialize the hub schema first."
            ) from exc
        raise
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()
