from __future__ import annotations

import json
import secrets
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from api.auth import ANALYST_KEYS_ENV, AnalystIdentity  # noqa: E402
from api.db import BANK_ORDER, get_bank_connection  # noqa: E402
from api.main import app  # noqa: E402
from api.ml_service import (  # noqa: E402
    ModelRiskAdapter,
    assess_account,
    build_local_feature_snapshot,
)
from api.replay import reset_replay, run_replay  # noqa: E402
from api.routers_infra import INTEGRATION_HOOKS  # noqa: E402
from mulenet.privacy import (  # noqa: E402
    BANK_AUTH_ENV_VAR,
    TOKEN_ENV_VAR,
    TXN_MSG_TYPE,
    sign_message,
)
from mulenet.xgb_model import train_bank_xgb  # noqa: E402
from scripts.init_banks import initialize_banking_databases  # noqa: E402


@pytest.fixture
def api_ml_env(monkeypatch, tmp_path):
    token_keys = {"v1": secrets.token_hex(32)}
    auth_keys = {bank: {"k1": secrets.token_hex(32)} for bank in BANK_ORDER}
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
    initialize_banking_databases(data_dir=data_dir, use_fixture_only=True)
    app.state.data_dir = data_dir
    app.state.replay_dir = tmp_path / "replay_data"
    client = TestClient(app)
    headers = {
        "analyst": {"Authorization": f"Bearer analyst_01:{analyst_secret}"},
        "auditor": {"Authorization": f"Bearer auditor_01:{auditor_secret}"},
        "viewer": {"Authorization": f"Bearer viewer_01:{viewer_secret}"},
    }
    conn = get_bank_connection("HDFC", data_dir)
    try:
        token = conn.execute(
            "SELECT account_token FROM accounts WHERE account_id = ?",
            ("HDFC0000001",),
        ).fetchone()["account_token"]
    finally:
        conn.close()
    yield client, data_dir, headers, token
    app.state.data_dir = None
    app.state.replay_dir = None


def _insert_history(
    data_dir: Path,
    *,
    txn_id: str,
    src_account: str,
    dst_account: str,
    ts: int,
    status: str = "HISTORICAL_SEED",
    settled_ts: int | None = None,
    amount_paise: int = 100_000,
) -> None:
    conn = get_bank_connection("HDFC", data_dir)
    try:
        conn.execute(
            """
            INSERT INTO transactions (
                txn_id, src_bank, dst_bank, src_account, dst_account,
                amount_paise, currency, channel, timestamp, status, settled_ts
            ) VALUES (?, 'HDFC', 'HDFC', ?, ?, ?, 'INR', 'UPI', ?, ?, ?)
            """,
            (
                txn_id,
                src_account,
                dst_account,
                amount_paise,
                ts,
                status,
                settled_ts,
            ),
        )
    finally:
        conn.close()


def _train_test_model(model_dir: Path) -> None:
    count = 80
    frame = pd.DataFrame(
        {
            "ft_total": np.linspace(0.0, 100_000.0, count),
            "n_fast_out_1h": np.arange(count) % 8,
            "kyc_score": np.linspace(0.1, 0.9, count),
            "ch_neft": np.zeros(count),
        }
    )
    labels = np.asarray([i % 7 == 0 for i in range(count)], dtype=int)
    train_bank_xgb("HDFC", frame, labels, seed=19).save(model_dir)


def _signed_payload(
    *,
    txn_id: str,
    nonce: str,
    idempotency_key: str,
    ts: int | None = None,
) -> dict:
    payload = {
        "txn_id": txn_id,
        "src_bank": "HDFC",
        "dst_bank": "PYTM",
        "src_account": "HDFC0000001",
        "dst_account": "PYTM0000001",
        "amount_paise": 1_000_000,
        "currency": "INR",
        "channel": "UPI",
        "ts": int(time.time()) if ts is None else ts,
        "nonce": nonce,
        "idempotency_key": idempotency_key,
        "auth_key_version": "k1",
    }
    payload["mac"] = sign_message("HDFC", TXN_MSG_TYPE, payload, key_version="k1")
    return payload


