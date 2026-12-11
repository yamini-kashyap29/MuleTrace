"""FastAPI authorization, privacy, and case-enforcement integration tests."""

from __future__ import annotations

import json
import secrets
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from api.auth import ANALYST_KEYS_ENV
from api.db import BANK_ORDER, get_bank_connection, get_hub_connection
from api.ledger import (
    get_account_balance,
    get_tokenized_edges,
    issue_internal_authority,
    settle_transaction,
)
from api.main import app
from api.trace_cases import CaseStoreError, create_case, get_case
from mulenet.audit import verify_audit_chain
from scripts.init_banks import initialize_banking_databases
from mulenet.privacy import (
    BANK_AUTH_ENV_VAR,
    TOKEN_ENV_VAR,
    TXN_MSG_TYPE,
    sign_message,
)


@pytest.fixture
def api_env(monkeypatch, tmp_path):
    token_keys = {"v1": secrets.token_hex(32)}
    bank_keys = {bank: {"k1": secrets.token_hex(32)} for bank in BANK_ORDER}
    analyst_secret = secrets.token_hex(32)
    auditor_secret = secrets.token_hex(32)
    viewer_secret = secrets.token_hex(32)
    monkeypatch.setenv(TOKEN_ENV_VAR, json.dumps(token_keys))
    monkeypatch.setenv(
        BANK_AUTH_ENV_VAR,
        json.dumps(bank_keys),
    )
    monkeypatch.setenv(
        ANALYST_KEYS_ENV,
        json.dumps(
            {
                "analyst_01": {"role": "ANALYST", "secret": analyst_secret},
                "auditor_01": {"role": "AUDITOR", "secret": auditor_secret},
                "viewer_01": {"role": "VIEWER", "secret": viewer_secret},
            }
        ),
    )
    data_dir = tmp_path / "primary"
    replay_dir = tmp_path / "replay"
    mock_dir = tmp_path / "mock"
    initialize_banking_databases(data_dir=data_dir, use_fixture_only=True)
    initialize_banking_databases(data_dir=replay_dir, use_fixture_only=True)
    initialize_banking_databases(data_dir=mock_dir, use_fixture_only=True)
    saved = {
        name: getattr(app.state, name, None)
        for name in ("data_dir", "replay_dir", "mock_data_dir", "risk_provider", "restriction_adapter")
    }
    app.state.data_dir = data_dir
    app.state.replay_dir = replay_dir
    app.state.mock_data_dir = mock_dir
    app.state.risk_provider = None
    app.state.restriction_adapter = None
    headers = {
        "analyst": {"Authorization": f"Bearer analyst_01:{analyst_secret}"},
        "auditor": {"Authorization": f"Bearer auditor_01:{auditor_secret}"},
        "viewer": {"Authorization": f"Bearer viewer_01:{viewer_secret}"},
    }
    with TestClient(app) as client:
        yield client, data_dir, replay_dir, mock_dir, headers
    for name, value in saved.items():
        setattr(app.state, name, value)


def _signed_txn(
    *,
    txn_id: str | None = None,
    src_bank: str = "HDFC",
    dst_bank: str = "PYTM",
    src_account: str = "HDFC0000001",
    dst_account: str = "PYTM0000001",
    amount_paise: int = 100_000,
) -> tuple[dict, int]:
    now_ts = int(time.time())
    transaction_id = txn_id or f"TRC_API_{uuid.uuid4().hex[:12]}"
    payload = {
        "txn_id": transaction_id,
        "src_bank": src_bank,
        "dst_bank": dst_bank,
        "src_account": src_account,
        "dst_account": dst_account,
        "amount_paise": amount_paise,
        "currency": "INR",
        "channel": "UPI",
        "ts": now_ts,
        "nonce": f"nonce_{uuid.uuid4().hex}",
        "idempotency_key": f"idem_{uuid.uuid4().hex}",
        "auth_key_version": "k1",
    }
    payload["mac"] = sign_message(src_bank, TXN_MSG_TYPE, payload, key_version="k1")
    return payload, now_ts


def _operation_id(label: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, label))


