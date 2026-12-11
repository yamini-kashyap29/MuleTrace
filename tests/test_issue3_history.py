from __future__ import annotations

import json
import secrets
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import api.ledger as ledger_module  # noqa: E402
from api.bank_service import ingest_transaction  # noqa: E402
from api.db import BANK_ORDER, get_hub_connection  # noqa: E402
from api.ledger import (  # noqa: E402
    get_account_balance,
    hold_transaction,
    issue_internal_authority,
    release_hold,
    settle_held_transaction,
    settle_transaction,
)
from api.trace_history import (  # noqa: E402
    AmbiguousHistoryCutoffError,
    InvalidAuditChainError,
    InvalidLifecycleHistoryError,
    load_trace_history,
)
from mulenet.audit import append_audit_event  # noqa: E402
from mulenet.privacy import (  # noqa: E402
    BANK_AUTH_ENV_VAR,
    TOKEN_ENV_VAR,
    TXN_MSG_TYPE,
    sign_message,
)
from scripts.init_banks import initialize_banking_databases  # noqa: E402

FIXED_NOW = 1_765_450_000


def _initialize_trace_env(monkeypatch, data_dir: Path, *, strip_historical: bool) -> Path:
    token_keys = {"v1": secrets.token_hex(32)}
    auth_keys = {bank: {"k1": secrets.token_hex(32)} for bank in BANK_ORDER}
    monkeypatch.setenv(TOKEN_ENV_VAR, json.dumps(token_keys))
    monkeypatch.setenv(BANK_AUTH_ENV_VAR, json.dumps(auth_keys))
    initialize_banking_databases(data_dir=data_dir, use_fixture_only=True)
    if strip_historical:
        conn = get_hub_connection(data_dir=data_dir)
        try:
            conn.execute("DELETE FROM tokenized_edges WHERE status = 'HISTORICAL_SEED'")
        finally:
            conn.close()
    return data_dir


@pytest.fixture
def trace_env(monkeypatch, tmp_path) -> Path:
    return _initialize_trace_env(
        monkeypatch, tmp_path / "trace_data", strip_historical=True
    )


@pytest.fixture
def historical_env(monkeypatch, tmp_path) -> Path:
    return _initialize_trace_env(
        monkeypatch, tmp_path / "historical_data", strip_historical=False
    )


def _signed_payment(
    *,
    txn_id: str,
    amount_paise: int = 500_000,
    src_bank: str = "HDFC",
    dst_bank: str = "PYTM",
    src_account: str = "HDFC0000001",
    dst_account: str = "PYTM0000001",
    ts: int = FIXED_NOW,
) -> dict:
    payload = {
        "txn_id": txn_id,
        "src_bank": src_bank,
        "dst_bank": dst_bank,
        "src_account": src_account,
        "dst_account": dst_account,
        "amount_paise": amount_paise,
        "currency": "INR",
        "channel": "UPI",
        "ts": ts,
        "nonce": f"nonce_{txn_id}",
        "idempotency_key": f"idem_{txn_id}",
        "auth_key_version": "k1",
    }
    payload["mac"] = sign_message(
        src_bank, TXN_MSG_TYPE, payload, key_version="k1"
    )
    return payload


def _ingest(data_dir: Path, txn_id: str, *, amount_paise: int = 500_000) -> dict:
    return ingest_transaction(
        _signed_payment(txn_id=txn_id, amount_paise=amount_paise),
        data_dir=data_dir,
        now_ts=FIXED_NOW,
    )


def _load(
    data_dir: Path,
    *,
    as_of_ts: int = FIXED_NOW + 100,
    as_of_order: int | None = None,
    seed_txn_id: str | None = None,
):
    return load_trace_history(
        data_dir=data_dir,
        as_of_ts=as_of_ts,
        as_of_order=as_of_order,
        seed_txn_id=seed_txn_id,
    )


def _auth(scope: str):
    return issue_internal_authority(scope, "Track C lifecycle integration test")


