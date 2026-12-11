import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mulenet.hybrid import combine_risk
from scripts.benchmark_ml import chronological_ring_split


def test_hybrid_renormalizes_available_evidence_and_marks_unscored():
    local = pd.Series([0.9, 0.2, np.nan], index=["A", "B", "C"])
    graph = pd.Series([0.1, 0.8, np.nan], index=["A", "B", "C"])
    banks = pd.Series(["HDFC", "HDFC", "HDFC"], index=["A", "B", "C"])

    result = combine_risk(local, graph, banks=banks)

    assert result.loc["A", "risk"] == pytest.approx((0.5 * 1.0 + 0.35 * 0.5) / 0.85)
    assert result.loc["A", "status"] == "scored"
    assert result.loc["C", "status"] == "no_evidence"
    assert pd.isna(result.loc["C", "risk"])


def test_hybrid_rejects_out_of_range_evidence():
    with pytest.raises(ValueError, match="between 0 and 1"):
        combine_risk(local_scores=pd.Series([1.2], index=["A"]))


def test_chronological_split_keeps_ring_members_together():
    accounts = pd.DataFrame(
        {
            "account_id": [f"A{i}" for i in range(20)],
            "opened_ts": np.arange(20) * 100,
            "ring_id": [-1, -1, 1, 1, -1, -1, 2, 2, -1, -1, 3, 3, -1, -1, 4, 4, -1, -1, 5, 5],
        }
    )
    transactions = pd.DataFrame(
        {
            "src_account": accounts.account_id[:-1].to_numpy(),
            "dst_account": accounts.account_id[1:].to_numpy(),
            "ts": np.arange(1, 20) * 100,
        }
    )

    partitions, cutoffs = chronological_ring_split(
        accounts,
        transactions,
        train_fraction=0.5,
        validation_fraction=0.2,
    )

    assert not set(partitions["train"]) & set(partitions["validation"])
    assert not set(partitions["train"]) & set(partitions["test"])
    assert not set(partitions["validation"]) & set(partitions["test"])
    ring_partitions = {}
    for name, ids in partitions.items():
        for ring_id in accounts.set_index("account_id").loc[ids, "ring_id"]:
            if ring_id >= 0:
                ring_partitions.setdefault(ring_id, set()).add(name)
    assert all(len(names) == 1 for names in ring_partitions.values())
    assert cutoffs["train"] <= cutoffs["validation"] <= cutoffs["test"]