def _create_seed(api_env, *, settle: bool = True):
    client, data_dir, _, _, _ = api_env
    payload, ts = _signed_txn()
    accepted = client.post("/transactions/ingest", json=payload)
    assert accepted.status_code == 200, accepted.text
    if settle:
        settle_transaction(
            payload["txn_id"],
            payload["src_bank"],
            authority=issue_internal_authority("SETTLE", "test seed settlement"),
            data_dir=data_dir,
            now_ts=ts + 1,
        )
    conn = get_bank_connection(payload["dst_bank"], data_dir)
    try:
        row = conn.execute(
            "SELECT account_token FROM accounts WHERE account_id = ?",
            (payload["dst_account"],),
        ).fetchone()
        destination_token = row["account_token"]
    finally:
        conn.close()
    return payload, ts, destination_token


def _case(
    data_dir,
    *,
    token="tok_v1_0123456789abcdef01234567",
    bank="PYTM",
    level="RESTRICT",
    context="PRIMARY_SYNTHETIC",
    mode="LIVE_SYNTHETIC",
    operation_id="case-create-operation",
):
    result, duplicate = create_case(
        {
            "account_token": token,
            "bank_id": bank,
            "seed_txn_id": "SEED_TXN_001",
            "recommended_level": level,
            "enforced_level": "NONE",
            "workflow_state": "PENDING_ANALYST_AUTH",
            "reason_codes": ["RAPID_FORWARDING"],
            "evidence_refs": ["event:evt_seed_01"],
            "amount_mode": "UNAVAILABLE",
            "score_provenance": {},
            "data_context": context,
            "synthetic_data_mode": mode,
        },
        operation_id=operation_id,
        actor_id="analyst_01",
        data_dir=data_dir,
    )
    assert duplicate is False
    return result


def _decision(case, *, action="APPROVE", reason="RAPID_FORWARDING", operation_id="decision-op", context="PRIMARY_SYNTHETIC"):
    return {
        "decision": action,
        "expected_version": case["version"],
        "operation_id": _operation_id(operation_id),
        "reason_code": reason,
        "data_context": context,
    }


def test_routes_require_authenticated_roles_and_reject_spoofed_identity(api_env):
    client, _, _, _, headers = api_env
    assert client.get("/hub/signals").status_code == 401
    assert client.get(
        "/hub/signals",
        headers={"Authorization": "Bearer analyst_01:" + "f" * 64},
    ).status_code == 401
    assert client.get("/interventions", headers=headers["viewer"]).status_code == 403

    case = _case(api_env[1])
    assert client.post(
        f"/interventions/{case['case_id']}/decision",
        json=_decision(case),
        headers=headers["auditor"],
    ).status_code == 403
    spoofed = _decision(case)
    spoofed["analyst_id"] = "admin_01"
    assert client.post(
        f"/interventions/{case['case_id']}/decision",
        json=spoofed,
        headers=headers["analyst"],
    ).status_code == 422


def test_trace_requires_token_binding_and_is_available_at_root_and_api(api_env):
    client, _, _, _, headers = api_env
    seed, ts, destination_token = _create_seed(api_env)
    query = {
        "seed_txn_id": seed["txn_id"],
        "start_ts": ts + 1,
        "as_of_ts": ts + 2,
    }
    root = client.get(f"/trace/{destination_token}", params=query, headers=headers["auditor"])
    prefixed = client.get(f"/api/trace/{destination_token}", params=query, headers=headers["auditor"])
    assert root.status_code == 200, root.text
    assert prefixed.status_code == 200, prefixed.text
    assert root.json()["trace"]["seed_account_token"] == destination_token
    assert root.json()["trace"]["seed_txn_id"] == seed["txn_id"]
    assert client.get("/trace/raw-account-001", params=query, headers=headers["analyst"]).status_code == 404
    wrong_binding = client.get(
        "/trace/tok_v1_0123456789abcdef01234567",
        params=query,
        headers=headers["analyst"],
    )
    assert wrong_binding.status_code == 404
    assert wrong_binding.json()["detail"]["error"] == "ERR_SEED_ACCOUNT_MISMATCH"


