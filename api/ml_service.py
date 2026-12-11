"""Bank-local XGBoost inference for transaction assessments."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from xgboost.core import XGBoostError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from api.db import get_bank_connection  # noqa: E402
from mulenet import config, features  # noqa: E402
from mulenet.privacy import SUPPORTED_BANKS  # noqa: E402
from mulenet.xgb_model import BankXGBModel  # noqa: E402

MODEL_DIR_ENV = "MULETRACE_XGB_MODEL_DIR"
DEFAULT_MODEL_DIR = ROOT / "artifacts" / "xgb"
MIN_COMPLETED_HISTORY_TRANSACTIONS = 2
STATIC_FEATURES_REQUIRING_LOCAL_METADATA = frozenset(
    {"kyc_score", "account_age_days", "age_at_first_txn_days"}
)
COMPLETED_STATUS_SQL = """
    status IN ('HISTORICAL_SEED', 'SETTLED')
    AND (status = 'HISTORICAL_SEED' OR settled_ts IS NOT NULL)
    AND (settled_ts IS NULL OR settled_ts < ?)
"""


@dataclass(frozen=True)
class LocalFeatureSnapshot:
    feature_row: dict[str, float]
    missing_features: tuple[str, ...]
    feature_coverage: float
    history_count: int


def model_directory() -> Path:
    """Return the configured model directory without creating it."""
    return Path(os.environ.get(MODEL_DIR_ENV, DEFAULT_MODEL_DIR))


def _read_local_history(
    bank_id: str,
    account_token: str,
    prediction_cutoff: int,
    data_dir: str | Path | None,
) -> tuple[str | None, list[sqlite3.Row]]:
    if bank_id not in SUPPORTED_BANKS:
        raise ValueError(f"Unsupported bank_id '{bank_id}'.")
    if isinstance(prediction_cutoff, bool) or not isinstance(prediction_cutoff, int) or prediction_cutoff < 0:
        raise ValueError("prediction_cutoff must be a non-negative integer.")

    conn = get_bank_connection(bank_id, data_dir=data_dir)
    try:
        account = conn.execute(
            "SELECT account_id FROM accounts WHERE account_token = ? AND bank_id = ?",
            (account_token, bank_id),
        ).fetchone()
        if account is None:
            return None, []

        account_id = str(account["account_id"])
        rows = conn.execute(
            f"""
            SELECT txn_id, src_bank, dst_bank, src_account, dst_account,
                   amount_paise, channel, timestamp, status, settled_ts
            FROM transactions
            WHERE timestamp < ?
              AND {COMPLETED_STATUS_SQL}
              AND (src_account = ? OR dst_account = ?)
            ORDER BY timestamp, txn_id
            """,
            (prediction_cutoff, prediction_cutoff, account_id, account_id),
        ).fetchall()
        return account_id, rows
    finally:
        conn.close()


def build_local_feature_snapshot(
    bank_id: str,
    account_token: str,
    prediction_cutoff: int,
    feature_columns: list[str],
    *,
    data_dir: str | Path | None = None,
) -> LocalFeatureSnapshot | None:
    """Build the B1 feature row from completed, bank-local history only."""
    account_id, rows = _read_local_history(
        bank_id, account_token, prediction_cutoff, data_dir
    )
    if account_id is None:
        return None

    missing_features = set(feature_columns) & STATIC_FEATURES_REQUIRING_LOCAL_METADATA
    if not rows:
        return LocalFeatureSnapshot(
            feature_row={},
            missing_features=tuple(sorted(missing_features | set(feature_columns))),
            feature_coverage=0.0,
            history_count=0,
        )

    transactions = pd.DataFrame(
        [
            {
                "src_account": str(row["src_account"]),
                "dst_account": str(row["dst_account"]),
                "ts": int(row["timestamp"]),
                "amount_inr": int(row["amount_paise"]) / 100.0,
                "channel": str(row["channel"]),
            }
            for row in rows
        ],
        columns=["src_account", "dst_account", "ts", "amount_inr", "channel"],
    )

    local_accounts: dict[str, dict[str, Any]] = {
        account_id: {
            "account_id": account_id,
            "bank": bank_id,
            "kind": None,
            "kyc_score": np.nan,
            "opened_ts": np.nan,
        }
    }
    for row in rows:
        for ref, peer_bank in (
            (str(row["src_account"]), str(row["src_bank"])),
            (str(row["dst_account"]), str(row["dst_bank"])),
        ):
            if ref not in local_accounts:
                local_accounts[ref] = {
                    "account_id": ref,
                    "bank": peer_bank,
                    "kind": None,
                    "kyc_score": np.nan,
                    "opened_ts": np.nan,
                }

    account_frame = pd.DataFrame(local_accounts.values())
    frame = features.build(transactions, account_frame, config.load())
    if account_id not in frame.index:
        return LocalFeatureSnapshot(
            feature_row={},
            missing_features=tuple(sorted(missing_features | set(feature_columns))),
            feature_coverage=0.0,
            history_count=len(rows),
        )

    row = frame.loc[account_id]
    missing = set(missing_features)
    feature_row: dict[str, float] = {}
    for column in feature_columns:
        if column not in row.index:
            if column.startswith("ch_"):
                feature_row[column] = 0.0
                continue
            missing.add(column)
            continue
        value = row[column]
        if pd.isna(value) or not np.isfinite(float(value)):
            missing.add(column)
            continue
        feature_row[column] = float(value)

    coverage = (
        (len(feature_columns) - len(missing)) / len(feature_columns)
        if feature_columns
        else 0.0
    )
    return LocalFeatureSnapshot(
        feature_row=feature_row,
        missing_features=tuple(sorted(missing)),
        feature_coverage=float(np.clip(coverage, 0.0, 1.0)),
        history_count=len(rows),
    )


def _unavailable_assessment(
    bank_id: str,
    account_token: str,
    reason: str,
    *,
    missing_features: list[str] | None = None,
    feature_coverage: float | None = None,
    history_count: int | None = None,
    propagated_score: float | None = None,
) -> dict[str, Any]:
    propagated_available = propagated_score is not None
    return {
        "available": False,
        "bank_id": bank_id,
        "account_token": account_token,
        "risk_score": None,
        "local_xgb": {"available": False, "score": None, "reason": reason},
        "graph": {"available": False, "score": None, "reason": "model_not_configured"},
        "propagated": {
            "available": propagated_available,
            "score": propagated_score,
            "reason": None if propagated_available else "not_supplied_by_trusted_context",
        },
        "evidence_sources": ["propagated"] if propagated_available else [],
        "missing_features": missing_features,
        "feature_coverage": feature_coverage,
        "assessment_incomplete": True,
        "approved_reason_codes": [],
        "history_count": history_count,
        "unavailable_reason": reason,
    }


def assess_account(
    bank_id: str,
    account_token: str,
    prediction_cutoff: int,
    *,
    data_dir: str | Path | None = None,
    propagated_score: float | None = None,
    include_shap: bool = False,
) -> dict[str, Any]:
    """Return explicit local, graph, and propagated evidence without side effects."""
    if propagated_score is not None and (
        isinstance(propagated_score, bool)
        or not isinstance(propagated_score, (int, float))
        or not np.isfinite(float(propagated_score))
        or not 0.0 <= float(propagated_score) <= 1.0
    ):
        return _unavailable_assessment(
            bank_id, account_token, "invalid_trusted_propagated_score"
        )
    propagated = float(propagated_score) if propagated_score is not None else None

    try:
        model = BankXGBModel.load(model_directory(), bank_id)
        if model.bank_id != bank_id:
            return _unavailable_assessment(
                bank_id, account_token, "model_bank_mismatch"
            )
    except FileNotFoundError:
        return _unavailable_assessment(
            bank_id, account_token, "model_unavailable", propagated_score=propagated
        )
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        json.JSONDecodeError,
        XGBoostError,
    ):
        return _unavailable_assessment(
            bank_id, account_token, "model_load_failed", propagated_score=propagated
        )

    try:
        snapshot = build_local_feature_snapshot(
            bank_id,
            account_token,
            prediction_cutoff,
            model.feature_columns,
            data_dir=data_dir,
        )
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return _unavailable_assessment(
            bank_id, account_token, "feature_extraction_failed",
            propagated_score=propagated,
        )
    if snapshot is None:
        return _unavailable_assessment(
            bank_id, account_token, "account_not_found", propagated_score=propagated
        )

    if snapshot.history_count < MIN_COMPLETED_HISTORY_TRANSACTIONS:
        return _unavailable_assessment(
            bank_id,
            account_token,
            "insufficient_completed_history",
            missing_features=list(snapshot.missing_features),
            feature_coverage=snapshot.feature_coverage,
            history_count=snapshot.history_count,
            propagated_score=propagated,
        )

    try:
        local_score = float(model.predict_account(snapshot.feature_row)["score"])
    except (ValueError, TypeError, RuntimeError, XGBoostError):
        return _unavailable_assessment(
            bank_id,
            account_token,
            "inference_failed",
            missing_features=list(snapshot.missing_features),
            feature_coverage=snapshot.feature_coverage,
            history_count=snapshot.history_count,
            propagated_score=propagated,
        )

    reasons: list[dict[str, str]] = []
    explanation: dict[str, Any] | None = None
    shap_error: str | None = None
    try:
        explanation = model.explain_account_shap(snapshot.feature_row)
        reasons = model.approved_reason_codes(explanation)
    except (
        ImportError,
        KeyError,
        RuntimeError,
        TypeError,
        ValueError,
        AttributeError,
        XGBoostError,
    ):
        shap_error = "explanation_unavailable"

    evidence_sources = ["local_xgb"]
    if propagated is not None:
        evidence_sources.append("propagated")
    graph_available = False
    assessment_incomplete = bool(
        not graph_available or snapshot.missing_features or propagated is None or shap_error
    )
    result: dict[str, Any] = {
        "available": True,
        "bank_id": bank_id,
        "account_token": account_token,
        "risk_score": local_score,
        "risk_score_type": "uncalibrated_xgboost_predict_proba",
        "local_xgb": {
            "available": True,
            "score": local_score,
            "score_type": "uncalibrated_xgboost_predict_proba",
            "reason": None,
        },
        "graph": {
            "available": graph_available,
            "score": None,
            "reason": None if graph_available else "model_not_configured",
        },
        "propagated": {
            "available": propagated is not None,
            "score": propagated,
            "reason": None if propagated is not None else "not_supplied_by_trusted_context",
        },
        "evidence_sources": evidence_sources,
        "missing_features": list(snapshot.missing_features),
        "feature_coverage": snapshot.feature_coverage,
        "assessment_incomplete": assessment_incomplete,
        "approved_reason_codes": reasons,
        "history_count": snapshot.history_count,
    }
    result["shap_available"] = explanation is not None
    if shap_error:
        result["shap_unavailable_reason"] = shap_error
    if include_shap:
        result["shap"] = explanation
    return result


class ModelRiskAdapter:
    """RiskPredictorPort implementation backed by per-bank XGBoost models."""

    def predict_risk(
        self, bank_id: str, account_token: str, context: dict[str, Any]
    ) -> dict[str, Any]:
        cutoff = context.get("prediction_cutoff")
        if isinstance(cutoff, bool) or not isinstance(cutoff, int):
            return _unavailable_assessment(
                bank_id, account_token, "prediction_cutoff_unavailable"
            )
        return assess_account(
            bank_id,
            account_token,
            cutoff,
            data_dir=context.get("data_dir"),
            propagated_score=context.get("propagated_risk_score"),
        )
