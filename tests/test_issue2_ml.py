import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mulenet import config, preprocess
from mulenet.xgb_model import BankXGBModel, train_bank_xgb


def _toy_features(n=120):
    return pd.DataFrame(
        {
            "ft_total": np.linspace(10, 1000, n),
            "n_fast_out_1h": np.arange(n) % 6,
            "bank": ["HDFC" if i % 2 == 0 else "ICIC" for i in range(n)],
        }
    )


def test_chronological_split_is_disjoint():
    cfg = config.load()
    timestamps = np.arange(120) * 3600
    y = np.array([1 if i % 11 == 0 else 0 for i in range(120)])
    ring_ids = np.arange(120) % 12
    tr, va, te = preprocess.chronological_split(
        pd.Index([f"A{i}" for i in range(120)]),
        timestamps,
        y,
        cfg,
        ring_ids=ring_ids,
    )
    assert tr.size and va.size and te.size
    assert not set(tr) & set(va)
    assert not set(tr) & set(te)
    assert not set(va) & set(te)


def test_xgb_bank_training_and_missing_history(tmp_path):
    features = _toy_features()
    y = np.array([1 if i % 13 == 0 else 0 for i in range(len(features))])
    tr = np.arange(0, 90)
    model = train_bank_xgb("HDFC", features.iloc[tr], y[tr], train_indices=np.arange(90))

    result = model.predict_account(
        {"ft_total": 500.0, "n_fast_out_1h": 4},
    )
    assert result["bank_id"] == "HDFC"
    assert 0.0 <= result["score"] <= 1.0

    missing = model.predict_account({})
    assert 0.0 <= missing["score"] <= 1.0

    model.save(tmp_path)
    reloaded = BankXGBModel.load(tmp_path, "HDFC")
    assert reloaded.predict_account(
        {"ft_total": 500.0, "n_fast_out_1h": 4}
    )["score"] == pytest.approx(
        result["score"],
        abs=1e-6,
    )


def test_shap_explanation_additivity_and_approved_reasons():
    features = _toy_features()
    y = np.array([1 if i % 13 == 0 else 0 for i in range(len(features))])
    model = train_bank_xgb("HDFC", features, y, seed=3)
    row = {"ft_total": 900.0, "n_fast_out_1h": 5}

    explanation = model.explain_account_shap(row)
    assert explanation["base_value"] + sum(
        item["contribution"] for item in explanation["contributions"]
    ) == pytest.approx(explanation["raw_margin"], abs=1e-4)

    reasons = model.approved_reason_codes(explanation)
    assert all(set(reason) == {"code", "direction"} for reason in reasons)
    assert all(reason["code"].isupper() for reason in reasons)