def _actions(history, txn_id: str) -> list[str]:
    return [event.event_type for event in history.events if event.txn_id == txn_id]


def test_authenticated_ingestion_and_settlement_are_audit_backed(trace_env: Path) -> None:
    data_dir = trace_env
    _ingest(data_dir, "TRACE_ACCEPT_SETTLE")

    accepted = _load(data_dir, as_of_ts=FIXED_NOW, seed_txn_id="TRACE_ACCEPT_SETTLE")
    assert accepted.history_status == "COMPLETE"
    assert _actions(accepted, "TRACE_ACCEPT_SETTLE") == ["ACCEPTED"]
    assert accepted.events[0].source_ledger_status == "VALIDATED_PENDING_PROCESSING"
    assert accepted.events[0].destination_credited_paise == 0

    settle_transaction(
        "TRACE_ACCEPT_SETTLE",
        "HDFC",
        authority=_auth("SETTLE"),
        data_dir=data_dir,
        now_ts=FIXED_NOW + 10,
    )
    settled = _load(data_dir, seed_txn_id="TRACE_ACCEPT_SETTLE")
    assert settled.history_status == "COMPLETE"
    assert _actions(settled, "TRACE_ACCEPT_SETTLE") == ["ACCEPTED", "SETTLED"]
    assert settled.events[-1].destination_credited_paise == 500_000
    assert settled.events[-1].effective_ts == FIXED_NOW + 10
    assert settled.events[-1].event_order > settled.events[0].event_order


def test_hold_reserves_at_sender_and_is_not_destination_credit(trace_env: Path) -> None:
    data_dir = trace_env
    _ingest(data_dir, "TRACE_HELD")
    hold_transaction(
        "TRACE_HELD",
        "HDFC",
        reason="synthetic investigation",
        ttl_sec=60,
        authority=_auth("HOLD"),
        data_dir=data_dir,
        now_ts=FIXED_NOW + 10,
    )

    history = _load(data_dir, seed_txn_id="TRACE_HELD")
    held = history.events[-1]
    sender = get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)
    assert held.event_type == "HELD"
    assert held.reservation_bank == "HDFC"
    assert held.sender_reserved_paise == 500_000
    assert held.destination_credited_paise == 0
    assert sender["reserved_paise"] == 500_000


def test_release_restores_sender_reservation_from_release_audit(trace_env: Path) -> None:
    data_dir = trace_env
    _ingest(data_dir, "TRACE_RELEASE")
    hold_transaction(
        "TRACE_RELEASE",
        "HDFC",
        reason="synthetic investigation",
        authority=_auth("HOLD"),
        data_dir=data_dir,
        now_ts=FIXED_NOW + 10,
    )
    release_hold(
        "TRACE_RELEASE",
        "HDFC",
        authority=_auth("RELEASE_HOLD"),
        data_dir=data_dir,
        now_ts=FIXED_NOW + 20,
    )

    history = _load(data_dir, seed_txn_id="TRACE_RELEASE")
    released = history.events[-1]
    sender = get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)
    assert _actions(history, "TRACE_RELEASE") == ["ACCEPTED", "HELD", "RELEASED"]
    assert released.reservation_bank == "HDFC"
    assert released.sender_reserved_paise == 0
    assert released.destination_credited_paise == 0
    assert sender["reserved_paise"] == 0