def test_local_features_exclude_future_settlement_and_noncompleted_statuses(api_ml_env):
    _, data_dir, _, token = api_ml_env
    cutoff = 1_735_690_000
    _insert_history(
        data_dir,
        txn_id="FEATURE_HISTORICAL",
        src_account="HDFC0000001",
        dst_account="HDFC0000002",
        ts=cutoff - 500,
    )
    _insert_history(
        data_dir,
        txn_id="FEATURE_SETTLED",
        src_account="HDFC0000002",
        dst_account="HDFC0000001",
        ts=cutoff - 400,
        status="SETTLED",
        settled_ts=cutoff - 100,
        amount_paise=50_000,
    )
    for status in (
        "VALIDATED_PENDING_PROCESSING",
        "PENDING_REVIEW_HOLD",
        "HELD",
        "CANCELLED",
        "RELEASED",
        "BLOCKED",
    ):
        _insert_history(
            data_dir,
            txn_id=f"FEATURE_{status}",
            src_account="HDFC0000001",
            dst_account="HDFC0000002",
            ts=cutoff - 600,
            status=status,
        )
    _insert_history(
        data_dir,
        txn_id="FEATURE_FUTURE_SETTLEMENT",
        src_account="HDFC0000002",
        dst_account="HDFC0000001",
        ts=cutoff - 300,
        status="SETTLED",
        settled_ts=cutoff + 1,
    )
    _insert_history(
        data_dir,
        txn_id="FEATURE_SETTLEMENT_AT_CUTOFF",
        src_account="HDFC0000002",
        dst_account="HDFC0000001",
        ts=cutoff - 250,
        status="SETTLED",
        settled_ts=cutoff,
    )
    _insert_history(
        data_dir,
        txn_id="FEATURE_SETTLEMENT_TIME_MISSING",
        src_account="HDFC0000002",
        dst_account="HDFC0000001",
        ts=cutoff - 200,
        status="SETTLED",
        settled_ts=None,
    )
    _insert_history(
        data_dir,
        txn_id="FEATURE_EQUAL_CUTOFF",
        src_account="HDFC0000001",
        dst_account="HDFC0000002",
        ts=cutoff,
    )

    snapshot = build_local_feature_snapshot(
        "HDFC",
        token,
        cutoff,
        ["n_in", "n_out", "amt_sum_in", "amt_sum_out"],
        data_dir=data_dir,
    )
    assert snapshot is not None
    assert snapshot.history_count == 2
    assert snapshot.feature_row["n_in"] == 1
    assert snapshot.feature_row["n_out"] == 1
    assert snapshot.feature_row["amt_sum_in"] == pytest.approx(500.0)
    assert snapshot.feature_row["amt_sum_out"] == pytest.approx(1000.0)
    assert snapshot.feature_coverage == 1.0


def test_assessment_returns_actual_model_score_and_missing_metadata(api_ml_env, monkeypatch, tmp_path):
    _, data_dir, _, token = api_ml_env
    _insert_history(
        data_dir,
        txn_id="ASSESS_OUT",
        src_account="HDFC0000001",
        dst_account="HDFC0000002",
        ts=1_700_000_000,
    )
    _insert_history(
        data_dir,
        txn_id="ASSESS_IN",
        src_account="HDFC0000002",
        dst_account="HDFC0000001",
        ts=1_700_000_100,
    )
    model_dir = tmp_path / "xgb"
    _train_test_model(model_dir)
    monkeypatch.setenv("MULETRACE_XGB_MODEL_DIR", str(model_dir))

    result = assess_account("HDFC", token, 1_700_001_000, data_dir=data_dir)
    assert result["available"] is True
    assert 0.0 <= result["local_xgb"]["score"] <= 1.0
    assert result["risk_score"] == result["local_xgb"]["score"]
    assert result["missing_features"] == ["kyc_score"]
    assert result["feature_coverage"] == pytest.approx(0.75)
    assert result["assessment_incomplete"] is True
    assert result["graph"]["available"] is False
    assert result["propagated"]["available"] is False
    assert result["shap_available"] is True
    assert all(set(reason) == {"code", "direction"} for reason in result["approved_reason_codes"])

    with_propagated = ModelRiskAdapter().predict_risk(
        "HDFC",
        token,
        {
            "prediction_cutoff": 1_700_001_000,
            "data_dir": data_dir,
            "propagated_risk_score": 0.73,
        },
    )
    assert with_propagated["propagated"] == {
        "available": True,
        "score": 0.73,
        "reason": None,
    }
    assert with_propagated["risk_score"] == with_propagated["local_xgb"]["score"]
    assert "hybrid" not in with_propagated


