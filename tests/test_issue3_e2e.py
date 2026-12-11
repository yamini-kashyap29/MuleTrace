"""End-to-end live-synthetic Track C scenario tests."""

from __future__ import annotations

import json
import secrets
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from api.auth import ANALYST_KEYS_ENV
from api.db import BANK_ORDER, get_bank_connection, get_hub_connection
from api.ledger import get_tokenized_edges
from api.main import app
from mulenet.audit import verify_audit_chain
from mulenet.privacy import BANK_AUTH_ENV_VAR, TOKEN_ENV_VAR
from scripts.init_banks import initialize_banking_databases


@pytest.fixture
def scenario_env(monkeypatch, tmp_path):
    token_keys = {"v1": secrets.token_hex(32)}
    bank_keys = {bank: {"k1": secrets.token_hex(32)} for bank in BANK_ORDER}
    analyst_secret = secrets.token_hex(32)
    auditor_secret = secrets.token_hex(32)
    monkeypatch.setenv(TOKEN_ENV_VAR, json.dumps(token_keys))
    monkeypatch.setenv(BANK_AUTH_ENV_VAR, json.dumps(bank_keys))
    monkeypatch.setenv(
        ANALYST_KEYS_ENV,
        json.dumps(
            {
                "analyst_01": {"role": "ANALYST", "secret": analyst_secret},
                "auditor_01": {"role": "AUDITOR", "secret": auditor_secret},
            }
        ),
    )
    primary_dir = tmp_path / "primary"
    replay_dir = tmp_path / "replay"
    initialize_banking_databases(
        data_dir=primary_dir,
        use_fixture_only=True,
        tx_limit=0,
    )
    saved = {
        name: getattr(app.state, name, None)
        for name in (
            "data_dir",
            "replay_dir",
            "mock_data_dir",
            "risk_provider",
            "restriction_adapter",
        )
    }
    app.state.data_dir = primary_dir
    app.state.replay_dir = replay_dir
    app.state.mock_data_dir = None
    app.state.risk_provider = None
    app.state.restriction_adapter = None
    headers = {
        "analyst": {"Authorization": f"Bearer analyst_01:{analyst_secret}"},
        "auditor": {"Authorization": f"Bearer auditor_01:{auditor_secret}"},
    }
    with TestClient(app) as client:
        yield client, primary_dir, replay_dir, headers
    for name, value in saved.items():
        setattr(app.state, name, value)


def _op() -> str:
    return str(uuid.uuid4())


def _run_scenario(client, scenario_id: str, headers: dict) -> dict:
    response = client.post(
        f"/replay/scenarios/{scenario_id}/start",
        json={
            "operation_id": _op(),
            "expected_generation": 0,
            "expected_step": 0,
            "mode": "run",
            "max_events": 5,
        },
        headers=headers["analyst"],
    )
    assert response.status_code == 200, response.text
    return response.json()


