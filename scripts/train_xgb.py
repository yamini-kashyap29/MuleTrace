"""Reproducible per-bank XGBoost training on synthetic cutoff-aware snapshots."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mulenet import config, preprocess, simulate, clean, features
from mulenet.xgb_model import train_bank_xgb


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--accounts", type=int, default=2000)
    parser.add_argument("--output", default="artifacts/xgb")
    args = parser.parse_args()

    cfg = config.load()
    cfg.simulation.n_accounts = args.accounts
    accounts, raw_transactions = simulate.run(cfg)
    transactions, _ = clean.clean(raw_transactions, accounts, cfg)
    tx_cutoff_times = np.quantile(
        transactions["ts"].to_numpy(dtype=np.int64),
        [0.25, 0.50, 0.75, 1.00],
    ).astype(np.int64)

    latest_by_account = (
        pd.concat(
            [
                transactions[["src_account", "ts"]].rename(columns={"src_account": "account_id"}),
                transactions[["dst_account", "ts"]].rename(columns={"dst_account": "account_id"}),
            ],
            ignore_index=True,
        )
        .groupby("account_id")["ts"]
        .max()
    )
    account_meta = accounts.set_index("account_id")
    latest_ts = latest_by_account.reindex(account_meta.index).fillna(account_meta.opened_ts).astype(np.int64)

    snapshot_frames = []
    snapshot_times = []
    previous_cutoff = -1
    for cutoff in tx_cutoff_times:
        snapshot_ids = account_meta.index[
            (latest_ts.to_numpy() > previous_cutoff) & (latest_ts.to_numpy() <= cutoff)
        ]
        if snapshot_ids.empty:
            previous_cutoff = int(cutoff)
            continue
        snapshot_transactions = transactions[transactions["ts"] <= cutoff]
        snapshot = features.build(snapshot_transactions, accounts, cfg)
        snapshot_frames.append(snapshot.loc[snapshot_ids].copy())
        snapshot_times.append(latest_ts.loc[snapshot_ids].to_numpy(dtype=np.int64))
        previous_cutoff = int(cutoff)

    feature_table = pd.concat(snapshot_frames)
    timestamps = np.concatenate(snapshot_times)
    account_meta = accounts.set_index("account_id")
    y = account_meta.reindex(feature_table.index).is_mule.fillna(0).to_numpy(dtype=int)
    ring_ids = account_meta.reindex(feature_table.index).ring_id.fillna(-1).to_numpy(dtype=int)

    tr, va, te = preprocess.chronological_split(
        feature_table.index,
        timestamps,
        y,
        cfg,
        ring_ids=ring_ids,
    )
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    for bank_id in sorted(account_meta.bank.unique()):
        bank_account_ids = account_meta.index[account_meta.bank == bank_id]
        bank_positions = feature_table.index.get_indexer(bank_account_ids)
        bank_positions = bank_positions[bank_positions >= 0]
        bank_train = np.array([position for position in tr if position in set(bank_positions)], dtype=np.int64)
        if len(bank_train) == 0:
            continue
        try:
            local = feature_table.iloc[bank_positions]
            local_y = y[bank_positions]
            local_positions = np.array(
                [i for i, position in enumerate(bank_positions) if position in set(bank_train)],
                dtype=np.int64,
            )
            model = train_bank_xgb(bank_id, local, local_y, train_indices=local_positions)
            model.save(output)
        except ValueError as exc:
            print(f"{bank_id}: skipped - {exc}")

    manifest = {
        "accounts": int(len(feature_table)),
        "train": int(len(tr)),
        "validation": int(len(va)),
        "test": int(len(te)),
        "model_directory": str(output),
    }
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