def test_insufficient_history_and_missing_model_are_explicit(api_ml_env, monkeypatch, tmp_path):
    _, data_dir, _, token = api_ml_env
    _insert_history(
        data_dir,
        txn_id="ONE_HISTORY_EVENT",
        src_account="HDFC0000001",
        dst_account="HDFC0000002",
        ts=1_700_000_000,
    )
    model_dir = tmp_path / "xgb"
    _train_test_model(model_dir)
    monkeypatch.setenv("MULETRACE_XGB_MODEL_DIR", str(model_dir))

    insufficient = assess_account("HDFC", token, 1_700_001_000, data_dir=data_dir)
    assert insufficient["available"] is False
    assert insufficient["risk_score"] is None
    assert insufficient["unavailable_reason"] == "insufficient_completed_history"
    assert insufficient["history_count"] == 1

    monkeypatch.setenv("MULETRACE_XGB_MODEL_DIR", str(tmp_path / "missing"))
    unavailable = assess_account("HDFC", token, 1_700_001_000, data_dir=data_dir)
    assert unavailable["available"] is False
    assert unavailable["risk_score"] is None
    assert unavailable["unavailable_reason"] == "model_unavailable"
    assert unavailable["feature_coverage"] is None
    assert unavailable["missing_features"] is None
    assert unavailable["history_count"] is None


def test_explanation_requires_authorized_analyst_and_returns_local_shap(
    api_ml_env, monkeypatch, tmp_path
):
    client, data_dir, headers, token = api_ml_env
    _insert_history(
        data_dir,
        txn_id="EXPLAIN_OUT",
        src_account="HDFC0000001",
        dst_account="HDFC0000002",
        ts=int(time.time()) - 500,
    )
    _insert_history(
        data_dir,
        txn_id="EXPLAIN_IN",
        src_account="HDFC0000002",
        dst_account="HDFC0000001",
        ts=int(time.time()) - 400,
    )
    model_dir = tmp_path / "xgb"
    _train_test_model(model_dir)
    monkeypatch.setenv("MULETRACE_XGB_MODEL_DIR", str(model_dir))
    path = f"/accounts/{token}/explain?bank_id=HDFC"

    assert client.get(path).status_code == 401
    assert client.get(path, headers=headers["viewer"]).status_code == 403
    response = client.get(path, headers=headers["analyst"])
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True
    assert body["shap_available"] is True
    assert "HDFC0000001" not in response.text
    assert body["authenticated_as"]["analyst_id"] == "analyst_01"