def test_settlement_after_hold_credits_destination_once(trace_env: Path) -> None:
    data_dir = trace_env
    _ingest(data_dir, "TRACE_SETTLE_HELD")
    hold_transaction(
        "TRACE_SETTLE_HELD",
        "HDFC",
        reason="synthetic investigation",
        authority=_auth("HOLD"),
        data_dir=data_dir,
        now_ts=FIXED_NOW + 10,
    )
    receiver_before = get_account_balance(
        "PYTM", "PYTM0000001", data_dir=data_dir
    )["balance_paise"]
    settle_held_transaction(
        "TRACE_SETTLE_HELD",
        "HDFC",
        authority=_auth("SETTLE_HELD"),
        data_dir=data_dir,
        now_ts=FIXED_NOW + 20,
    )
    receiver_after = get_account_balance(
        "PYTM", "PYTM0000001", data_dir=data_dir
    )["balance_paise"]
    assert receiver_after - receiver_before == 500_000
    replay = settle_held_transaction(
        "TRACE_SETTLE_HELD",
        "HDFC",
        authority=_auth("SETTLE_HELD"),
        data_dir=data_dir,
        now_ts=FIXED_NOW + 21,
    )
    assert replay["idempotent_replay"] is True
    assert (
        get_account_balance("PYTM", "PYTM0000001", data_dir=data_dir)[
            "balance_paise"
        ]
        == receiver_after
    )

    settled = _load(data_dir, seed_txn_id="TRACE_SETTLE_HELD")
    events = [event for event in settled.events if event.txn_id == "TRACE_SETTLE_HELD"]
    assert [event.event_type for event in events] == [
        "ACCEPTED",
        "HELD",
        "SETTLED_AFTER_HOLD",
    ]
    assert events[-1].sender_reserved_paise == 0
    assert events[-1].destination_credited_paise == 500_000
    assert settled.history_status == "COMPLETE"


def test_as_of_before_hold_ignores_future_latest_edge_state(trace_env: Path) -> None:
    data_dir = trace_env
    _ingest(data_dir, "TRACE_CUTOFF_HOLD")
    hold_transaction(
        "TRACE_CUTOFF_HOLD",
        "HDFC",
        reason="synthetic investigation",
        authority=_auth("HOLD"),
        data_dir=data_dir,
        now_ts=FIXED_NOW + 10,
    )

    history = _load(
        data_dir,
        as_of_ts=FIXED_NOW + 5,
        seed_txn_id="TRACE_CUTOFF_HOLD",
    )
    assert history.history_status == "COMPLETE"
    assert _actions(history, "TRACE_CUTOFF_HOLD") == ["ACCEPTED"]


def test_as_of_before_release_preserves_held_state(trace_env: Path) -> None:
    data_dir = trace_env
    _ingest(data_dir, "TRACE_CUTOFF_RELEASE")
    hold_transaction(
        "TRACE_CUTOFF_RELEASE",
        "HDFC",
        reason="synthetic investigation",
        authority=_auth("HOLD"),
        data_dir=data_dir,
        now_ts=FIXED_NOW + 10,
    )
    release_hold(
        "TRACE_CUTOFF_RELEASE",
        "HDFC",
        authority=_auth("RELEASE_HOLD"),
        data_dir=data_dir,
        now_ts=FIXED_NOW + 20,
    )

    history = _load(
        data_dir,
        as_of_ts=FIXED_NOW + 15,
        seed_txn_id="TRACE_CUTOFF_RELEASE",
    )
    assert _actions(history, "TRACE_CUTOFF_RELEASE") == ["ACCEPTED", "HELD"]
    assert history.events[-1].sender_reserved_paise == 500_000
    assert history.events[-1].destination_credited_paise == 0


def test_equal_timestamp_events_follow_audit_sequence(trace_env: Path) -> None:
    data_dir = trace_env
    result = _ingest(data_dir, "TRACE_EQUAL_TS")
    hold_transaction(
        "TRACE_EQUAL_TS",
        "HDFC",
        reason="synthetic investigation",
        authority=_auth("HOLD"),
        data_dir=data_dir,
        now_ts=FIXED_NOW,
    )

    full = _load(data_dir, as_of_ts=FIXED_NOW, seed_txn_id="TRACE_EQUAL_TS")
    events = [event for event in full.events if event.txn_id == "TRACE_EQUAL_TS"]
    assert [event.event_type for event in events] == ["ACCEPTED", "HELD"]
    assert [event.event_order for event in events] == sorted(
        event.event_order for event in events
    )

    hub = get_hub_connection(data_dir=data_dir)
    try:
        accepted_seq = hub.execute(
            "SELECT seq FROM audit_logs WHERE event_id = ?",
            (result["audit_event_id"],),
        ).fetchone()["seq"]
    finally:
        hub.close()
    at_accepted_order = _load(
        data_dir,
        as_of_ts=FIXED_NOW,
        as_of_order=accepted_seq,
        seed_txn_id="TRACE_EQUAL_TS",
    )
    assert _actions(at_accepted_order, "TRACE_EQUAL_TS") == ["ACCEPTED"]


