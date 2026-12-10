"""
Tests for MuleTrace Feature A2 + A3:
SQLite banking infrastructure, replay protection, and transaction idempotency.

Covers all 20 required security, isolation, concurrency, rollback, and
integer-paise invariants using temporary SQLite databases, isolated 32-byte
hex keys, and deterministic injected timestamps.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from api.bank_service import (  # noqa: E402
    PENDING_STATUS,
    TransactionRejectedError,
    compute_business_payload_hash,
    ingest_transaction,
)
from api.db import (  # noqa: E402
    BANK_ORDER,
    get_bank_connection,
    get_hub_connection,
    resolve_db_paths,
)
from mulenet.privacy import (  # noqa: E402
    BANK_AUTH_ENV_VAR,
    TOKEN_ENV_VAR,
    TXN_MSG_TYPE,
    sign_message,
)
from scripts.init_banks import (  # noqa: E402
    SYNTHETIC_OPENING_BALANCE_PAISE,
    initialize_banking_databases,
    inr_to_paise,
)

FIXED_NOW = 1765400000


@pytest.fixture
def banking_env(monkeypatch, tmp_path):
    """Set isolated 32-byte keys and initialize temporary bank + hub DBs."""
    token_keys = {"v1": secrets.token_hex(32)}
    auth_keys = {b: {"k1": secrets.token_hex(32)} for b in BANK_ORDER}
    monkeypatch.setenv(TOKEN_ENV_VAR, json.dumps(token_keys))
    monkeypatch.setenv(BANK_AUTH_ENV_VAR, json.dumps(auth_keys))

    data_dir = tmp_path / "muletrace_data"
    initialize_banking_databases(data_dir=data_dir, use_fixture_only=True)
    return data_dir, token_keys, auth_keys


def _signed_txn(
    *,
    txn_id: str = "LIVE_20261211_0001",
    src_bank: str = "HDFC",
    dst_bank: str = "PYTM",
    src_account: str = "HDFC0000001",
    dst_account: str = "PYTM0000001",
    amount_paise: int = 1_000_000,  # ₹10,000.00
    currency: str = "INR",
    channel: str = "UPI",
    ts: int = FIXED_NOW,
    nonce: str = "nonce_0001",
    idempotency_key: str = "idem_0001",
    sign_with_bank: str | None = None,
    key_version: str = "k1",
) -> dict:
    payload = {
        "txn_id": txn_id,
        "src_bank": src_bank,
        "dst_bank": dst_bank,
        "src_account": src_account,
        "dst_account": dst_account,
        "amount_paise": amount_paise,
        "currency": currency,
        "channel": channel,
        "ts": ts,
        "nonce": nonce,
        "idempotency_key": idempotency_key,
        "auth_key_version": key_version,
    }
    signer = sign_with_bank or src_bank
    payload["mac"] = sign_message(signer, TXN_MSG_TYPE, payload, key_version=key_version)
    return payload


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {r[0] for r in rows}


def test_01_all_required_databases_and_tables_created(banking_env):
    data_dir, _, _ = banking_env
    paths = resolve_db_paths(data_dir)
    assert paths.hub_db.exists()
    for bank in BANK_ORDER:
        assert paths.bank_dbs[bank].exists()
        conn = get_bank_connection(bank, data_dir=data_dir)
        try:
            assert {"accounts", "transactions", "seen_nonces", "idempotency_records"} <= _table_names(conn)
        finally:
            conn.close()

    hub_conn = get_hub_connection(data_dir=data_dir)
    try:
        assert {"risk_signals", "tokenized_edges", "seen_nonces"} <= _table_names(hub_conn)
    finally:
        hub_conn.close()


def test_02_bank_records_remain_logically_separated(banking_env):
    data_dir, _, _ = banking_env
    for bank in BANK_ORDER:
        conn = get_bank_connection(bank, data_dir=data_dir)
        try:
            other_banks = conn.execute(
                "SELECT COUNT(*) FROM accounts WHERE bank_id != ?", (bank,)
            ).fetchone()[0]
            own_banks = conn.execute(
                "SELECT COUNT(*) FROM accounts WHERE bank_id = ?", (bank,)
            ).fetchone()[0]
            assert other_banks == 0
            assert own_banks > 0

            # Cross-bank transactions in bank DB must not contain raw counterparty IDs
            cross_dsts = conn.execute(
                "SELECT dst_account FROM transactions WHERE dst_bank != ?", (bank,)
            ).fetchall()
            for row in cross_dsts:
                assert row[0].startswith("tok_v1_")
        finally:
            conn.close()


def test_03_hub_schema_and_data_contain_no_raw_customer_ids(banking_env):
    data_dir, _, _ = banking_env
    hub_conn = get_hub_connection(data_dir=data_dir)
    try:
        cols_edges = {r[1] for r in hub_conn.execute("PRAGMA table_info(tokenized_edges)")}
        cols_sig = {r[1] for r in hub_conn.execute("PRAGMA table_info(risk_signals)")}
        for forbidden in ("account_id", "src_account", "dst_account", "kyc_score", "balance_paise", "customer_statement"):
            assert forbidden not in cols_edges
            assert forbidden not in cols_sig

        edges = hub_conn.execute("SELECT src_token, dst_token FROM tokenized_edges").fetchall()
        assert len(edges) > 0
        raw_id_pattern = re.compile(r"(HDFC|ICIC|PYTM|SBIN)\d{4,}")
        for r in edges:
            assert r["src_token"].startswith("tok_v1_")
            assert r["dst_token"].startswith("tok_v1_")
            assert not raw_id_pattern.search(r["src_token"])
            assert not raw_id_pattern.search(r["dst_token"])
    finally:
        hub_conn.close()


def test_04_database_initialization_is_repeatable(banking_env):
    data_dir, _, _ = banking_env
    conn = get_bank_connection("HDFC", data_dir=data_dir)
    try:
        before_acc = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        before_tx = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
    finally:
        conn.close()

    res2 = initialize_banking_databases(data_dir=data_dir, use_fixture_only=True)
    assert res2["accounts_inserted"]["HDFC"] == 0
    assert res2["historical_txns_inserted"]["HDFC"] == 0
    assert res2["hub_edges_inserted"] == 0

    conn = get_bank_connection("HDFC", data_dir=data_dir)
    try:
        after_acc = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        after_tx = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
        assert after_acc == before_acc
        assert after_tx == before_tx
    finally:
        conn.close()


def test_05_monetary_fields_use_integer_paise(banking_env, tmp_path):
    data_dir, _, _ = banking_env
    assert inr_to_paise("10000.00") == 1_000_000
    assert inr_to_paise("19.99") == 1999
    assert isinstance(inr_to_paise(123.45), int)

    # Verify DB stores exact integer paise and historical seeds are NOT marked SETTLED
    conn = get_bank_connection("HDFC", data_dir=data_dir)
    try:
        acc_row = conn.execute("SELECT balance_paise, reserved_paise, is_synthetic_balance FROM accounts LIMIT 1").fetchone()
        assert isinstance(acc_row["balance_paise"], int)
        assert isinstance(acc_row["reserved_paise"], int)
        assert acc_row["is_synthetic_balance"] == 1

        tx_row = conn.execute("SELECT amount_paise, status FROM transactions LIMIT 1").fetchone()
        assert isinstance(tx_row["amount_paise"], int)
        assert tx_row["status"] == "HISTORICAL_SEED"
    finally:
        conn.close()


def test_06_authentic_fresh_transaction_accepted_once(banking_env):
    data_dir, _, _ = banking_env
    event = _signed_txn()
    res = ingest_transaction(event, data_dir=data_dir, now_ts=FIXED_NOW)
    assert res["txn_id"] == "LIVE_20261211_0001"
    assert res["status"] == PENDING_STATUS
    assert res["idempotent_replay"] is False
    assert res["amount_paise"] == 1_000_000
    assert res["src_account_token"].startswith("tok_v1_")
    assert res["dst_account_token"].startswith("tok_v1_")
    assert "HDFC0000001" not in json.dumps(res)
    assert "PYTM0000001" not in json.dumps(res)


def test_07_tampered_mac_rejected(banking_env):
    data_dir, _, _ = banking_env
    event = _signed_txn()
    tampered = dict(event, amount_paise=9_000_000)
    with pytest.raises(TransactionRejectedError) as exc:
        ingest_transaction(tampered, data_dir=data_dir, now_ts=FIXED_NOW)
    assert exc.value.code == "ERR_INVALID_MAC"
    assert exc.value.status_code == 401


def test_08_wrong_bank_authentication_rejected(banking_env):
    data_dir, _, auth_keys = banking_env
    event = _signed_txn(src_bank="HDFC")
    # Forge MAC with ICIC key while claiming HDFC
    import hashlib
    import hmac
    from mulenet.privacy import canonicalize_message

    canonical = canonicalize_message("HDFC", TXN_MSG_TYPE, event, "k1")
    forged_mac = hmac.new(bytes.fromhex(auth_keys["ICIC"]["k1"]), canonical, hashlib.sha256).hexdigest()
    forged_event = dict(event, mac=forged_mac)

    with pytest.raises(TransactionRejectedError) as exc:
        ingest_transaction(forged_event, data_dir=data_dir, now_ts=FIXED_NOW)
    assert exc.value.code == "ERR_INVALID_MAC"


def test_09_expired_timestamp_rejected(banking_env):
    data_dir, _, _ = banking_env
    event = _signed_txn(ts=FIXED_NOW - 301)
    with pytest.raises(TransactionRejectedError) as exc:
        ingest_transaction(event, data_dir=data_dir, now_ts=FIXED_NOW, max_skew_sec=300)
    assert exc.value.code == "ERR_TS_SKEW"


def test_10_excessively_future_timestamp_rejected(banking_env):
    data_dir, _, _ = banking_env
    event = _signed_txn(ts=FIXED_NOW + 301)
    with pytest.raises(TransactionRejectedError) as exc:
        ingest_transaction(event, data_dir=data_dir, now_ts=FIXED_NOW, max_skew_sec=300)
    assert exc.value.code == "ERR_TS_SKEW"


def test_11_reused_nonce_rejected(banking_env):
    data_dir, _, _ = banking_env
    event = _signed_txn(nonce="nonce_same")
    ingest_transaction(event, data_dir=data_dir, now_ts=FIXED_NOW)

    with pytest.raises(TransactionRejectedError) as exc:
        ingest_transaction(event, data_dir=data_dir, now_ts=FIXED_NOW + 5)
    assert exc.value.code == "ERR_REPLAY_NONCE"
    assert exc.value.status_code == 409


def test_12_fresh_nonce_with_unchanged_idempotency_key_returns_cached_response(banking_env):
    data_dir, _, _ = banking_env
    first = _signed_txn(nonce="nonce_first", idempotency_key="idem_shared")
    res1 = ingest_transaction(first, data_dir=data_dir, now_ts=FIXED_NOW)
    assert res1["idempotent_replay"] is False

    retry = _signed_txn(nonce="nonce_retry_fresh", ts=FIXED_NOW + 10, idempotency_key="idem_shared")
    res2 = ingest_transaction(retry, data_dir=data_dir, now_ts=FIXED_NOW + 10)
    assert res2["idempotent_replay"] is True
    assert res2["txn_id"] == res1["txn_id"]
    assert res2["amount_paise"] == res1["amount_paise"]

    # Confirm only 1 live transaction exists in DB
    conn = get_bank_connection("HDFC", data_dir=data_dir)
    try:
        cnt = conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE txn_id = ?", ("LIVE_20261211_0001",)
        ).fetchone()[0]
        assert cnt == 1
    finally:
        conn.close()


def test_13_modified_amount_with_reused_idempotency_key_rejected(banking_env):
    data_dir, _, _ = banking_env
    first = _signed_txn(nonce="nonce_a", idempotency_key="idem_conflict", amount_paise=1_000_000)
    ingest_transaction(first, data_dir=data_dir, now_ts=FIXED_NOW)

    modified = _signed_txn(
        nonce="nonce_b",
        idempotency_key="idem_conflict",
        amount_paise=2_500_000,
    )
    with pytest.raises(TransactionRejectedError) as exc:
        ingest_transaction(modified, data_dir=data_dir, now_ts=FIXED_NOW + 1)
    assert exc.value.code == "ERR_IDEMPOTENCY_MISMATCH"
    assert exc.value.status_code == 409


def test_14_duplicate_txn_id_with_new_idempotency_key_rejected(banking_env):
    data_dir, _, _ = banking_env
    first = _signed_txn(txn_id="TXN_DUP_001", nonce="n_1", idempotency_key="idem_1")
    ingest_transaction(first, data_dir=data_dir, now_ts=FIXED_NOW)

    second = _signed_txn(txn_id="TXN_DUP_001", nonce="n_2", idempotency_key="idem_2")
    with pytest.raises(TransactionRejectedError) as exc:
        ingest_transaction(second, data_dir=data_dir, now_ts=FIXED_NOW + 1)
    assert exc.value.code == "ERR_DUPLICATE_TXN_ID"
    assert exc.value.status_code == 409


@pytest.mark.parametrize(
    "overrides,expected_code",
    [
        ({"amount_paise": 0}, "ERR_INVALID_AMOUNT"),
        ({"amount_paise": -500}, "ERR_INVALID_AMOUNT"),
        ({"amount_paise": 100.5}, "ERR_INVALID_AMOUNT"),
        ({"amount_paise": True}, "ERR_INVALID_AMOUNT"),
        ({"amount_paise": "1000"}, "ERR_INVALID_AMOUNT"),
        ({"currency": "USD"}, "ERR_INVALID_CURRENCY"),
        ({"currency": "EUR"}, "ERR_INVALID_CURRENCY"),
    ],
)
def test_15_invalid_amounts_and_currency_rejected(banking_env, overrides, expected_code):
    data_dir, _, _ = banking_env
    bad = _signed_txn(nonce="n_valid", idempotency_key="i_valid")
    bad.update(overrides)
    with pytest.raises(TransactionRejectedError) as exc:
        ingest_transaction(bad, data_dir=data_dir, now_ts=FIXED_NOW)
    assert exc.value.code == expected_code


def test_16_concurrent_duplicate_submissions_accept_only_once(banking_env):
    data_dir, _, _ = banking_env

    # Case A: identical nonce & idempotency key raced across 8 threads
    event = _signed_txn(txn_id="TXN_RACE_01", nonce="race_nonce_01", idempotency_key="race_idem_01")

    def _call(ev):
        try:
            return ("ok", ingest_transaction(ev, data_dir=data_dir, now_ts=FIXED_NOW))
        except TransactionRejectedError as exc:
            return ("err", exc.code)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_call, [dict(event) for _ in range(8)]))

    oks = [r for kind, r in results if kind == "ok"]
    errs = [r for kind, r in results if kind == "err"]
    assert len(oks) == 1
    assert len(errs) == 7
    assert all(code == "ERR_REPLAY_NONCE" for code in errs)

    # Case B: distinct nonces, same txn_id & distinct idempotency keys raced across 6 threads
    race_events = [
        _signed_txn(
            txn_id="TXN_RACE_02",
            nonce=f"race_n2_{i}",
            idempotency_key=f"race_i2_{i}",
        )
        for i in range(6)
    ]
    with ThreadPoolExecutor(max_workers=6) as pool:
        results_b = list(pool.map(_call, race_events))

    oks_b = [r for kind, r in results_b if kind == "ok"]
    errs_b = [r for kind, r in results_b if kind == "err"]
    assert len(oks_b) == 1
    assert len(errs_b) == 5
    assert all(code == "ERR_DUPLICATE_TXN_ID" for code in errs_b)


def test_17_failed_database_operation_rolls_back_partial_writes(banking_env):
    data_dir, _, _ = banking_env
    # Add a failing trigger on hub.db:tokenized_edges to force mid-transaction failure
    hub_conn = get_hub_connection(data_dir=data_dir)
    try:
        hub_conn.execute(
            """
            CREATE TRIGGER fail_hub_edge_insert
            BEFORE INSERT ON tokenized_edges
            WHEN NEW.txn_id = 'TXN_ROLLBACK_01'
            BEGIN
                SELECT RAISE(ABORT, 'simulated hub write failure');
            END;
            """
        )
    finally:
        hub_conn.close()

    event = _signed_txn(
        txn_id="TXN_ROLLBACK_01",
        nonce="nonce_rollback_01",
        idempotency_key="idem_rollback_01",
    )
    with pytest.raises(sqlite3.DatabaseError, match="simulated hub write failure"):
        ingest_transaction(event, data_dir=data_dir, now_ts=FIXED_NOW)

    # Bank DB must have rolled back seen_nonces, transactions, and idempotency_records
    bank_conn = get_bank_connection("HDFC", data_dir=data_dir)
    try:
        assert bank_conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE txn_id = 'TXN_ROLLBACK_01'"
        ).fetchone()[0] == 0
        assert bank_conn.execute(
            "SELECT COUNT(*) FROM seen_nonces WHERE nonce = 'nonce_rollback_01'"
        ).fetchone()[0] == 0
        assert bank_conn.execute(
            "SELECT COUNT(*) FROM idempotency_records WHERE idempotency_key = 'idem_rollback_01'"
        ).fetchone()[0] == 0
    finally:
        bank_conn.close()

    # Hub DB must also have rolled back seen_nonces
    hub_conn = get_hub_connection(data_dir=data_dir)
    try:
        assert hub_conn.execute(
            "SELECT COUNT(*) FROM seen_nonces WHERE nonce = 'nonce_rollback_01'"
        ).fetchone()[0] == 0
        assert hub_conn.execute(
            "SELECT COUNT(*) FROM tokenized_edges WHERE txn_id = 'TXN_ROLLBACK_01'"
        ).fetchone()[0] == 0
    finally:
        hub_conn.close()


def test_18_authentication_failure_causes_no_db_or_balance_changes(banking_env):
    data_dir, _, _ = banking_env
    conn = get_bank_connection("HDFC", data_dir=data_dir)
    try:
        before_tx = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
        before_nonces = conn.execute("SELECT COUNT(*) FROM seen_nonces").fetchone()[0]
        before_bal = conn.execute(
            "SELECT balance_paise FROM accounts WHERE account_id = 'HDFC0000001'"
        ).fetchone()[0]
    finally:
        conn.close()

    bad = _signed_txn(txn_id="TXN_AUTH_FAIL", nonce="n_auth_fail")
    bad["mac"] = "0" * 64
    with pytest.raises(TransactionRejectedError) as exc:
        ingest_transaction(bad, data_dir=data_dir, now_ts=FIXED_NOW)
    assert exc.value.code == "ERR_INVALID_MAC"

    conn = get_bank_connection("HDFC", data_dir=data_dir)
    try:
        assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == before_tx
        assert conn.execute("SELECT COUNT(*) FROM seen_nonces").fetchone()[0] == before_nonces
        assert (
            conn.execute(
                "SELECT balance_paise FROM accounts WHERE account_id = 'HDFC0000001'"
            ).fetchone()[0]
            == before_bal
        )
    finally:
        conn.close()


def test_19_no_debit_or_credit_occurs_before_feature_a4(banking_env):
    data_dir, _, _ = banking_env
    src_conn = get_bank_connection("HDFC", data_dir=data_dir)
    dst_conn = get_bank_connection("PYTM", data_dir=data_dir)
    try:
        src_before = src_conn.execute(
            "SELECT balance_paise, reserved_paise FROM accounts WHERE account_id = 'HDFC0000001'"
        ).fetchone()
        dst_before = dst_conn.execute(
            "SELECT balance_paise, reserved_paise FROM accounts WHERE account_id = 'PYTM0000001'"
        ).fetchone()
    finally:
        src_conn.close()
        dst_conn.close()

    res = ingest_transaction(_signed_txn(txn_id="TXN_NO_SETTLE"), data_dir=data_dir, now_ts=FIXED_NOW)
    assert res["status"] == "VALIDATED_PENDING_PROCESSING"

    src_conn = get_bank_connection("HDFC", data_dir=data_dir)
    dst_conn = get_bank_connection("PYTM", data_dir=data_dir)
    try:
        src_after = src_conn.execute(
            "SELECT balance_paise, reserved_paise FROM accounts WHERE account_id = 'HDFC0000001'"
        ).fetchone()
        dst_after = dst_conn.execute(
            "SELECT balance_paise, reserved_paise FROM accounts WHERE account_id = 'PYTM0000001'"
        ).fetchone()
        assert tuple(src_after) == tuple(src_before)
        assert tuple(dst_after) == tuple(dst_before)
        assert src_after["balance_paise"] == SYNTHETIC_OPENING_BALANCE_PAISE["personal"]
    finally:
        src_conn.close()
        dst_conn.close()


def test_20_hub_transaction_edges_use_pseudonymous_identifiers(banking_env):
    data_dir, _, _ = banking_env
    res = ingest_transaction(_signed_txn(txn_id="TXN_HUB_PSEUDO"), data_dir=data_dir, now_ts=FIXED_NOW)

    hub_conn = get_hub_connection(data_dir=data_dir)
    try:
        row = hub_conn.execute(
            "SELECT * FROM tokenized_edges WHERE txn_id = 'TXN_HUB_PSEUDO'"
        ).fetchone()
        assert row is not None
        assert row["src_token"] == res["src_account_token"]
        assert row["dst_token"] == res["dst_account_token"]
        assert "HDFC0000001" not in dict(row).values()
        assert "PYTM0000001" not in dict(row).values()
        assert row["status"] == "VALIDATED_PENDING_PROCESSING"
    finally:
        hub_conn.close()


def test_replay_mode_cannot_bypass_security_and_transport_excluded_from_hash(banking_env):
    data_dir, _, _ = banking_env
    ev1 = _signed_txn(nonce="n_x", ts=FIXED_NOW)
    ev2 = _signed_txn(nonce="n_y", ts=FIXED_NOW + 25)
    assert compute_business_payload_hash(ev1) == compute_business_payload_hash(ev2)

    with pytest.raises(TransactionRejectedError) as exc:
        ingest_transaction(ev1, replay_mode=True, data_dir=data_dir, now_ts=FIXED_NOW)
    assert exc.value.code == "ERR_REPLAY_MODE_UNSUPPORTED"


def test_databases_use_delete_journal_and_full_sync_for_attach_atomicity(banking_env):
    data_dir, _, _ = banking_env
    for bank in BANK_ORDER:
        conn = get_bank_connection(bank, data_dir=data_dir)
        try:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            sync = conn.execute("PRAGMA synchronous;").fetchone()[0]
            assert str(mode).lower() == "delete"
            assert int(sync) == 2  # FULL
        finally:
            conn.close()

    hub_conn = get_hub_connection(data_dir=data_dir)
    try:
        mode = hub_conn.execute("PRAGMA journal_mode;").fetchone()[0]
        sync = hub_conn.execute("PRAGMA synchronous;").fetchone()[0]
        assert str(mode).lower() == "delete"
        assert int(sync) == 2  # FULL
    finally:
        hub_conn.close()