def test_http_ingest_returns_xgb_assessment_and_keeps_transaction_pending(
    api_ml_env, monkeypatch, tmp_path
):
    client, data_dir, _, _ = api_ml_env
    now = int(time.time())
    _insert_history(
        data_dir,
        txn_id="INGEST_HISTORY_OUT",
        src_account="HDFC0000001",
        dst_account="HDFC0000002",
        ts=now - 500,
    )
    _insert_history(
        data_dir,
        txn_id="INGEST_HISTORY_IN",
        src_account="HDFC0000002",
        dst_account="HDFC0000001",
        ts=now - 400,
    )
    _insert_history(
        data_dir,
        txn_id="INGEST_FUTURE_HISTORY",
        src_account="HDFC0000001",
        dst_account="HDFC0000002",
        ts=now + 50,
    )
    model_dir = tmp_path / "xgb"
    _train_test_model(model_dir)
    monkeypatch.setenv("MULETRACE_XGB_MODEL_DIR", str(model_dir))

    response = client.post(
        "/transactions/ingest",
        json=_signed_payload(
            txn_id="ML_HTTP_INGEST",
            nonce="ml_http_nonce",
            idempotency_key="ml_http_idem",
            ts=now + 100,
        ),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "VALIDATED_PENDING_PROCESSING"
    assert body["assessment"]["local_xgb"]["available"] is True
    assert body["assessment"]["history_count"] == 3
    assert 0.0 <= body["assessment"]["local_xgb"]["score"] <= 1.0
    assert body["assessment"]["assessment_incomplete"] is True
    assert body["assessment"]["auto_settled"] is False
    assert body["assessment"]["recommended_level"] == "PENDING_REVIEW"


def test_http_client_cannot_inject_propagated_risk(api_ml_env):
    client, _, _, _ = api_ml_env
    payload = _signed_payload(
        txn_id="CLIENT_PROPAGATED_SCORE",
        nonce="client_prop_nonce",
        idempotency_key="client_prop_idem",
    )
    payload["propagated_risk_score"] = 0.99
    response = client.post("/transactions/ingest", json=payload)
    assert response.status_code == 422


def test_idempotent_retry_does_not_repeat_intervention_side_effect(api_ml_env, monkeypatch):
    client, _, _, _ = api_ml_env
    calls = []

    class CompletePredictor:
        def predict_risk(self, bank_id, account_token, context):
            return {
                "available": True,
                "assessment_incomplete": False,
                "risk_score": 0.8,
                "local_xgb": {"available": True, "score": 0.8},
            }

    class CountingPolicy:
        def recommend_action(self, account_token, risk_score, edges):
            calls.append(account_token)
            return {
                "simulated": False,
                "recommended_level": "VERIFY",
                "auto_settled": False,
                "edge_count": len(edges),
            }

    monkeypatch.setitem(INTEGRATION_HOOKS, "risk_predictor", CompletePredictor())
    monkeypatch.setitem(INTEGRATION_HOOKS, "intervention_policy", CountingPolicy())
    first = _signed_payload(
        txn_id="IDEMPOTENT_ML",
        nonce="idem_ml_nonce_1",
        idempotency_key="idem_ml_key",
    )
    second = _signed_payload(
        txn_id="IDEMPOTENT_ML",
        nonce="idem_ml_nonce_2",
        idempotency_key="idem_ml_key",
    )

    assert client.post("/transactions/ingest", json=first).status_code == 200
    retry = client.post("/transactions/ingest", json=second)
    assert retry.status_code == 200
    assert retry.json()["idempotent_replay"] is True
    assert len(calls) == 1


def test_benchmark_endpoint_supports_root_and_api_mounts(api_ml_env, monkeypatch, tmp_path):
    client, _, _, _ = api_ml_env
    report_path = tmp_path / "benchmark.json"
    report_path.write_text(
        json.dumps(
            {
                "results": [
                    {"model": "typology_rule", "pr_auc": 0.2},
                    {"model": "per_bank_xgboost", "pr_auc": 0.3},
                    {"model": "FedGraphSAGE", "pr_auc": 0.4},
                    {"model": "integrated_hybrid", "pr_auc": 0.5},
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("api.routers_infra.BENCHMARK_PATH", report_path)

    for path in ("/benchmarks", "/api/benchmarks"):
        response = client.get(path)
        assert response.status_code == 200
        payload = response.json()
        assert [row["name"] for row in payload["results"]] == [
            "Rule-Based",
            "XGBoost",
            "FedGraphSAGE",
            "Hybrid MuleTrace",
        ]
        assert payload["split_mode"] == "chronological"
        assert payload["funds_intercepted_pct"] is None


def test_replay_assesses_against_isolated_db_without_changing_primary_balances(
    api_ml_env, monkeypatch, tmp_path
):
    _, primary_dir, _, _ = api_ml_env
    replay_dir = app.state.replay_dir
    assert replay_dir is not None
    initialize_banking_databases(data_dir=replay_dir, use_fixture_only=True)
    now = int(time.time())
    _insert_history(
        replay_dir,
        txn_id="REPLAY_LOCAL_OUT",
        src_account="HDFC0000001",
        dst_account="HDFC0000002",
        ts=now - 5_000,
    )
    _insert_history(
        replay_dir,
        txn_id="REPLAY_LOCAL_IN",
        src_account="HDFC0000002",
        dst_account="HDFC0000001",
        ts=now - 4_000,
    )
    model_dir = tmp_path / "xgb"
    _train_test_model(model_dir)
    monkeypatch.setenv("MULETRACE_XGB_MODEL_DIR", str(model_dir))

    def account_state(data_dir: Path) -> tuple[int, int]:
        conn = get_bank_connection("HDFC", data_dir)
        try:
            row = conn.execute(
                "SELECT balance_paise, reserved_paise FROM accounts WHERE account_id = ?",
                ("HDFC0000001",),
            ).fetchone()
            return int(row["balance_paise"]), int(row["reserved_paise"])
        finally:
            conn.close()

    primary_before = account_state(primary_dir)
    replay_before = account_state(replay_dir)
    identity = AnalystIdentity("analyst_01", "ANALYST")

    step = run_replay(identity, mode="step", replay_dir=replay_dir)
    assert step["current_step"] == 1
    assert len(step["events_processed"]) == 1
    assessment = step["events_processed"][0]["assessment"]
    assert assessment["local_xgb"]["available"] is True
    assert 0.0 <= assessment["local_xgb"]["score"] <= 1.0
    assert "HDFC0000001" not in json.dumps(assessment)

    run = run_replay(identity, mode="run", max_events=5, replay_dir=replay_dir)
    assert run["current_step"] == 5
    assert len(run["events_processed"]) == 4
    assert run["remaining_events"] == 0
    assert account_state(primary_dir) == primary_before
    assert account_state(replay_dir) == replay_before

    reset = reset_replay(identity, replay_dir=replay_dir)
    assert reset["current_step"] == 0
    assert reset["remaining_events"] == 5
    assert account_state(primary_dir) == primary_before
