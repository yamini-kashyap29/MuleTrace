"""
Tests for MuleTrace Feature A5:
FastAPI infrastructure routes, server-side analyst authorization, tamper-evident
hash-chained audit logging, controlled synthetic replay, and schema migrations.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from api.auth import ANALYST_KEYS_ENV, AnalystIdentity, authorize_ledger_action  # noqa: E402
from api.bank_service import ingest_transaction  # noqa: E402
from api.db import (  # noqa: E402
    BANK_ORDER,
    SCHEMA_VERSION,
    begin_immediate_with_retry,
    ensure_schema_migrations,
    get_connection,
    get_hub_connection,
    get_schema_version,
)
from api.ledger import (  # noqa: E402
    LedgerError,
    get_account_balance,
    hold_transaction,
    issue_internal_authority,
    release_expired_holds,
    settle_held_transaction,
    settle_transaction,
)
from api.main import app  # noqa: E402
from mulenet.audit import (  # noqa: E402
    AuditSanitizationError,
    append_audit_event,
    verify_audit_chain,
)
from mulenet.privacy import (  # noqa: E402
    BANK_AUTH_ENV_VAR,
    TOKEN_ENV_VAR,
    TXN_MSG_TYPE,
    sign_message,
)
from scripts.init_banks import initialize_banking_databases  # noqa: E402


@pytest.fixture
def api_env(monkeypatch, tmp_path):
    """Configure isolated 32-byte keys, analyst credentials, and temp DB dirs."""
    token_keys = {"v1": secrets.token_hex(32)}
    auth_keys = {b: {"k1": secrets.token_hex(32)} for b in BANK_ORDER}
    analyst_secret = secrets.token_hex(32)
    auditor_secret = secrets.token_hex(32)
    viewer_secret = secrets.token_hex(32)
    analyst_keys = {
        "analyst_01": {"role": "ANALYST", "secret": analyst_secret},
        "auditor_01": {"role": "AUDITOR", "secret": auditor_secret},
        "viewer_01": {"role": "VIEWER", "secret": viewer_secret},
    }

    monkeypatch.setenv(TOKEN_ENV_VAR, json.dumps(token_keys))
    monkeypatch.setenv(BANK_AUTH_ENV_VAR, json.dumps(auth_keys))
    monkeypatch.setenv(ANALYST_KEYS_ENV, json.dumps(analyst_keys))

    data_dir = tmp_path / "main_data"
    replay_dir = tmp_path / "replay_demo"
    initialize_banking_databases(data_dir=data_dir, use_fixture_only=True)

    app.state.data_dir = data_dir
    app.state.replay_dir = replay_dir
    client = TestClient(app)

    headers = {
        "analyst": {"Authorization": f"Bearer analyst_01:{analyst_secret}"},
        "auditor": {"Authorization": f"Bearer auditor_01:{auditor_secret}"},
        "viewer": {"Authorization": f"Bearer viewer_01:{viewer_secret}"},
    }
    yield client, data_dir, replay_dir, headers, token_keys, auth_keys

    app.state.data_dir = None
    app.state.replay_dir = None


def _signed_http_txn(
    *,
    txn_id: str = "HTTP_TXN_001",
    src_bank: str = "HDFC",
    dst_bank: str = "PYTM",
    src_account: str = "HDFC0000001",
    dst_account: str = "PYTM0000001",
    amount_paise: int = 1_000_000,
    ts: int | None = None,
    nonce: str | None = None,
    idempotency_key: str | None = None,
) -> dict:
    now_ts = int(time.time()) if ts is None else ts
    payload = {
        "txn_id": txn_id,
        "src_bank": src_bank,
        "dst_bank": dst_bank,
        "src_account": src_account,
        "dst_account": dst_account,
        "amount_paise": amount_paise,
        "currency": "INR",
        "channel": "UPI",
        "ts": now_ts,
        "nonce": nonce or f"n_{txn_id}_{secrets.token_hex(4)}",
        "idempotency_key": idempotency_key or f"idem_{txn_id}",
        "auth_key_version": "k1",
    }
    payload["mac"] = sign_message(src_bank, TXN_MSG_TYPE, payload, key_version="k1")
    return payload


def test_01_valid_authenticated_transaction_through_fastapi(api_env):
    client, _, _, _, _, _ = api_env
    payload = _signed_http_txn(txn_id="HTTP_VALID_01")
    r = client.post("/transactions/ingest", json=payload)
    assert r.status_code == 200
    body = r.json()
    assert body["txn_id"] == "HTTP_VALID_01"
    assert body["status"] == "VALIDATED_PENDING_PROCESSING"
    assert body["idempotent_replay"] is False
    assert body["amount_paise"] == 1_000_000
    assert body["src_account_token"].startswith("tok_v1_")
    assert body["dst_account_token"].startswith("tok_v1_")
    assert body["assessment"]["simulated"] is True
    assert body["assessment"]["auto_settled"] is False


def test_02_tampered_transaction_rejected(api_env):
    client, _, _, headers, _, _ = api_env
    payload = _signed_http_txn(txn_id="HTTP_TAMPER_01")
    tampered = dict(payload, amount_paise=9_000_000)

    r = client.post("/transactions/ingest", json=tampered)
    assert r.status_code == 401
    assert r.json()["detail"]["error"] == "ERR_INVALID_MAC"

    # Must record INVALID_AUTHENTICATION and NOT TRANSACTION_ACCEPTED
    audit = client.get("/audit", headers=headers["auditor"]).json()
    actions = [item["action"] for item in audit["items"] if item["target_id"] == "HTTP_TAMPER_01"]
    assert "INVALID_AUTHENTICATION" in actions
    assert "TRANSACTION_ACCEPTED" not in actions


def test_03_expired_timestamp_rejected(api_env):
    client, _, _, _, _, _ = api_env
    payload = _signed_http_txn(txn_id="HTTP_EXPIRED_01", ts=int(time.time()) - 600)
    r = client.post("/transactions/ingest", json=payload)
    assert r.status_code == 400
    assert r.json()["detail"]["error"] == "ERR_TS_SKEW"


def test_04_repeated_nonce_rejected(api_env):
    client, _, _, _, _, _ = api_env
    payload = _signed_http_txn(txn_id="HTTP_REPLAY_01", nonce="fixed_http_nonce")
    assert client.post("/transactions/ingest", json=payload).status_code == 200

    r2 = client.post("/transactions/ingest", json=payload)
    assert r2.status_code == 409
    assert r2.json()["detail"]["error"] == "ERR_REPLAY_NONCE"


def test_05_idempotent_retry_returns_accurate_current_status(api_env):
    client, data_dir, _, _, _, _ = api_env
    first = _signed_http_txn(txn_id="HTTP_IDEM_01", nonce="n_idem_1", idempotency_key="idem_http_1")
    r1 = client.post("/transactions/ingest", json=first)
    assert r1.status_code == 200
    assert r1.json()["status"] == "VALIDATED_PENDING_PROCESSING"

    # Place an authorized hold on HTTP_IDEM_01, then send an idempotent retry with a fresh nonce
    hold_transaction(
        "HTTP_IDEM_01",
        "HDFC",
        reason="review",
        authority=issue_internal_authority("HOLD", "test"),
        data_dir=data_dir,
    )
    retry = _signed_http_txn(txn_id="HTTP_IDEM_01", nonce="n_idem_2", idempotency_key="idem_http_1")
    r2 = client.post("/transactions/ingest", json=retry)
    assert r2.status_code == 200
    assert r2.json()["idempotent_replay"] is True
    assert r2.json()["status"] == "HELD"


def test_06_invalid_credentials_rejected(api_env):
    client, _, _, _, _, _ = api_env
    assert client.get("/audit").status_code == 401
    assert client.get("/audit", headers={"Authorization": "Bearer analyst_01:" + ("f" * 64)}).status_code == 401
    assert client.get("/banks/HDFC/status", headers={"Authorization": "Basic abc"}).status_code == 401


def test_07_unauthorized_analyst_actions_rejected(api_env):
    client, _, _, headers, _, _ = api_env
    # VIEWER role cannot view audit, bank status, or start/reset replay
    assert client.get("/audit", headers=headers["viewer"]).status_code == 403
    assert client.get("/banks/HDFC/status", headers=headers["viewer"]).status_code == 403
    assert client.post("/replay/start", json={"mode": "step"}, headers=headers["viewer"]).status_code == 403
    # AUDITOR role cannot trigger replay mutations
    assert client.post("/replay/start", json={"mode": "step"}, headers=headers["auditor"]).status_code == 403


def test_08_client_supplied_analyst_identity_cannot_grant_authorization(api_env):
    client, _, replay_dir, headers, _, _ = api_env
    # Unauthenticated or viewer request claiming analyst_id="admin_01" in JSON body still fails
    r_unauth = client.post("/replay/start", json={"mode": "step", "analyst_id": "admin_01"})
    assert r_unauth.status_code == 401
    r_viewer = client.post("/replay/start", json={"mode": "step", "analyst_id": "admin_01"}, headers=headers["viewer"])
    assert r_viewer.status_code == 403

    # Authenticated analyst_01 claiming actor_id="admin_01" in body still logs verified "analyst_01"
    r_ok = client.post("/replay/start", json={"mode": "step", "actor_id": "admin_01", "analyst_id": "admin_01"}, headers=headers["analyst"])
    assert r_ok.status_code == 200
    hub = get_hub_connection(replay_dir)
    try:
        row = hub.execute("SELECT actor_id FROM audit_logs WHERE action = 'REPLAY_EXECUTED' ORDER BY seq DESC LIMIT 1").fetchone()
        assert row["actor_id"] == "analyst_01"
    finally:
        hub.close()


def test_09_audit_chain_verification_succeeds(api_env):
    client, _, _, headers, _, _ = api_env
    client.post("/transactions/ingest", json=_signed_http_txn(txn_id="HTTP_AUD_01"))
    client.post("/transactions/ingest", json=_signed_http_txn(txn_id="HTTP_AUD_02"))

    r = client.get("/audit?verify_chain=true", headers=headers["auditor"])
    assert r.status_code == 200
    data = r.json()
    assert data["chain_valid"] is True
    assert data["checked_count"] >= 2
    assert data["first_invalid_seq"] is None


def test_10_modified_audit_row_is_detected(api_env):
    client, data_dir, _, headers, _, _ = api_env
    client.post("/transactions/ingest", json=_signed_http_txn(txn_id="HTTP_MOD_01"))
    client.post("/transactions/ingest", json=_signed_http_txn(txn_id="HTTP_MOD_02"))

    hub = get_hub_connection(data_dir)
    try:
        hub.execute("UPDATE audit_logs SET details_json = '{\"tampered\":true}' WHERE seq = 1")
    finally:
        hub.close()

    r = client.get("/audit?verify_chain=true", headers=headers["auditor"])
    assert r.status_code == 200
    data = r.json()
    assert data["chain_valid"] is False
    assert data["first_invalid_seq"] == 1


def test_11_failed_financial_operation_does_not_produce_success_audit_entry(api_env):
    client, data_dir, _, headers, _, _ = api_env
    payload = _signed_http_txn(txn_id="HTTP_FAIL_SETTLE")
    assert client.post("/transactions/ingest", json=payload).status_code == 200

    hub = get_hub_connection(data_dir)
    try:
        hub.execute(
            """
            CREATE TRIGGER abort_settle_audit
            BEFORE UPDATE ON tokenized_edges
            WHEN NEW.txn_id = 'HTTP_FAIL_SETTLE' AND NEW.status = 'SETTLED'
            BEGIN
                SELECT RAISE(ABORT, 'forced settle failure');
            END;
            """
        )
    finally:
        hub.close()

    auth = authorize_ledger_action(AnalystIdentity("analyst_01", "ANALYST"), "SETTLE", "test")
    with pytest.raises(sqlite3.DatabaseError, match="forced settle failure"):
        settle_transaction("HTTP_FAIL_SETTLE", "HDFC", authority=auth, data_dir=data_dir)

    audit = client.get("/audit", headers=headers["auditor"]).json()
    settled_entries = [
        it for it in audit["items"]
        if it["target_id"] == "HTTP_FAIL_SETTLE" and it["action"] == "TRANSACTION_SETTLED"
    ]
    assert settled_entries == []
    assert audit["chain_valid"] is True


def test_12_concurrent_audit_writes_preserve_chain_integrity(api_env):
    _, data_dir, _, _, _, _ = api_env

    def _write_one(idx: int) -> None:
        conn = get_hub_connection(data_dir)
        try:
            begin_immediate_with_retry(conn)
            append_audit_event(
                conn,
                actor_type="SYSTEM",
                actor_id="worker",
                action="CONCURRENT_EVENT",
                target_type="TRANSACTION",
                target_id=f"T_CONC_{idx}",
                details={"worker": idx},
            )
            conn.execute("COMMIT")
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_write_one, range(16)))

    hub = get_hub_connection(data_dir)
    try:
        res = verify_audit_chain(hub)
        assert res["chain_valid"] is True
        assert res["checked_count"] == 16
    finally:
        hub.close()


def test_13_no_prohibited_raw_data_or_secrets_in_shared_responses(api_env):
    client, data_dir, _, headers, token_keys, auth_keys = api_env
    payload = _signed_http_txn(txn_id="HTTP_PII_CHECK")
    r_ing = client.post("/transactions/ingest", json=payload)
    r_stat = client.get("/banks/HDFC/status", headers=headers["auditor"])
    r_aud = client.get("/audit", headers=headers["auditor"])

    combined_text = r_ing.text + r_stat.text + r_aud.text
    assert "HDFC0000001" not in combined_text
    assert "PYTM0000001" not in combined_text
    assert token_keys["v1"] not in combined_text
    assert auth_keys["HDFC"]["k1"] not in combined_text

    # Audit logger directly rejects prohibited PII/secret keys
    hub = get_hub_connection(data_dir)
    try:
        begin_immediate_with_retry(hub)
        with pytest.raises(AuditSanitizationError):
            append_audit_event(
                hub,
                actor_type="BANK",
                actor_id="HDFC",
                action="TEST",
                target_type="TRANSACTION",
                target_id="T1",
                details={"account_id": "HDFC0000001"},
            )
        hub.execute("ROLLBACK")
    finally:
        hub.close()


def test_14_and_15_replay_step_processes_one_and_reset_is_isolated(api_env):
    client, data_dir, _, headers, _, _ = api_env
    # Put a real transaction in main data_dir first to verify reset isolation
    assert client.post("/transactions/ingest", json=_signed_http_txn(txn_id="MAIN_STAY_01")).status_code == 200

    step1 = client.post("/replay/start", json={"mode": "step"}, headers=headers["analyst"])
    assert step1.status_code == 200
    d1 = step1.json()
    assert d1["synthetic_demo"] is True
    assert d1["current_step"] == 1
    assert d1["remaining_events"] == 4
    assert len(d1["events_processed"]) == 1
    assert "mac" not in json.dumps(d1)

    step2 = client.post("/replay/start", json={"mode": "step"}, headers=headers["analyst"])
    assert step2.status_code == 200
    assert step2.json()["current_step"] == 2
    assert step2.json()["remaining_events"] == 3

    rst = client.post("/replay/reset", json={}, headers=headers["analyst"])
    assert rst.status_code == 200
    assert rst.json()["reset"] is True
    assert rst.json()["current_step"] == 0
    assert rst.json()["remaining_events"] == 5

    # Main data_dir transaction must remain completely intact after replay reset
    r_stat = client.get("/banks/HDFC/status", headers=headers["auditor"]).json()
    assert r_stat["status_counts"].get("VALIDATED_PENDING_PROCESSING", 0) == 1


def test_16_and_17_historical_seeds_and_expired_hold_handling(api_env):
    _, data_dir, _, _, _, _ = api_env
    # Historical seed cannot be settled
    with pytest.raises(LedgerError) as exc:
        settle_transaction("SEED_000001", "HDFC", authority=issue_internal_authority("SETTLE", "test"), data_dir=data_dir)
    assert exc.value.code == "ERR_HISTORICAL_TXN"

    # Expired hold cannot be settled, but controlled release restores available balance
    now = int(time.time())
    ingest_transaction(_signed_http_txn(txn_id="TXN_EXP_HOLD", ts=now), data_dir=data_dir, now_ts=now)
    hold_transaction(
        "TXN_EXP_HOLD",
        "HDFC",
        reason="short hold",
        ttl_sec=10,
        authority=issue_internal_authority("HOLD", "test"),
        data_dir=data_dir,
        now_ts=now,
    )
    assert get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)["reserved_paise"] == 1_000_000

    with pytest.raises(LedgerError) as exc2:
        settle_held_transaction(
            "TXN_EXP_HOLD",
            "HDFC",
            authority=issue_internal_authority("SETTLE_HELD", "test"),
            data_dir=data_dir,
            now_ts=now + 20,
        )
    assert exc2.value.code == "ERR_HOLD_EXPIRED"

    released = release_expired_holds(
        "HDFC",
        authority=issue_internal_authority("RELEASE_HOLD", "sweep"),
        data_dir=data_dir,
        now_ts=now + 20,
    )
    assert len(released) == 1
    assert released[0]["txn_id"] == "TXN_EXP_HOLD"
    assert released[0]["status"] == "RELEASED"
    assert get_account_balance("HDFC", "HDFC0000001", data_dir=data_dir)["reserved_paise"] == 0


def test_18_and_19_existing_endpoints_and_root_vs_api_prefix_compatibility(api_env):
    client, _, _, headers, _, _ = api_env
    for prefix in ("", "/api"):
        assert client.get(f"{prefix}/health").status_code == 200
        assert client.get(f"{prefix}/overview").status_code == 200
        al = client.get(f"{prefix}/alerts?limit=1")
        assert al.status_code == 200
        acct_id = al.json()["items"][0]["account_id"]
        assert client.get(f"{prefix}/rings").status_code == 200
        assert client.get(f"{prefix}/accounts/{acct_id}").status_code == 200
        assert client.get(f"{prefix}/accounts/{acct_id}/network").status_code == 200
        assert client.get(f"{prefix}/accounts/{acct_id}/note").status_code == 200

        # New Track A routes also mounted under both root and /api
        p = _signed_http_txn(txn_id=f"TXN_PFX_{prefix or 'root'}")
        assert client.post(f"{prefix}/transactions/ingest", json=p).status_code == 200
        assert client.get(f"{prefix}/banks/HDFC/status", headers=headers["auditor"]).status_code == 200
        assert client.get(f"{prefix}/audit", headers=headers["auditor"]).status_code == 200


def test_20_safe_schema_migration_preserves_existing_a2_a3_data(tmp_path):
    old_bank = tmp_path / "old_bank.db"
    conn = get_connection(old_bank)
    try:
        # Simulate an older A2+A3 schema lacking hold_reason/hold_expires_ts/settled_ts/schema_meta
        conn.executescript(
            """
            CREATE TABLE accounts (
                account_id TEXT PRIMARY KEY,
                bank_id TEXT NOT NULL,
                balance_paise INTEGER NOT NULL,
                reserved_paise INTEGER NOT NULL DEFAULT 0,
                restriction_status TEXT NOT NULL DEFAULT 'ACTIVE',
                account_token TEXT UNIQUE NOT NULL,
                token_version TEXT NOT NULL DEFAULT 'v1',
                is_synthetic_balance INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE transactions (
                txn_id TEXT PRIMARY KEY,
                src_bank TEXT NOT NULL,
                dst_bank TEXT NOT NULL,
                src_account TEXT NOT NULL,
                dst_account TEXT NOT NULL,
                amount_paise INTEGER NOT NULL,
                currency TEXT NOT NULL,
                channel TEXT NOT NULL,
                timestamp INTEGER NOT NULL,
                status TEXT NOT NULL
            );
            INSERT INTO accounts VALUES ('HDFC0000001', 'HDFC', 5000000, 0, 'ACTIVE', 'tok_v1_abc', 'v1', 1);
            INSERT INTO transactions VALUES ('OLD_1', 'HDFC', 'PYTM', 'HDFC0000001', 'tok_v1_xyz', 100000, 'INR', 'UPI', 1735693200, 'HISTORICAL_SEED');
            """
        )
        assert get_schema_version(conn) is None
        ver = ensure_schema_migrations(conn, "bank")
        assert ver == SCHEMA_VERSION
        assert get_schema_version(conn) == SCHEMA_VERSION
        # Existing rows preserved intact
        assert conn.execute("SELECT COUNT(*) FROM transactions WHERE txn_id = 'OLD_1'").fetchone()[0] == 1
        cols = {r[1] for r in conn.execute("PRAGMA table_info(transactions)")}
        assert {"hold_reason", "hold_expires_ts", "settled_ts"} <= cols
    finally:
        conn.close()