def test_conflicting_audit_timestamps_fail_safely(trace_env: Path) -> None:
    data_dir = trace_env
    _ingest(data_dir, "TRACE_CLOCK_REGRESSION")
    hold_transaction(
        "TRACE_CLOCK_REGRESSION",
        "HDFC",
        reason="synthetic investigation",
        authority=_auth("HOLD"),
        data_dir=data_dir,
        now_ts=FIXED_NOW - 1,
    )
    with pytest.raises(InvalidLifecycleHistoryError, match="timestamp regressed"):
        _load(data_dir, seed_txn_id="TRACE_CLOCK_REGRESSION")


def test_tampered_audit_chain_is_rejected(trace_env: Path) -> None:
    data_dir = trace_env
    result = _ingest(data_dir, "TRACE_TAMPER")
    hub = get_hub_connection(data_dir=data_dir)
    try:
        hub.execute(
            "UPDATE audit_logs SET details_json = ? WHERE event_id = ?",
            ('{"amount_paise":1}', result["audit_event_id"]),
        )
    finally:
        hub.close()
    with pytest.raises(InvalidAuditChainError) as exc:
        _load(data_dir)
    assert exc.value.history_status == "INVALID_AUDIT_CHAIN"


def test_missing_settlement_audit_is_incomplete_not_inferred(
    trace_env: Path, monkeypatch
) -> None:
    data_dir = trace_env
    result = _ingest(data_dir, "TRACE_MISSING_SETTLE_AUDIT")
    append_real = ledger_module.append_audit_event

    def omit_settlement_audit(conn, **kwargs):
        if kwargs["action"] == "TRANSACTION_SETTLED":
            return {"event_id": "intentionally-omitted"}
        return append_real(conn, **kwargs)

    monkeypatch.setattr(ledger_module, "append_audit_event", omit_settlement_audit)
    settle_transaction(
        "TRACE_MISSING_SETTLE_AUDIT",
        "HDFC",
        authority=_auth("SETTLE"),
        data_dir=data_dir,
        now_ts=FIXED_NOW + 10,
    )
    monkeypatch.setattr(ledger_module, "append_audit_event", append_real)

    history = _load(data_dir, seed_txn_id="TRACE_MISSING_SETTLE_AUDIT")
    assert history.audit_chain_verified is True
    assert history.history_status == "INCOMPLETE"
    assert _actions(history, "TRACE_MISSING_SETTLE_AUDIT") == ["ACCEPTED"]
    assert history.events[0].history_completeness == "PARTIAL"
    assert any("edge status was not used to invent events" in item for item in history.limitations)
    assert result["txn_id"] == "TRACE_MISSING_SETTLE_AUDIT"


def test_historical_seed_is_unsupported_not_a_new_settled_credit(
    historical_env: Path,
) -> None:
    history = _load(
        historical_env,
        as_of_ts=3_000_000_000,
        seed_txn_id="SEED_000001",
    )
    assert history.history_status == "UNSUPPORTED_HISTORICAL_TRANSACTION"
    assert history.events == ()
    assert history.unsupported_historical_txn_ids == ("SEED_000001",)


