"""Persistence and concurrency tests for privacy-reduced Track C cases."""

from __future__ import annotations

import json

import pytest

from api.db import get_hub_connection, init_all_databases
from api.trace_cases import (
    CaseStoreError,
    create_case,
    ensure_case_schema,
    get_case,
    update_case_decision,
)
from mulenet.audit import verify_audit_chain


@pytest.fixture
def case_data_dir(tmp_path):
    data_dir = tmp_path / "synthetic"
    init_all_databases(data_dir)
    return data_dir


def _case(**overrides):
    value = {
        "account_token": "tok_v1_0123456789abcdef01234567",
        "bank_id": "PYTM",
        "seed_txn_id": "SEED_TXN_001",
        "recommended_level": "RESTRICT",
        "enforced_level": "NONE",
        "workflow_state": "PENDING_ANALYST_AUTH",
        "reason_codes": ["RAPID_FORWARDING"],
        "evidence_refs": ["event:evt_seed_01", "signal:sig_01"],
        "amount_mode": "EXACT_SYNTHETIC",
        "score_provenance": {
            "model_name": "scenario-risk",
            "model_version": "fixture-1",
            "evidence_source": "test-fixture",
        },
        "data_context": "PRIMARY_SYNTHETIC",
        "synthetic_data_mode": "LIVE_SYNTHETIC",
        "amount_paise": 1_000_000,
    }
    value.update(overrides)
    return value


def test_additive_schema_migration_preserves_existing_hub_data(case_data_dir):
    conn = get_hub_connection(case_data_dir)
    try:
        conn.execute(
            """
            INSERT INTO risk_signals(
                signal_id, account_token, token_version, bank_id, ts_bucket,
                risk_score, velocity_band, typology_flags_json, amount_band_paise
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "signal-before-migration",
                "tok_v1_0123456789abcdef01234567",
                "v1",
                "PYTM",
                100,
                0.75,
                "HIGH",
                json.dumps(["RAPID_FORWARDING"]),
                "BAND_3",
            ),
        )
    finally:
        conn.close()

    ensure_case_schema(case_data_dir)

    conn = get_hub_connection(case_data_dir)
    try:
        row = conn.execute(
            "SELECT signal_id FROM risk_signals WHERE signal_id = ?",
            ("signal-before-migration",),
        ).fetchone()
        assert row["signal_id"] == "signal-before-migration"
        assert conn.execute(
            "SELECT value FROM track_c_schema_meta WHERE key = 'version'"
        ).fetchone()["value"] == "2"
    finally:
        conn.close()


def test_case_create_is_idempotent_and_only_exposes_allowlisted_metadata(case_data_dir):
    first, duplicate = create_case(
        _case(),
        operation_id="eval-operation-001",
        actor_id="analyst_01",
        data_dir=case_data_dir,
        now_ts=100,
    )
    replay, is_duplicate = create_case(
        _case(),
        operation_id="eval-operation-001",
        actor_id="analyst_01",
        data_dir=case_data_dir,
        now_ts=101,
    )

    assert duplicate is False
    assert is_duplicate is True
    assert first["case_id"] == replay["case_id"]
    assert replay["version"] == 1
    assert replay["account_token"].startswith("tok_")
    assert "customer_statement" not in replay
    assert "idempotency_key" not in replay

    conn = get_hub_connection(case_data_dir)
    try:
        verification = verify_audit_chain(conn)
    finally:
        conn.close()
    assert verification["chain_valid"] is True


def test_conflicting_operation_id_and_noncurrent_case_version_are_rejected(case_data_dir):
    case, _ = create_case(
        _case(),
        operation_id="eval-operation-002",
        actor_id="analyst_01",
        data_dir=case_data_dir,
        now_ts=100,
    )
    changed = _case(reason_codes=["HIGH_TRANSACTION_VELOCITY"])
    with pytest.raises(CaseStoreError, match="Operation ID was reused"):
        create_case(
            changed,
            operation_id="eval-operation-002",
            actor_id="analyst_01",
            data_dir=case_data_dir,
            now_ts=101,
        )

    updated, duplicate = update_case_decision(
        case["case_id"],
        operation_id="decision-operation-001",
        action="OVERRIDE",
        expected_version=1,
        reason_code="BUSINESS_PEAK",
        workflow_state="OVERRIDDEN",
        enforced_level="NONE",
        actor_id="analyst_01",
        data_dir=case_data_dir,
        now_ts=102,
    )
    assert duplicate is False
    assert updated["version"] == 2
    assert updated["decision_identity"] == "analyst_01"
    assert "BUSINESS_PEAK" in updated["reason_codes"]

    replay, duplicate = update_case_decision(
        case["case_id"],
        operation_id="decision-operation-001",
        action="OVERRIDE",
        expected_version=1,
        reason_code="BUSINESS_PEAK",
        workflow_state="OVERRIDDEN",
        enforced_level="NONE",
        actor_id="analyst_01",
        data_dir=case_data_dir,
        now_ts=103,
    )
    assert duplicate is True
    assert replay["version"] == 2

    with pytest.raises(CaseStoreError, match="Operation ID was reused"):
        update_case_decision(
            case["case_id"],
            operation_id="decision-operation-001",
            action="RELEASE",
            expected_version=1,
            reason_code="BUSINESS_PEAK",
            workflow_state="RELEASED",
            enforced_level="NONE",
            actor_id="analyst_01",
            data_dir=case_data_dir,
            now_ts=104,
        )

    with pytest.raises(CaseStoreError, match="version is stale"):
        update_case_decision(
            case["case_id"],
            operation_id="decision-operation-002",
            action="RELEASE",
            expected_version=1,
            reason_code="INSUFFICIENT_EVIDENCE",
            workflow_state="RELEASED",
            enforced_level="NONE",
            actor_id="analyst_01",
            data_dir=case_data_dir,
            now_ts=105,
        )
    assert get_case(case["case_id"], data_dir=case_data_dir)["workflow_state"] == "OVERRIDDEN"


@pytest.mark.parametrize(
    "changes",
    [
        {"account_token": "raw-customer-account-001"},
        {"reason_codes": ["UNAPPROVED_CODE"]},
        {"rationale": "private customer statement"},
        {"amount_paise": True},
    ],
)
def test_case_storage_rejects_untrusted_or_nonallowlisted_metadata(case_data_dir, changes):
    with pytest.raises(ValueError):
        create_case(
            _case(**changes),
            operation_id="invalid-operation-001",
            actor_id="analyst_01",
            data_dir=case_data_dir,
        )