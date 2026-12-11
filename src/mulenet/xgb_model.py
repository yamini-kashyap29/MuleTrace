"""Per-bank XGBoost training and deterministic account inference."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import numpy as np
import pandas as pd
from xgboost import XGBClassifier

APPROVED_REASON_CODES = {
    "ft_total": "HIGH_WINDOWED_FLOW_THROUGH",
    "ft_max": "LARGE_WINDOWED_FLOW",
    "ft_buckets": "REPEATED_FLOW_THROUGH",
    "n_fast_out_1h": "RAPID_FORWARDING",
    "n_fast_out_10m": "VERY_RAPID_FORWARDING",
    "tight_passthrough_n": "CLOSE_IN_OUT_MATCH",
    "hold_median": "SHORT_HOLDING_TIME",
    "hold_min": "SHORT_HOLDING_TIME",
    "cross_bank_ratio": "CROSS_BANK_ACTIVITY",
    "account_age_days": "RECENT_ACCOUNT_ACTIVITY",
    "age_at_first_txn_days": "RECENT_ACCOUNT_ACTIVITY",
    "txn_per_active_day": "HIGH_TRANSACTION_VELOCITY",
    "night_ratio": "UNUSUAL_HOUR_ACTIVITY",
}


@dataclass
class BankXGBModel:
    bank_id: str
    model: XGBClassifier
    feature_columns: list[str]
    threshold: float = 0.5

    def _feature_frame(self, feature_row: dict | pd.Series) -> pd.DataFrame:
        row = feature_row.to_dict() if isinstance(feature_row, pd.Series) else dict(feature_row)
        values = {}
        for column in self.feature_columns:
            value = row.get(column, 0.0)
            if value is None or pd.isna(value):
                value = 0.0
            value = float(value)
            if not np.isfinite(value):
                raise ValueError(f"Feature '{column}' must be finite")
            values[column] = value
        return pd.DataFrame([values], columns=self.feature_columns)

    def predict_account(self, feature_row: dict | pd.Series) -> dict:
        X = self._feature_frame(feature_row)
        proba = float(self.model.predict_proba(X)[0, 1])
        return {
            "bank_id": self.bank_id,
            "score": float(np.clip(proba, 0.0, 1.0)),
            "threshold": self.threshold,
            "recommended": bool(proba >= self.threshold),
        }

    def explain_account_shap(self, feature_row: dict | pd.Series) -> dict:
        """Return local-only TreeSHAP details on the raw-margin scale."""
        import shap

        X = self._feature_frame(feature_row)
        explainer = shap.TreeExplainer(self.model, model_output="raw")
        values = np.asarray(explainer.shap_values(X), dtype=float).reshape(-1)
        base = float(np.asarray(explainer.expected_value).reshape(-1)[0])
        margin = float(self.model.predict(X, output_margin=True)[0])
        if not np.isclose(base + values.sum(), margin, rtol=1e-4, atol=1e-4):
            raise RuntimeError("SHAP contributions do not add up to the raw model margin")

        contributions = [
            {
                "feature": column,
                "value": float(X.iloc[0][column]),
                "contribution": float(contribution),
                "direction": "increases_risk" if contribution > 0 else "decreases_risk",
            }
            for column, contribution in zip(self.feature_columns, values)
        ]
        contributions.sort(key=lambda item: abs(item["contribution"]), reverse=True)
        return {
            "bank_id": self.bank_id,
            "base_value": base,
            "raw_margin": margin,
            "contributions": contributions,
        }

    @staticmethod
    def approved_reason_codes(explanation: dict, limit: int = 3) -> list[dict]:
        """Return allowlisted reason codes without local feature values."""
        if limit < 1:
            raise ValueError("limit must be positive")
        codes = []
        seen = set()
        for item in explanation["contributions"]:
            code = APPROVED_REASON_CODES.get(item["feature"])
            if (
                code
                and item["contribution"] > 0
                and code not in seen
            ):
                codes.append({"code": code, "direction": "increases_risk"})
                seen.add(code)
                if len(codes) == limit:
                    break
        return codes

    def save(self, directory: str | Path) -> tuple[Path, Path]:
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        model_path = directory / f"xgb_{self.bank_id}.json"
        meta_path = directory / f"xgb_{self.bank_id}.meta.json"
        self.model.save_model(model_path)
        meta_path.write_text(
            json.dumps(
                {
                    "bank_id": self.bank_id,
                    "feature_columns": self.feature_columns,
                    "threshold": self.threshold,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return model_path, meta_path

    @classmethod
    def load(cls, directory: str | Path, bank_id: str) -> "BankXGBModel":
        directory = Path(directory)
        meta_path = directory / f"xgb_{bank_id}.meta.json"
        model_path = directory / f"xgb_{bank_id}.json"
        if not meta_path.exists() or not model_path.exists():
            raise FileNotFoundError(f"No XGBoost model for bank {bank_id}")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        model = XGBClassifier()
        model.load_model(model_path)
        return cls(
            bank_id=str(meta["bank_id"]),
            model=model,
            feature_columns=list(meta["feature_columns"]),
            threshold=float(meta["threshold"]),
        )


def numeric_feature_columns(features: pd.DataFrame) -> list[str]:
    return [
        column
        for column in features.select_dtypes(include=[np.number]).columns
        if not column.lower().startswith("is_")
    ]


def train_bank_xgb(
    bank_id: str,
    features: pd.DataFrame,
    y: Iterable[int],
    *,
    train_indices: Iterable[int] | None = None,
    seed: int = 7,
) -> BankXGBModel:
    """Train one isolated XGBoost model for one bank."""
    feature_columns = numeric_feature_columns(features)
    X = features.reindex(columns=feature_columns).replace([np.inf, -np.inf], np.nan).fillna(0.0)
    y_array = np.asarray(list(y) if not isinstance(y, np.ndarray) else y, dtype=int)
    if len(X) != len(y_array):
        raise ValueError("features and y must have the same length")

    if train_indices is None:
        train_indices = np.arange(len(X))
    train_indices = np.asarray(list(train_indices), dtype=np.int64)
    X_train = X.iloc[train_indices]
    y_train = y_array[train_indices]
    positives = int(y_train.sum())
    negatives = int(len(y_train) - positives)
    if positives == 0 or negatives == 0:
        raise ValueError(
            f"Bank {bank_id} training partition needs both positive and negative examples"
        )

    scale_pos_weight = negatives / positives
    model = XGBClassifier(
        n_estimators=300,
        max_depth=5,
        learning_rate=0.05,
        subsample=0.9,
        colsample_bytree=0.9,
        objective="binary:logistic",
        eval_metric="aucpr",
        scale_pos_weight=scale_pos_weight,
        random_state=seed,
        n_jobs=1,
    )
    model.fit(X_train, y_train)
    return BankXGBModel(bank_id=bank_id, model=model, feature_columns=feature_columns)


def predict_account(
    bank_id: str,
    feature_row: dict | pd.Series,
    model_directory: str | Path,
) -> dict:
    """Load and invoke a bank-local XGBoost model for account scoring."""
    return BankXGBModel.load(model_directory, bank_id).predict_account(feature_row)