def test_edge_audit_metadata_conflict_is_rejected(trace_env: Path) -> None:
    data_dir = trace_env
    _ingest(data_dir, "TRACE_EDGE_CONFLICT")
    hub = get_hub_connection(data_dir=data_dir)
    try:
        hub.execute(
            "UPDATE tokenized_edges SET src_token = ? WHERE txn_id = ?",
            ("tok_mock_conflicting_sender", "TRACE_EDGE_CONFLICT"),
        )
    finally:
        hub.close()
    with pytest.raises(InvalidLifecycleHistoryError, match="conflicts with tokenized"):
        _load(data_dir, seed_txn_id="TRACE_EDGE_CONFLICT")


def test_expired_hold_is_not_inferred_as_released(trace_env: Path) -> None:
    data_dir = trace_env
    _ingest(data_dir, "TRACE_EXPIRED_HOLD")
    hold_transaction(
        "TRACE_EXPIRED_HOLD",
        "HDFC",
        reason="synthetic investigation",
        ttl_sec=5,
        authority=_auth("HOLD"),
        data_dir=data_dir,
        now_ts=FIXED_NOW + 10,
    )
    history = _load(
        data_dir,
        as_of_ts=FIXED_NOW + 100,
        seed_txn_id="TRACE_EXPIRED_HOLD",
    )
    assert _actions(history, "TRACE_EXPIRED_HOLD") == ["ACCEPTED", "HELD"]
    assert history.events[-1].event_type == "HELD"


def test_output_contains_only_allowlisted_tokenized_financial_metadata(
    trace_env: Path,
) -> None:
    data_dir = trace_env
    _ingest(data_dir, "TRACE_NO_RAW_IDS")
    history = _load(data_dir, seed_txn_id="TRACE_NO_RAW_IDS")
    output = json.dumps([event.model_dump() for event in history.events])
    assert "HDFC0000001" not in output
    assert "PYTM0000001" not in output
    assert "actor_id" not in output
    assert "details_json" not in output
    assert "tok_v1_" in output


def test_as_of_order_must_identify_audit_event_at_cutoff(trace_env: Path) -> None:
    data_dir = trace_env
    _ingest(data_dir, "TRACE_AMBIGUOUS_CUTOFF")
    with pytest.raises(AmbiguousHistoryCutoffError):
        _load(
            data_dir,
            as_of_ts=FIXED_NOW,
            as_of_order=999_999,
            seed_txn_id="TRACE_AMBIGUOUS_CUTOFF",
        )


def test_impossible_transition_in_valid_chain_is_detected(trace_env: Path) -> None:
    data_dir = trace_env
    _ingest(data_dir, "TRACE_IMPOSSIBLE")
    settle_transaction(
        "TRACE_IMPOSSIBLE",
        "HDFC",
        authority=_auth("SETTLE"),
        data_dir=data_dir,
        now_ts=FIXED_NOW + 1,
    )
    hub = get_hub_connection(data_dir=data_dir)
    try:
        edge = hub.execute(
            """
            SELECT src_bank, src_token, dst_token, amount_paise
            FROM tokenized_edges WHERE txn_id = ?
            """,
            ("TRACE_IMPOSSIBLE",),
        ).fetchone()
        hub.execute("BEGIN IMMEDIATE")
        append_audit_event(
            hub,
            actor_type="LEDGER",
            actor_id="test",
            action="TRANSACTION_HELD",
            target_type="TRANSACTION",
            target_id="TRACE_IMPOSSIBLE",
            details={
                "src_bank": edge["src_bank"],
                "src_token": edge["src_token"],
                "dst_token": edge["dst_token"],
                "amount_paise": edge["amount_paise"],
                "reservation_bank": edge["src_bank"],
                "hold_expires_ts": FIXED_NOW + 62,
            },
            timestamp=FIXED_NOW + 2,
        )
        hub.execute("COMMIT")
    finally:
        if hub.in_transaction:
            hub.execute("ROLLBACK")
        hub.close()

    with pytest.raises(InvalidLifecycleHistoryError, match="impossible lifecycle state"):
        _load(data_dir, seed_txn_id="TRACE_IMPOSSIBLE")