class _TrustedRiskProvider:
    def predict_risk(self, bank_id, account_token, context):
        assert bank_id == "PYTM"
        assert account_token.startswith("tok_")
        assert context["data_context"] == "PRIMARY_SYNTHETIC"
        return {
            "account_token": account_token,
            "bank_id": bank_id,
            "combined_risk": 0.82,
            "local_model_risk": 0.61,
            "propagated_risk": None,
            "approved_reason_codes": ["RAPID_FORWARDING"],
            "evidence_completeness": "COMPLETE",
            "model_provenance": {
                "model_name": "approved-hybrid",
                "model_version": "1",
                "evidence_source": "trusted test provider",
            },
        }


def test_server_trusted_risk_creates_pending_case_without_restriction(api_env):
    client, data_dir, _, _, headers = api_env
    seed, ts, token = _create_seed(api_env)
    app.state.risk_provider = _TrustedRiskProvider()
    payload = {
        "seed_txn_id": seed["txn_id"],
        "start_ts": ts + 1,
        "as_of_ts": ts + 2,
        "operation_id": _operation_id("evaluate-trusted-risk-001"),
        "data_context": "PRIMARY_SYNTHETIC",
    }
    response = client.post(
        f"/interventions/{token}/evaluate",
        json=payload,
        headers=headers["analyst"],
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["combined_risk"] == 0.82
    assert result["local_model_risk"] == 0.61
    assert result["recommended_level"] == "RESTRICT"
    assert result["enforced_level"] == "NONE_PENDING_AUTH"
    assert result["case"]["workflow_state"] == "PENDING_ANALYST_AUTH"
    assert result["case"]["decision_identity"] is None
    response_text = json.dumps(result)
    assert "HDFC0000001" not in response_text
    assert "customer_statement" not in response_text
    detail = client.get(
        f"/interventions/cases/{result['case']['case_id']}",
        headers=headers["auditor"],
    )
    assert detail.status_code == 200
    assert detail.json()["case"]["case_id"] == result["case"]["case_id"]

    conn = get_bank_connection("PYTM", data_dir)
    try:
        row = conn.execute(
            "SELECT restriction_status FROM accounts WHERE account_token = ?",
            (token,),
        ).fetchone()
    finally:
        conn.close()
    assert row["restriction_status"] == "ACTIVE"

    replay = client.post(
        f"/interventions/{token}/evaluate",
        json=payload,
        headers=headers["analyst"],
    )
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True
    assert replay.json()["case"]["case_id"] == result["case"]["case_id"]


def test_missing_risk_and_case_decision_idempotency(api_env):
    client, data_dir, _, _, headers = api_env
    seed, ts, token = _create_seed(api_env)
    response = client.post(
        f"/interventions/{token}/evaluate",
        json={
            "seed_txn_id": seed["txn_id"],
            "start_ts": ts + 1,
            "as_of_ts": ts + 2,
            "operation_id": _operation_id("evaluate-missing-risk-001"),
        },
        headers=headers["analyst"],
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "MISSING_RISK_EVIDENCE"
    assert response.json()["recommended_level"] == "PENDING_REVIEW"
    case = response.json()["case"]

    first = client.post(
        f"/interventions/{case['case_id']}/decision",
        json=_decision(
            case,
            action="OVERRIDE",
            reason="INSUFFICIENT_EVIDENCE",
            operation_id="customer-override-001",
        ),
        headers=headers["analyst"],
    )
    assert first.status_code == 200, first.text
    assert first.json()["case"]["workflow_state"] == "OVERRIDDEN"
    duplicate = client.post(
        f"/interventions/{case['case_id']}/decision",
        json=_decision(
            case,
            action="OVERRIDE",
            reason="INSUFFICIENT_EVIDENCE",
            operation_id="customer-override-001",
        ),
        headers=headers["analyst"],
    )
    assert duplicate.status_code == 200
    assert duplicate.json()["idempotent_replay"] is True
    assert get_case(case["case_id"], data_dir=data_dir)["decision_identity"] == "analyst_01"


def test_missing_account_restriction_adapter_remains_pending(api_env):
    client, data_dir, _, _, headers = api_env
    case = _case(data_dir, operation_id="case-no-adapter")
    response = client.post(
        f"/interventions/{case['case_id']}/decision",
        json=_decision(case, operation_id="approve-no-adapter"),
        headers=headers["analyst"],
    )
    assert response.status_code == 200
    assert response.json()["enforcement_status"] == "ENFORCEMENT_UNAVAILABLE"
    stored = get_case(case["case_id"], data_dir=data_dir)
    assert stored["workflow_state"] == "ENFORCEMENT_PENDING"
    assert stored["enforced_level"] == "NONE_PENDING_AUTH"


class _MockRestrictionAdapter:
    mode = "MOCK"

    def __init__(self):
        self.calls = []

    def apply_restriction(self, **kwargs):
        self.calls.append(("apply", kwargs))
        return {
            "confirmed": True,
            "operation_id": kwargs["operation_id"],
            "enforcement_reference": f"ack-{kwargs['operation_id']}",
        }

    def release_restriction(self, **kwargs):
        self.calls.append(("release", kwargs))
        return {
            "confirmed": True,
            "operation_id": kwargs["operation_id"],
            "enforcement_reference": f"ack-{kwargs['operation_id']}",
        }


def test_mock_adapter_confirmed_enforcement_and_customer_override(api_env):
    client, _, _, mock_dir, headers = api_env
    case = _case(
        mock_dir,
        token="tok_mock_customer_001",
        bank="SBIN",
        context="MOCK_FIXTURES",
        mode="MOCK",
        operation_id="mock-case-create",
    )
    adapter = _MockRestrictionAdapter()
    app.state.restriction_adapter = adapter
    applied = client.post(
        f"/interventions/{case['case_id']}/decision",
        json=_decision(case, operation_id="mock-approve-001", context="MOCK_FIXTURES"),
        headers=headers["analyst"],
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["enforcement_status"] == "CONFIRMED"
    assert applied.json()["case"]["workflow_state"] == "ENFORCED"
    assert applied.json()["case"]["enforced_level"] == "ACCOUNT_RESTRICTION"
    assert applied.json()["case"]["enforcement_reference"].startswith("ack-")
    assert adapter.calls[0][1]["synthetic"] is True
    replay = client.post(
        f"/interventions/{case['case_id']}/decision",
        json=_decision(case, operation_id="mock-approve-001", context="MOCK_FIXTURES"),
        headers=headers["analyst"],
    )
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True

    updated = applied.json()["case"]
    released = client.post(
        f"/interventions/{case['case_id']}/decision",
        json=_decision(
            updated,
            action="OVERRIDE",
            reason="VERIFIED_LEGITIMATE_ACTIVITY",
            operation_id="mock-override-001",
            context="MOCK_FIXTURES",
        ),
        headers=headers["analyst"],
    )
    assert released.status_code == 200, released.text
    assert released.json()["enforcement_status"] == "CONFIRMED"
    assert released.json()["case"]["workflow_state"] == "OVERRIDDEN"
    assert released.json()["case"]["enforced_level"] == "NONE"
    assert released.json()["case"]["enforcement_reference"].startswith("ack-")
    assert [call[0] for call in adapter.calls] == ["apply", "release"]
    assert all("account_id" not in str(call) for call in adapter.calls)


def test_terminal_enforcement_failure_is_not_reported_as_enforced(api_env):
    client, _, _, mock_dir, headers = api_env

    class FailedAdapter:
        mode = "MOCK"

        def apply_restriction(self, **kwargs):
            return {"terminal_failure": True, "operation_id": kwargs["operation_id"]}

        def release_restriction(self, **kwargs):
            raise AssertionError(f"unexpected release operation {kwargs.get('operation_id')}")

    case = _case(
        mock_dir,
        token="tok_mock_failure_001",
        bank="SBIN",
        context="MOCK_FIXTURES",
        mode="MOCK",
        operation_id="mock-case-failure",
    )
    app.state.restriction_adapter = FailedAdapter()
    response = client.post(
        f"/interventions/{case['case_id']}/decision",
        json=_decision(case, operation_id="mock-terminal-failure", context="MOCK_FIXTURES"),
        headers=headers["analyst"],
    )
    assert response.status_code == 200
    assert response.json()["enforcement_status"] == "ENFORCEMENT_FAILED"
    assert response.json()["case"]["workflow_state"] == "ENFORCEMENT_FAILED"
    assert response.json()["case"]["enforced_level"] == "NONE"


def test_hold_and_legitimate_release_are_case_bound_and_sender_only(api_env):
    client, data_dir, _, _, headers = api_env
    pending, _ = _signed_txn(txn_id="TRC_CASE_BOUND_HOLD", amount_paise=100_000)
    accepted = client.post("/transactions/ingest", json=pending)
    assert accepted.status_code == 200, accepted.text
    edge = next(
        item
        for item in get_tokenized_edges(data_dir=data_dir)
        if item["txn_id"] == pending["txn_id"]
    )
    case = _case(
        data_dir,
        token=edge["src_token"],
        bank="HDFC",
        operation_id="hold-case-create",
    )
    hold_body = {
        "case_id": case["case_id"],
        "expected_version": 1,
        "operation_id": _operation_id("hold-operation-001"),
        "reason_code": "RAPID_FORWARDING",
        "ttl_sec": 60,
        "synthetic_confirmation": True,
    }
    held = client.post(
        f"/transactions/{pending['txn_id']}/hold",
        json=hold_body,
        headers=headers["analyst"],
    )
    assert held.status_code == 200, held.text
    assert held.json()["ledger_result"]["reservation_bank"] == "HDFC"
    assert held.json()["ledger_result"]["destination_credited_paise"] == 0
    assert held.json()["case"]["workflow_state"] == "ENFORCED"
    assert get_account_balance("HDFC", pending["src_account"], data_dir=data_dir)["reserved_paise"] == 100_000
    duplicate_hold = client.post(
        f"/transactions/{pending['txn_id']}/hold",
        json=hold_body,
        headers=headers["analyst"],
    )
    assert duplicate_hold.status_code == 200
    assert duplicate_hold.json()["idempotent_replay"] is True

    unrelated = _case(
        data_dir,
        token=edge["src_token"],
        bank="HDFC",
        operation_id="unrelated-hold-case-create",
    )
    bad_release = client.post(
        f"/transactions/{pending['txn_id']}/release",
        json={
            "case_id": unrelated["case_id"],
            "expected_version": 1,
            "operation_id": _operation_id("unrelated-release"),
            "reason_code": "BUSINESS_PEAK",
            "synthetic_confirmation": True,
        },
        headers=headers["analyst"],
    )
    assert bad_release.status_code == 409
    assert bad_release.json()["detail"]["error"] == "ERR_CASE_TXN_MISMATCH"

    own_release = client.post(
        f"/transactions/{pending['txn_id']}/release",
        json={
            "case_id": case["case_id"],
            "expected_version": held.json()["case"]["version"],
            "operation_id": _operation_id("release-operation-001"),
            "reason_code": "BUSINESS_PEAK",
            "synthetic_confirmation": True,
        },
        headers=headers["analyst"],
    )
    assert own_release.status_code == 200, own_release.text
    assert own_release.json()["ledger_result"]["status"] == "RELEASED"
    assert own_release.json()["case"]["workflow_state"] == "RELEASED"
    assert get_account_balance("HDFC", pending["src_account"], data_dir=data_dir)["reserved_paise"] == 0
    duplicate_release = client.post(
        f"/transactions/{pending['txn_id']}/release",
        json={
            "case_id": case["case_id"],
            "expected_version": held.json()["case"]["version"],
            "operation_id": _operation_id("release-operation-001"),
            "reason_code": "BUSINESS_PEAK",
            "synthetic_confirmation": True,
        },
        headers=headers["analyst"],
    )
    assert duplicate_release.status_code == 200
    assert duplicate_release.json()["idempotent_replay"] is True
    conn = get_hub_connection(data_dir)
    try:
        assert verify_audit_chain(conn)["chain_valid"] is True
    finally:
        conn.close()


def test_hold_recovers_when_case_ack_fails_after_ledger_commit(api_env, monkeypatch):
    import api.routers_trace as trace_routes

    client, data_dir, _, _, headers = api_env
    pending, _ = _signed_txn(txn_id="TRC_CASE_RECOVERY_HOLD", amount_paise=100_000)
    accepted = client.post("/transactions/ingest", json=pending)
    assert accepted.status_code == 200, accepted.text
    edge = next(
        item
        for item in get_tokenized_edges(data_dir=data_dir)
        if item["txn_id"] == pending["txn_id"]
    )
    case = _case(
        data_dir,
        token=edge["src_token"],
        bank="HDFC",
        operation_id="recovery-hold-case-create",
    )
    body = {
        "case_id": case["case_id"],
        "expected_version": 1,
        "operation_id": _operation_id("recovery-hold-operation"),
        "reason_code": "RAPID_FORWARDING",
        "ttl_sec": 60,
        "synthetic_confirmation": True,
    }
    finalize = trace_routes.finalize_case_enforcement
    first_call = True

    def fail_once(*args, **kwargs):
        nonlocal first_call
        if first_call and kwargs.get("workflow_state") == "ENFORCED":
            first_call = False
            raise CaseStoreError("ERR_CASE_ACK_INJECTED", "acknowledgement interrupted", 503)
        return finalize(*args, **kwargs)

    monkeypatch.setattr(trace_routes, "finalize_case_enforcement", fail_once)
    failed_ack = client.post(
        f"/transactions/{pending['txn_id']}/hold",
        json=body,
        headers=headers["analyst"],
    )
    assert failed_ack.status_code == 503
    assert get_case(case["case_id"], data_dir=data_dir)["workflow_state"] == "ENFORCEMENT_PENDING"
    edge_after_failure = next(
        item
        for item in get_tokenized_edges(data_dir=data_dir)
        if item["txn_id"] == pending["txn_id"]
    )
    assert edge_after_failure["status"] == "HELD"

    monkeypatch.setattr(trace_routes, "finalize_case_enforcement", finalize)
    recovered = client.post(
        f"/transactions/{pending['txn_id']}/hold",
        json=body,
        headers=headers["analyst"],
    )
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["enforcement_status"] == "CONFIRMED"
    assert recovered.json()["case"]["workflow_state"] == "ENFORCED"
    assert recovered.json()["ledger_result"]["destination_credited_paise"] == 0


def test_mock_signals_and_root_api_list_routes_are_allowlisted(api_env):
    client, _, _, _, headers = api_env
    signals = client.get(
        "/hub/signals?data_context=MOCK_FIXTURES&scenario_id=SCN-04",
        headers=headers["auditor"],
    )
    assert signals.status_code == 200, signals.text
    signal = signals.json()["items"][0]
    assert signal["account_token"] == "tok_mock_sbin_legitimate_001"
    assert signal["approved_reason_codes"] == ["HIGH_TRANSACTION_VELOCITY"]
    assert "customer_statement" not in json.dumps(signals.json())

    root = client.get("/interventions", headers=headers["auditor"])
    api = client.get("/api/interventions", headers=headers["auditor"])
    assert root.status_code == api.status_code == 200
    assert root.json()["data_context"] == api.json()["data_context"] == "PRIMARY_SYNTHETIC"


def test_mock_trace_context_and_explicit_context_errors(api_env):
    client, _, _, _, headers = api_env
    response = client.get(
        "/trace/tok_mock_pytm_001",
        params={
            "seed_txn_id": "SCN06_SEED_001",
            "start_ts": 1765451180,
            "as_of_ts": 1765451900,
            "start_order": 1,
            "as_of_order": 5,
            "data_context": "MOCK_FIXTURES",
            "scenario_id": "SCN-06",
        },
        headers=headers["auditor"],
    )
    assert response.status_code == 200, response.text
    assert response.json()["data_context"] == "MOCK_FIXTURES"
    assert response.json()["trace"]["retained_total_paise"] == 4_500_000
    assert response.json()["trace"]["reserved_total_paise"] == 11_500_000
    unavailable = client.get(
        "/trace/tok_mock_pytm_001",
        params={
            "seed_txn_id": "SCN06_SEED_001",
            "start_ts": 1765451180,
            "as_of_ts": 1765451900,
            "data_context": "ISOLATED_REPLAY",
        },
        headers=headers["auditor"],
    )
    assert unavailable.status_code == 404
    assert unavailable.json()["detail"]["error"] == "ERR_SEED_NOT_FOUND"