"""
Tests for MuleTrace Feature A4:
Financial ledger, settlement, transaction holds, multi-DB ATTACH atomicity,
financial conservation, and fail-closed authorization boundaries.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from api.bank_service import ingest_transaction  # noqa: E402
from api.db import (  # noqa: E402
    BANK_ORDER,
    get_bank_connection,
    get_hub_connection,
)
from api.ledger import (  # noqa: E402
    InternalLedgerAuthority,
    LedgerError,
    get_account_balance,
    get_tokenized_edges,
    hold_transaction,
    issue_internal_authority,
    release_hold,
    settle_held_transaction,
    settle_transaction,
)
from mulenet.privacy import (  # noqa: E402
    BANK_AUTH_ENV_VAR,
    TOKEN_ENV_VAR,
    TXN_MSG_TYPE,
    sign_message,
)
from scripts.init_banks import initialize_banking_databases  # noqa: E402

FIXED_NOW = 1765450000


@pytest.fixture
def ledger_env(monkeypatch, tmp_path):
    """Initialize isolated bank & hub DBs with synthetic test keys."""
    token_keys = {"v1": secrets.token_hex(32)}
    auth_keys = {b: {"k1": secrets.token_hex(32)} for b in BANK_ORDER}
    monkeypatch.setenv(TOKEN_ENV_VAR, json.dumps(token_keys))
    monkeypatch.setenv(BANK_AUTH_ENV_VAR, json.dumps(auth_keys))

    data_dir = tmp_path / "ledger_data"
    initialize_banking_databases(data_dir=data_dir, use_fixture_only=True)
    return data_dir


def _auth(scope: str = "ALL") -> InternalLedgerAuthority:
    return issue_internal_authority(scope, "unit test authorization")


def _ingest_payment(
    data_dir: Path,
    *,
    txn_id: str,
    src_bank: str = "HDFC",
    dst_bank: str = "PYTM",
    src_account: str = "HDFC0000001",
    dst_account: str = "PYTM0000001",
    amount_paise: int = 1_000_000,
    nonce: str | None = None,
    idem: str | None = None,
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
        "ts": FIXED_NOW,
        "nonce": nonce or f"n_{txn_id}",
        "idempotency_key": idem or f"i_{txn_id}",
        "auth_key_version": "k1",
    }
    payload["mac"] = sign_message(src_bank, TXN_MSG_TYPE, payload, key_version="k1")
    return ingest_transaction(payload, data_dir=data_dir, now_ts=FIXED_NOW)


def _total_system_paise(data_dir: Path) -> int:
    total = 0
    for bank in BANK_ORDER:
        conn = get_bank_connection(bank, data_dir=data_dir)
        try:
            row = conn.execute("SELECT COALESCE(SUM(balance_paise), 0) FROM accounts").fetchone()
            total += int(row[0])
        finally:
            conn.close()
    return total


def test_01_and_03_successful_cross_bank_settlement_and_exact_amounts(ledger_env):
    data_dir = ledger_env
    src_before = get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)
    dst_before = get_account_balance("PYTM", "PYTM0000001", data_dir=data_dir)

    _ingest_payment(data_dir, txn_id="TXN_CROSS_01", amount_paise=1_000_000)
    res = settle_transaction("TXN_CROSS_01", "HDFC", authority=_auth("SETTLE"), data_dir=data_dir, now_ts=FIXED_NOW)

    assert res["status"] == "SETTLED"
    assert res["idempotent_replay"] is False
    assert res["amount_paise"] == 1_000_000

    src_after = get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)
    dst_after = get_account_balance("PYTM", "PYTM0000001", data_dir=data_dir)
    assert src_after["balance_paise"] == src_before["balance_paise"] - 1_000_000
    assert dst_after["balance_paise"] == dst_before["balance_paise"] + 1_000_000

    # Destination bank ledger and hub edge must both reflect SETTLED
    pytm_conn = get_bank_connection("PYTM", data_dir=data_dir)
    try:
        dst_tx = pytm_conn.execute(
            "SELECT src_account, dst_account, amount_paise, status FROM transactions WHERE txn_id = 'TXN_CROSS_01'"
        ).fetchone()
        assert dst_tx is not None
        assert dst_tx["src_account"].startswith("tok_v1_")
        assert dst_tx["dst_account"] == "PYTM0000001"
        assert dst_tx["amount_paise"] == 1_000_000
        assert dst_tx["status"] == "SETTLED"
    finally:
        pytm_conn.close()

    edges = [e for e in get_tokenized_edges(data_dir=data_dir) if e["txn_id"] == "TXN_CROSS_01"]
    assert len(edges) == 1 and edges[0]["status"] == "SETTLED"


def test_02_successful_same_bank_settlement(ledger_env):
    data_dir = ledger_env
    src_before = get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)
    dst_before = get_account_balance("HDFC", "HDFC0000003", data_dir=data_dir)

    _ingest_payment(
        data_dir,
        txn_id="TXN_SAME_01",
        src_bank="HDFC",
        dst_bank="HDFC",
        src_account="HDFC0000001",
        dst_account="HDFC0000003",
        amount_paise=750_000,
    )
    res = settle_transaction("TXN_SAME_01", "HDFC", authority=_auth("SETTLE"), data_dir=data_dir, now_ts=FIXED_NOW)
    assert res["status"] == "SETTLED"

    src_after = get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)
    dst_after = get_account_balance("HDFC", "HDFC0000003", data_dir=data_dir)
    assert src_after["balance_paise"] == src_before["balance_paise"] - 750_000
    assert dst_after["balance_paise"] == dst_before["balance_paise"] + 750_000


def test_04_insufficient_available_balance_rejected(ledger_env):
    data_dir = ledger_env
    # Reserve ₹45,000 out of ₹50,000, leaving ₹5,000 available
    _ingest_payment(data_dir, txn_id="TXN_HOLD_BIG", amount_paise=4_500_000)
    hold_transaction("TXN_HOLD_BIG", "HDFC", reason="review", authority=_auth("HOLD"), data_dir=data_dir, now_ts=FIXED_NOW)

    # Attempt to settle ₹10,000 (total balance is ₹50,000, but available is only ₹5,000)
    _ingest_payment(data_dir, txn_id="TXN_OVER_AVAIL", amount_paise=1_000_000)
    with pytest.raises(LedgerError) as exc:
        settle_transaction("TXN_OVER_AVAIL", "HDFC", authority=_auth("SETTLE"), data_dir=data_dir, now_ts=FIXED_NOW)
    assert exc.value.code == "ERR_INSUFFICIENT_FUNDS"


def test_05_invalid_or_missing_accounts_rejected(ledger_env):
    data_dir = ledger_env
    _ingest_payment(
        data_dir,
        txn_id="TXN_NO_DST",
        src_account="HDFC0000001",
        dst_account="PYTM9999999",
        amount_paise=100_000,
    )
    with pytest.raises(LedgerError) as exc:
        settle_transaction("TXN_NO_DST", "HDFC", authority=_auth("SETTLE"), data_dir=data_dir, now_ts=FIXED_NOW)
    assert exc.value.code == "ERR_ACCOUNT_NOT_FOUND"

    _ingest_payment(
        data_dir,
        txn_id="TXN_NO_SRC",
        src_account="HDFC9999999",
        dst_account="PYTM0000001",
        amount_paise=100_000,
    )
    with pytest.raises(LedgerError) as exc2:
        settle_transaction("TXN_NO_SRC", "HDFC", authority=_auth("SETTLE"), data_dir=data_dir, now_ts=FIXED_NOW)
    assert exc2.value.code == "ERR_ACCOUNT_NOT_FOUND"


def test_06_duplicate_settlement_causes_no_extra_balance_changes(ledger_env):
    data_dir = ledger_env
    _ingest_payment(data_dir, txn_id="TXN_DUP_SETTLE", amount_paise=1_000_000)
    r1 = settle_transaction("TXN_DUP_SETTLE", "HDFC", authority=_auth("SETTLE"), data_dir=data_dir, now_ts=FIXED_NOW)
    assert r1["idempotent_replay"] is False

    src_mid = get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)
    dst_mid = get_account_balance("PYTM", "PYTM0000001", data_dir=data_dir)

    r2 = settle_transaction("TXN_DUP_SETTLE", "HDFC", authority=_auth("SETTLE"), data_dir=data_dir, now_ts=FIXED_NOW)
    assert r2["idempotent_replay"] is True
    assert r2["status"] == "SETTLED"

    assert get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir) == src_mid
    assert get_account_balance("PYTM", "PYTM0000001", data_dir=data_dir) == dst_mid


def test_07_and_08_hold_reserves_at_sender_and_receiver_gets_zero(ledger_env):
    data_dir = ledger_env
    src_before = get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)
    dst_before = get_account_balance("PYTM", "PYTM0000001", data_dir=data_dir)

    _ingest_payment(data_dir, txn_id="TXN_HOLD_01", amount_paise=1_000_000)
    res = hold_transaction(
        "TXN_HOLD_01",
        "HDFC",
        reason="suspected velocity burst",
        ttl_sec=3600,
        authority=_auth("HOLD"),
        data_dir=data_dir,
        now_ts=FIXED_NOW,
    )
    assert res["status"] == "HELD"
    assert res["reservation_bank"] == "HDFC"
    assert res["hold_expires_ts"] == FIXED_NOW + 3600
    assert res["hold_reason"] == "suspected velocity burst"

    src_after = get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)
    dst_after = get_account_balance("PYTM", "PYTM0000001", data_dir=data_dir)

    assert src_after["balance_paise"] == src_before["balance_paise"]
    assert src_after["reserved_paise"] == src_before["reserved_paise"] + 1_000_000
    assert src_after["available_paise"] == src_before["available_paise"] - 1_000_000
    assert dst_after["balance_paise"] == dst_before["balance_paise"]


def test_09_cancelling_hold_restores_available_balance_without_credit(ledger_env):
    data_dir = ledger_env
    src_before = get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)
    dst_before = get_account_balance("PYTM", "PYTM0000001", data_dir=data_dir)

    _ingest_payment(data_dir, txn_id="TXN_REL_01", amount_paise=1_000_000)
    hold_transaction("TXN_REL_01", "HDFC", reason="verify", authority=_auth("HOLD"), data_dir=data_dir, now_ts=FIXED_NOW)
    rel = release_hold("TXN_REL_01", "HDFC", reason="customer verified", authority=_auth("RELEASE_HOLD"), data_dir=data_dir, now_ts=FIXED_NOW + 30)

    assert rel["status"] == "RELEASED"
    assert rel["idempotent_replay"] is False
    assert get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir) == src_before
    assert get_account_balance("PYTM", "PYTM0000001", data_dir=data_dir) == dst_before


def test_10_settle_held_transaction_transfers_once(ledger_env):
    data_dir = ledger_env
    src_before = get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)
    dst_before = get_account_balance("PYTM", "PYTM0000001", data_dir=data_dir)

    _ingest_payment(data_dir, txn_id="TXN_SH_01", amount_paise=1_000_000)
    hold_transaction("TXN_SH_01", "HDFC", reason="pending check", authority=_auth("HOLD"), data_dir=data_dir, now_ts=FIXED_NOW)

    s1 = settle_held_transaction("TXN_SH_01", "HDFC", authority=_auth("SETTLE_HELD"), data_dir=data_dir, now_ts=FIXED_NOW + 60)
    assert s1["status"] == "SETTLED"
    assert s1["idempotent_replay"] is False

    # Repeat must be idempotent
    s2 = settle_held_transaction("TXN_SH_01", "HDFC", authority=_auth("SETTLE_HELD"), data_dir=data_dir, now_ts=FIXED_NOW + 90)
    assert s2["status"] == "SETTLED"
    assert s2["idempotent_replay"] is True

    src_after = get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)
    dst_after = get_account_balance("PYTM", "PYTM0000001", data_dir=data_dir)
    assert src_after["balance_paise"] == src_before["balance_paise"] - 1_000_000
    assert src_after["reserved_paise"] == 0
    assert dst_after["balance_paise"] == dst_before["balance_paise"] + 1_000_000


def test_11_duplicate_hold_and_release_are_idempotent(ledger_env):
    data_dir = ledger_env
    _ingest_payment(data_dir, txn_id="TXN_DUP_HR", amount_paise=1_000_000)

    h1 = hold_transaction("TXN_DUP_HR", "HDFC", reason="hold 1", authority=_auth("HOLD"), data_dir=data_dir, now_ts=FIXED_NOW)
    h2 = hold_transaction("TXN_DUP_HR", "HDFC", reason="hold 2", authority=_auth("HOLD"), data_dir=data_dir, now_ts=FIXED_NOW + 5)
    assert h1["idempotent_replay"] is False
    assert h2["idempotent_replay"] is True
    assert get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)["reserved_paise"] == 1_000_000

    r1 = release_hold("TXN_DUP_HR", "HDFC", authority=_auth("RELEASE_HOLD"), data_dir=data_dir, now_ts=FIXED_NOW + 10)
    r2 = release_hold("TXN_DUP_HR", "HDFC", authority=_auth("RELEASE_HOLD"), data_dir=data_dir, now_ts=FIXED_NOW + 15)
    assert r1["idempotent_replay"] is False
    assert r2["idempotent_replay"] is True
    assert get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)["reserved_paise"] == 0


def test_12_illegal_state_transitions_rejected(ledger_env):
    data_dir = ledger_env
    _ingest_payment(data_dir, txn_id="TXN_STATE_1", amount_paise=500_000)
    # Cannot release or settle_held before holding
    with pytest.raises(LedgerError) as e1:
        release_hold("TXN_STATE_1", "HDFC", authority=_auth("RELEASE_HOLD"), data_dir=data_dir, now_ts=FIXED_NOW)
    assert e1.value.code == "ERR_INVALID_STATE_TRANSITION"
    with pytest.raises(LedgerError) as e2:
        settle_held_transaction("TXN_STATE_1", "HDFC", authority=_auth("SETTLE_HELD"), data_dir=data_dir, now_ts=FIXED_NOW)
    assert e2.value.code == "ERR_INVALID_STATE_TRANSITION"

    # Hold it, then settle_transaction directly must fail; expired hold settle_held must fail
    hold_transaction("TXN_STATE_1", "HDFC", reason="check", ttl_sec=60, authority=_auth("HOLD"), data_dir=data_dir, now_ts=FIXED_NOW)
    with pytest.raises(LedgerError) as e3:
        settle_transaction("TXN_STATE_1", "HDFC", authority=_auth("SETTLE"), data_dir=data_dir, now_ts=FIXED_NOW + 10)
    assert e3.value.code == "ERR_INVALID_STATE_TRANSITION"
    with pytest.raises(LedgerError) as e4:
        settle_held_transaction("TXN_STATE_1", "HDFC", authority=_auth("SETTLE_HELD"), data_dir=data_dir, now_ts=FIXED_NOW + 61)
    assert e4.value.code == "ERR_HOLD_EXPIRED"

    # Release it, then hold/settle must fail
    release_hold("TXN_STATE_1", "HDFC", authority=_auth("RELEASE_HOLD"), data_dir=data_dir, now_ts=FIXED_NOW + 70)
    with pytest.raises(LedgerError) as e5:
        hold_transaction("TXN_STATE_1", "HDFC", reason="again", authority=_auth("HOLD"), data_dir=data_dir, now_ts=FIXED_NOW + 75)
    assert e5.value.code == "ERR_INVALID_STATE_TRANSITION"


def test_13_concurrent_transactions_cannot_overspend_balance(ledger_env):
    data_dir = ledger_env
    # HDFC0000001 starts with ₹50,000 (5_000_000 paise).
    # Ingest 6 distinct ₹20,000 (2_000_000 paise) transactions, then race settlement.
    txn_ids = [f"TXN_RACE_BAL_{i}" for i in range(6)]
    for tid in txn_ids:
        _ingest_payment(data_dir, txn_id=tid, amount_paise=2_000_000)

    def _run(tid):
        try:
            settle_transaction(tid, "HDFC", authority=_auth("SETTLE"), data_dir=data_dir, now_ts=FIXED_NOW)
            return "SETTLED"
        except LedgerError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(_run, txn_ids))

    assert outcomes.count("SETTLED") == 2
    assert outcomes.count("ERR_INSUFFICIENT_FUNDS") == 4
    bal = get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)
    assert bal["balance_paise"] == 1_000_000
    assert bal["available_paise"] == 1_000_000


def test_14_historical_seed_transactions_cannot_be_settled(ledger_env):
    data_dir = ledger_env
    with pytest.raises(LedgerError) as exc:
        settle_transaction("SEED_000001", "HDFC", authority=_auth("SETTLE"), data_dir=data_dir, now_ts=FIXED_NOW)
    assert exc.value.code == "ERR_HISTORICAL_TXN"

    with pytest.raises(LedgerError) as exc2:
        hold_transaction("SEED_000001", "HDFC", reason="x", authority=_auth("HOLD"), data_dir=data_dir, now_ts=FIXED_NOW)
    assert exc2.value.code == "ERR_HISTORICAL_TXN"


def test_15_and_16_database_failure_rolls_back_all_dbs_and_conserves_money(ledger_env):
    data_dir = ledger_env
    total_before = _total_system_paise(data_dir)
    src_before = get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)
    dst_before = get_account_balance("PYTM", "PYTM0000001", data_dir=data_dir)

    _ingest_payment(data_dir, txn_id="TXN_FAIL_ROLLBACK", amount_paise=1_000_000)

    # Inject a trigger on hub.db AFTER sender and receiver updates run inside the ATTACH tx
    hub_conn = get_hub_connection(data_dir=data_dir)
    try:
        hub_conn.execute(
            """
            CREATE TRIGGER fail_hub_settle_update
            BEFORE UPDATE ON tokenized_edges
            WHEN NEW.txn_id = 'TXN_FAIL_ROLLBACK' AND NEW.status = 'SETTLED'
            BEGIN
                SELECT RAISE(ABORT, 'simulated hub commit failure');
            END;
            """
        )
    finally:
        hub_conn.close()

    with pytest.raises(sqlite3.DatabaseError, match="simulated hub commit failure"):
        settle_transaction("TXN_FAIL_ROLLBACK", "HDFC", authority=_auth("SETTLE"), data_dir=data_dir, now_ts=FIXED_NOW)

    # Both sender debit and receiver credit must have rolled back completely
    assert get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir) == src_before
    assert get_account_balance("PYTM", "PYTM0000001", data_dir=data_dir) == dst_before
    assert _total_system_paise(data_dir) == total_before

    # Receiver must have no settled row and sender must still be VALIDATED_PENDING_PROCESSING
    pytm_conn = get_bank_connection("PYTM", data_dir=data_dir)
    hdfc_conn = get_bank_connection("HDFC", data_dir=data_dir)
    try:
        assert pytm_conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE txn_id = 'TXN_FAIL_ROLLBACK'"
        ).fetchone()[0] == 0
        assert hdfc_conn.execute(
            "SELECT status FROM transactions WHERE txn_id = 'TXN_FAIL_ROLLBACK'"
        ).fetchone()["status"] == "VALIDATED_PENDING_PROCESSING"
    finally:
        pytm_conn.close()
        hdfc_conn.close()


def test_17_reserved_balance_constraints_enforced(ledger_env):
    data_dir = ledger_env
    conn = get_bank_connection("HDFC", data_dir=data_dir)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE accounts SET reserved_paise = -1 WHERE account_id = 'HDFC0000001'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE accounts SET reserved_paise = balance_paise + 1 WHERE account_id = 'HDFC0000001'"
            )
    finally:
        conn.close()


def test_18_authenticated_transaction_details_cannot_be_overridden(ledger_env):
    data_dir = ledger_env
    _ingest_payment(data_dir, txn_id="TXN_TAMPER_DB", amount_paise=1_000_000)

    # Even if local transaction row is tampered in SQLite to diverge from hub edge, ledger aborts
    hdfc_conn = get_bank_connection("HDFC", data_dir=data_dir)
    try:
        hdfc_conn.execute(
            "UPDATE transactions SET amount_paise = 9999999 WHERE txn_id = 'TXN_TAMPER_DB'"
        )
    finally:
        hdfc_conn.close()

    with pytest.raises(LedgerError) as exc:
        settle_transaction("TXN_TAMPER_DB", "HDFC", authority=_auth("SETTLE"), data_dir=data_dir, now_ts=FIXED_NOW)
    assert exc.value.code == "ERR_INTEGRITY_MISMATCH"


def test_19_unauthorized_enforcement_paths_fail_closed(ledger_env):
    data_dir = ledger_env
    _ingest_payment(data_dir, txn_id="TXN_UNAUTH_01", amount_paise=500_000)

    forged = InternalLedgerAuthority(
        scope="ALL",
        issued_by="attacker",
        reason="spoofed",
        _seal=b"\x00" * 32,
    )
    ml_recommendation = {"recommended_level": "RESTRICT", "combined_risk": 0.99}

    for bad_auth in (None, "analyst_01", {"analyst_id": "analyst_01"}, ml_recommendation, forged, _auth("HOLD")):
        with pytest.raises(LedgerError) as exc:
            settle_transaction("TXN_UNAUTH_01", "HDFC", authority=bad_auth, data_dir=data_dir, now_ts=FIXED_NOW)
        assert exc.value.code == "ERR_UNAUTHORIZED"

    with pytest.raises(LedgerError) as exc_h:
        hold_transaction("TXN_UNAUTH_01", "HDFC", reason="unauth", authority="analyst_01", data_dir=data_dir)
    assert exc_h.value.code == "ERR_UNAUTHORIZED"

    # Balance must remain completely untouched
    assert get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)["balance_paise"] == 5_000_000