def _audit_position(data_dir) -> tuple[int, int]:
    conn = get_hub_connection(data_dir=data_dir)
    try:
        row = conn.execute(
            "SELECT seq, timestamp FROM audit_logs ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        return int(row["seq"]), int(row["timestamp"])
    finally:
        conn.close()


def _trace_request(client, response: dict, scenario_id: str, data_dir, headers: dict):
    seed = response["events_processed"][0]
    as_of_order, as_of_ts = _audit_position(data_dir)
    query = {
        "seed_txn_id": response["seed_txn_id"],
        "start_ts": seed["effective_ts"],
        "start_order": seed["ledger_event_order"],
        "as_of_ts": as_of_ts,
        "as_of_order": as_of_order,
        "data_context": "SCENARIO_REPLAY",
        "scenario_id": scenario_id,
    }
    result = client.get(
        f"/trace/{seed['dst_account_token']}",
        params=query,
        headers=headers["auditor"],
    )
    assert result.status_code == 200, result.text
    return result.json(), query


def _evaluate(client, response: dict, scenario_id: str, query: dict, headers: dict):
    request = {
        "seed_txn_id": query["seed_txn_id"],
        "start_ts": query["start_ts"],
        "start_order": query["start_order"],
        "as_of_ts": query["as_of_ts"],
        "as_of_order": query["as_of_order"],
        "data_context": "SCENARIO_REPLAY",
        "scenario_id": scenario_id,
        "operation_id": _op(),
        "legitimate_activity_indicators": (
            ["BUSINESS_PEAK"] if scenario_id == "SCN-04" else []
        ),
    }
    result = client.post(
        f"/interventions/{response['events_processed'][0]['dst_account_token']}/evaluate",
        json=request,
        headers=headers["analyst"],
    )
    assert result.status_code == 200, result.text
    return result.json()


def _account_state(data_dir, bank: str, account_id: str) -> dict:
    conn = get_bank_connection(bank, data_dir=data_dir)
    try:
        row = conn.execute(
            """
            SELECT balance_paise, reserved_paise, restriction_status
            FROM accounts WHERE account_id = ?
            """,
            (account_id,),
        ).fetchone()
        return dict(row)
    finally:
        conn.close()


def test_scn04_live_activity_recommendation_and_legitimate_release(scenario_env):
    client, primary_dir, replay_root, headers = scenario_env
    replay = _run_scenario(client, "SCN-04", headers)
    scenario_dir = replay_root / "scenarios" / "SCN-04" / "session-00000000"
    trace_response, query = _trace_request(
        client, replay, "SCN-04", scenario_dir, headers
    )
    assert trace_response["history_status"] == "COMPLETE"
    assert trace_response["trace"]["seed_amount_paise"] == 2_000_000
    evaluation = _evaluate(client, replay, "SCN-04", query, headers)
    assert evaluation["combined_risk"] == 0.89
    assert evaluation["recommended_level"] == "RESTRICT"
    assert evaluation["workflow_state"] == "PENDING_ANALYST_AUTH"
    assert evaluation["enforced_level"] == "NONE_PENDING_AUTH"
    assert evaluation["model_provenance"]["evidence_source"] == "scenario_fixture:SCN-04"
    assert evaluation["limitations"]
    assert _account_state(scenario_dir, "SBIN", "SBIN_SCN04_TARGET")["restriction_status"] == "ACTIVE"

    case = evaluation["case"]
    decision_body = {
        "decision": "RELEASE",
        "expected_version": case["version"],
        "operation_id": _op(),
        "reason_code": "BUSINESS_PEAK",
        "data_context": "SCENARIO_REPLAY",
        "scenario_id": "SCN-04",
    }
    decision = client.post(
        f"/interventions/{case['case_id']}/decision",
        json=decision_body,
        headers=headers["analyst"],
    )
    assert decision.status_code == 200, decision.text
    duplicate = client.post(
        f"/interventions/{case['case_id']}/decision",
        json=decision_body,
        headers=headers["analyst"],
    )
    assert duplicate.status_code == 200
    assert duplicate.json()["idempotent_replay"] is True
    assert _account_state(scenario_dir, "SBIN", "SBIN_SCN04_TARGET")["restriction_status"] == "ACTIVE"
    assert "HDFC_SCN04_ORIGIN" not in json.dumps(evaluation)
    assert "customer_statement" not in json.dumps(evaluation)

    audit = client.get(
        "/audit",
        params={"data_context": "SCENARIO_REPLAY", "scenario_id": "SCN-04"},
        headers=headers["auditor"],
    )
    assert audit.status_code == 200
    assert audit.json()["chain_valid"] is True
    assert audit.json()["data_context"] == "SCENARIO_REPLAY"
    assert primary_dir.exists()


def test_scn05_fixture_recommendation_analyst_hold_and_release(scenario_env):
    client, _, replay_root, headers = scenario_env
    replay = _run_scenario(client, "SCN-05", headers)
    scenario_dir = replay_root / "scenarios" / "SCN-05" / "session-00000000"
    signal_response = client.get(
        "/hub/signals",
        params={"data_context": "SCENARIO_REPLAY", "scenario_id": "SCN-05"},
        headers=headers["auditor"],
    )
    assert signal_response.status_code == 200
    signal = signal_response.json()["items"][0]
    assert signal["score"] == 0.974
    assert signal["model_provenance"]["evidence_source"] == "scenario_fixture:SCN-05"
    trace_response, query = _trace_request(
        client, replay, "SCN-05", scenario_dir, headers
    )
    assert trace_response["history_status"] == "COMPLETE"
    evaluation = _evaluate(client, replay, "SCN-05", query, headers)
    assert evaluation["recommended_level"] == "RECOMMEND_LIEN"
    assert evaluation["workflow_state"] == "PENDING_ANALYST_AUTH"
    assert evaluation["enforced_level"] == "NONE_PENDING_AUTH"
    assert _account_state(scenario_dir, "PYTM", "PYTM_SCN05_TARGET")["restriction_status"] == "ACTIVE"

    case = evaluation["case"]
    approve_body = {
        "decision": "APPROVE",
        "expected_version": case["version"],
        "operation_id": _op(),
        "reason_code": "RAPID_FORWARDING",
        "data_context": "SCENARIO_REPLAY",
        "scenario_id": "SCN-05",
    }
    approved = client.post(
        f"/interventions/{case['case_id']}/decision",
        json=approve_body,
        headers=headers["analyst"],
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["enforcement_status"] == "SYNTHETIC_LIEN_RECOMMENDATION_ONLY"
    assert approved.json()["case"]["workflow_state"] == "APPROVED"
    assert _account_state(scenario_dir, "PYTM", "PYTM_SCN05_TARGET")["restriction_status"] == "ACTIVE"
    repeated = client.post(
        f"/interventions/{case['case_id']}/decision",
        json=approve_body,
        headers=headers["analyst"],
    )
    assert repeated.status_code == 200
    assert repeated.json()["idempotent_replay"] is True

    hold_body = {
        "case_id": case["case_id"],
        "expected_version": approved.json()["case"]["version"],
        "operation_id": _op(),
        "reason_code": "RAPID_FORWARDING",
        "ttl_sec": 3600,
        "data_context": "SCENARIO_REPLAY",
        "scenario_id": "SCN-05",
        "synthetic_confirmation": True,
    }
    held = client.post(
        "/transactions/SCN05_TXN_002/hold",
        json=hold_body,
        headers=headers["analyst"],
    )
    assert held.status_code == 200, held.text
    assert held.json()["enforcement_status"] == "CONFIRMED"
    assert held.json()["ledger_result"]["reservation_bank"] == "PYTM"
    assert held.json()["ledger_result"]["destination_credited_paise"] == 0
    assert held.json()["ledger_result"]["sender_reserved_paise"] == 11_500_000

    release_body = {
        "case_id": case["case_id"],
        "expected_version": held.json()["case"]["version"],
        "operation_id": _op(),
        "reason_code": "VERIFIED_LEGITIMATE_ACTIVITY",
        "data_context": "SCENARIO_REPLAY",
        "scenario_id": "SCN-05",
        "synthetic_confirmation": True,
    }
    released = client.post(
        "/transactions/SCN05_TXN_002/release",
        json=release_body,
        headers=headers["analyst"],
    )
    assert released.status_code == 200, released.text
    assert released.json()["case"]["workflow_state"] == "RELEASED"
    assert _account_state(scenario_dir, "PYTM", "PYTM_SCN05_TARGET")["reserved_paise"] == 0
    assert "HDFC_SCN05_ORIGIN" not in json.dumps(signal_response.json())


def test_scn06_real_ledger_conservation_retry_and_isolated_reset(scenario_env):
    client, primary_dir, replay_root, headers = scenario_env
    operation_id = _op()
    request_body = {
        "operation_id": operation_id,
        "expected_generation": 0,
        "expected_step": 0,
        "mode": "run",
        "max_events": 5,
    }
    replay_response = client.post(
        "/api/replay/scenarios/SCN-06/start",
        json=request_body,
        headers=headers["analyst"],
    )
    assert replay_response.status_code == 200, replay_response.text
    replay = replay_response.json()
    retried = client.post(
        "/replay/scenarios/SCN-06/start",
        json=request_body,
        headers=headers["analyst"],
    )
    assert retried.status_code == 200
    assert retried.json() == replay
    assert replay["current_step"] == 5
    assert replay["risk_provenance"] == "NO_RISK_SCORE_AVAILABLE"
    assert replay["events_processed"][0]["amount_paise"] == 20_000_000
    assert replay["events_processed"][1]["status"] == "HELD"
    assert replay["events_processed"][1]["destination_credited_paise"] == 0
    assert replay["scenario_clock"].startswith("Scenario offsets are display-only")

    scenario_dir = replay_root / "scenarios" / "SCN-06" / "session-00000000"
    trace_response, query = _trace_request(
        client, replay, "SCN-06", scenario_dir, headers
    )
    trace = trace_response["trace"]
    assert trace_response["history_status"] == "COMPLETE"
    assert trace["retained_total_paise"] == 4_500_000
    assert trace["reserved_total_paise"] == 11_500_000
    assert trace["exited_total_paise"] == 4_000_000
    assert trace["unknown_total_paise"] == 0
    assert trace["discrepancy_paise"] == 0
    assert trace["conservation_check"]["accounted_total_paise"] == 20_000_000
    assert trace["hops"][-1]["event_type"] == "EXPLICIT_EXIT"
    assert trace["hops"][-1]["destination_credited_paise"] == 0
    assert trace["hops"][-1]["exit_classification"] == (
        "SYNTHETIC_TRACE_BOUNDARY_EXIT_NOT_ACTUAL_LEDGER_EXIT"
    )

    held_edge = next(
        edge for edge in get_tokenized_edges(data_dir=scenario_dir)
        if edge["txn_id"] == "SCN06_TXN_002"
    )
    assert held_edge["status"] == "HELD"
    assert held_edge["reservation_bank"] == "PYTM"
    assert _account_state(scenario_dir, "PYTM", "PYTM0000001")["reserved_paise"] == 11_500_000
    assert _account_state(scenario_dir, "ICIC", "ICIC0000001")["balance_paise"] == 5_000_000

    missing_risk = _evaluate(client, replay, "SCN-06", query, headers)
    assert missing_risk["status"] == "MISSING_RISK_EVIDENCE"
    assert missing_risk["combined_risk"] is None
    assert missing_risk["workflow_state"] == "PENDING_REVIEW"
    assert missing_risk["enforced_level"] == "NONE"

    audit = client.get(
        "/audit",
        params={"data_context": "SCENARIO_REPLAY", "scenario_id": "SCN-06"},
        headers=headers["auditor"],
    )
    assert audit.status_code == 200
    assert audit.json()["chain_valid"] is True
    verify_conn = get_hub_connection(data_dir=scenario_dir)
    try:
        verified = verify_audit_chain(verify_conn)
        assert verified["chain_valid"] is True
    finally:
        verify_conn.close()

    primary_status = client.get("/banks/HDFC/status", headers=headers["auditor"])
    assert primary_status.status_code == 200
    other_scenario_step = client.post(
        "/replay/scenarios/SCN-04/start",
        json={
            "operation_id": _op(),
            "expected_generation": 0,
            "expected_step": 0,
            "mode": "step",
            "max_events": 1,
        },
        headers=headers["analyst"],
    )
    assert other_scenario_step.status_code == 200, other_scenario_step.text
    reset = client.post(
        "/replay/scenarios/SCN-06/reset",
        json={"operation_id": _op(), "expected_generation": 0},
        headers=headers["analyst"],
    )
    assert reset.status_code == 200, reset.text
    assert reset.json()["current_step"] == 0
    assert reset.json()["generation"] == 1
    other_status = client.get(
        "/replay/scenarios/SCN-04",
        headers=headers["auditor"],
    )
    assert other_status.json()["current_step"] == 1
    assert client.get("/banks/HDFC/status", headers=headers["auditor"]).json() == primary_status.json()
    assert primary_dir.exists()


def test_scenario_replay_auth_cursor_conflicts_and_concurrent_steps(scenario_env):
    client, _, _, headers = scenario_env
    url = "/replay/scenarios/SCN-06/start"
    payload = {
        "operation_id": _op(),
        "expected_generation": 0,
        "expected_step": 0,
        "mode": "step",
        "max_events": 1,
    }
    assert client.post(url, json=payload).status_code == 401
    assert client.post(url, json=payload, headers=headers["auditor"]).status_code == 403
    spoofed = {**payload, "analyst_id": "analyst_01"}
    assert client.post(url, json=spoofed, headers=headers["analyst"]).status_code == 422

    requests = [
        {
            "operation_id": _op(),
            "expected_generation": 0,
            "expected_step": 0,
            "mode": "step",
            "max_events": 1,
        }
        for _ in range(2)
    ]
    from concurrent.futures import ThreadPoolExecutor

    def submit(request_body):
        return client.post(url, json=request_body, headers=headers["analyst"])

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, requests))
    assert sorted(result.status_code for result in results) == [200, 409]
    status = client.get(
        "/replay/scenarios/SCN-06",
        headers=headers["auditor"],
    )
    assert status.status_code == 200
    assert status.json()["current_step"] == 1
