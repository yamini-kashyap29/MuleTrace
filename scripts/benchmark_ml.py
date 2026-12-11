"""Chronological, ring-disjoint evaluation of MuleTrace risk models.

Run with ``python scripts/benchmark_ml.py --accounts 2000``. The held-out
test partition is used once for reporting; hybrid weights are selected on
validation data. All generated inputs and labels are synthetic.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.metrics import average_precision_score

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mulenet import clean, config, evaluate, features, federated, graph, preprocess, simulate, weak
from mulenet.hybrid import DEFAULT_WEIGHTS, combine_risk
from mulenet.xgb_model import train_bank_xgb


def chronological_ring_split(accounts, transactions, train_fraction=0.60, validation_fraction=0.15):
    """Partition accounts by event-time cohorts without splitting planted rings."""
    if not 0 < train_fraction < 1 or not 0 < validation_fraction < 1:
        raise ValueError("split fractions must be between 0 and 1")
    if train_fraction + validation_fraction >= 1:
        raise ValueError("train and validation fractions must sum to less than 1")
    if accounts.account_id.duplicated().any():
        raise ValueError("accounts must have unique account_id values")

    events = pd.concat(
        [
            transactions[["src_account", "ts"]].rename(columns={"src_account": "account_id"}),
            transactions[["dst_account", "ts"]].rename(columns={"dst_account": "account_id"}),
        ],
        ignore_index=True,
    )
    latest = events.groupby("account_id")["ts"].max()
    opened = accounts.set_index("account_id")["opened_ts"]
    event_time = latest.reindex(opened.index).fillna(opened).astype(np.int64)
    ring_ids = accounts.set_index("account_id")["ring_id"].reindex(opened.index)

    groups = []
    assigned = set()
    for ring_id in pd.unique(ring_ids[ring_ids >= 0]):
        member_ids = ring_ids.index[ring_ids == ring_id]
        groups.append((int(event_time.loc[member_ids].max()), list(member_ids)))
        assigned.update(member_ids)
    for account_id in event_time.index:
        if account_id not in assigned:
            groups.append((int(event_time.loc[account_id]), [account_id]))
    groups.sort(key=lambda group: (group[0], min(group[1])))

    n_accounts = len(accounts)
    train_target = int(n_accounts * train_fraction)
    validation_target = int(n_accounts * (train_fraction + validation_fraction))
    partitions = {"train": [], "validation": [], "test": []}
    cutoffs = {"train": None, "validation": None, "test": None}
    assigned_count = 0
    for group_time, member_ids in groups:
        if assigned_count < train_target:
            name = "train"
        elif assigned_count < validation_target:
            name = "validation"
        else:
            name = "test"
        partitions[name].extend(member_ids)
        cutoffs[name] = group_time
        assigned_count += len(member_ids)

    if any(not members for members in partitions.values()):
        raise ValueError("chronological split produced an empty partition")
    result = {
        name: pd.Index(members)
        for name, members in partitions.items()
    }
    if not cutoffs["train"] <= cutoffs["validation"] <= cutoffs["test"]:
        raise RuntimeError("partition cutoffs are not chronological")
    return result, cutoffs


def _snapshot(accounts, transactions, cutoff, cfg):
    """Build features using only accounts/events visible at this cutoff."""
    visible_accounts = accounts.loc[accounts.opened_ts <= cutoff].copy()
    visible_ids = set(visible_accounts.account_id)
    visible_tx = transactions.loc[
        (transactions.ts <= cutoff)
        & transactions.src_account.isin(visible_ids)
        & transactions.dst_account.isin(visible_ids)
    ].copy()
    opened = visible_accounts.set_index("account_id").opened_ts
    src_open = visible_tx.src_account.map(opened)
    dst_open = visible_tx.dst_account.map(opened)
    visible_tx = visible_tx.loc[(visible_tx.ts >= src_open) & (visible_tx.ts >= dst_open)]
    frame = features.build(visible_tx, visible_accounts, cfg)
    return visible_accounts, visible_tx, frame


def _training_rule(train_features, train_banks):
    from mulenet.weak import (
        FT_PERCENTILE,
        MIN_BALANCE,
        MIN_FAST_OUT,
    )

    thresholds = {}
    for bank in pd.unique(train_banks):
        mask = train_banks.to_numpy() == bank
        bank_rows = train_features.iloc[np.flatnonzero(mask)]
        if len(bank_rows) < 50:
            continue
        thresholds[bank] = float(bank_rows.ft_total.quantile(FT_PERCENTILE))
    return thresholds, (MIN_BALANCE, MIN_FAST_OUT)


def _rule_scores(features_frame, banks, thresholds, rule_constants):
    min_balance, min_fast = rule_constants
    scores = pd.Series(0.0, index=features_frame.index, dtype=float)
    not_merchant = features_frame.get("is_merchant", pd.Series(0, index=features_frame.index)).eq(0)
    for bank in pd.unique(banks):
        if bank not in thresholds:
            continue
        high = thresholds[bank]
        selected = banks.eq(bank)
        scores.loc[selected] = (
            not_merchant.loc[selected]
            & (features_frame.loc[selected, "ft_total"] > high)
            & (features_frame.loc[selected, "ft_balance_at_max"] > min_balance)
            & (features_frame.loc[selected, "n_fast_out_1h"] >= min_fast)
        ).astype(float)
    return scores


def _train_xgb_models(features_frame, labels, banks, seed):
    models = {}
    elapsed = {}
    for bank in sorted(pd.unique(banks)):
        mask = banks.to_numpy() == bank
        X_bank = features_frame.loc[mask]
        y_bank = labels[mask]
        if np.unique(y_bank).size < 2:
            continue
        start = time.perf_counter()
        models[bank] = train_bank_xgb(
            str(bank),
            X_bank,
            y_bank,
            seed=seed,
        )
        elapsed[bank] = time.perf_counter() - start
    return models, elapsed


def _xgb_scores(models, features_frame, banks, target_ids):
    scores = pd.Series(np.nan, index=target_ids, dtype=float)
    for account_id in target_ids:
        bank = banks.loc[account_id]
        model = models.get(bank)
        if model is not None and account_id in features_frame.index:
            scores.loc[account_id] = model.predict_account(features_frame.loc[account_id])["score"]
    return scores


def _graph_evidence(model, g, target_ids):
    graph_scores = pd.Series(np.nan, index=target_ids, dtype=float)
    propagated = pd.Series(np.nan, index=target_ids, dtype=float)
    node_positions = {account_id: i for i, account_id in enumerate(g.node_ids)}
    target_set = set(target_ids)

    for bank in sorted(set(g.bank_of.tolist())):
        bank_graph, owned = graph.bank_view(g, bank)
        probabilities, _, _ = model.score(bank_graph.x, bank_graph.adj)
        probabilities = probabilities.cpu().numpy()
        bank_ids = g.node_ids[owned]
        for account_id in bank_ids:
            if account_id in target_set:
                graph_scores.loc[account_id] = probabilities[node_positions[account_id]]

        neighbors = [set() for _ in range(g.n)]
        src, dst = bank_graph.edge_index.cpu().numpy()
        for source, destination in zip(src, dst):
            if source != destination:
                neighbors[source].add(int(destination))
                neighbors[destination].add(int(source))
        for account_id in bank_ids:
            if account_id not in target_set:
                continue
            i = node_positions[account_id]
            if neighbors[i]:
                propagated.loc[account_id] = float(
                    np.mean(probabilities[list(neighbors[i])])
                )
    return graph_scores, propagated


def _report_metrics(name, scores, y, test_accounts, high_activity, alert_budget):
    scores = scores.reindex(test_accounts.index)
    score_values = scores.fillna(0.0).to_numpy(dtype=float)
    if np.unique(y).size != 2:
        raise ValueError(f"{name} test partition must contain both classes")
    k = max(1, int(len(y) * alert_budget))
    order = np.argsort(-score_values, kind="stable")[:k]
    flagged = np.zeros(len(y), dtype=bool)
    flagged[order] = True
    positives = y == 1
    negatives = ~positives
    ring_scores = pd.DataFrame(
        {
            "risk": score_values,
            "bank": test_accounts.bank.to_numpy(),
        },
        index=test_accounts.index,
    )
    ring_metadata = test_accounts.reset_index(names="account_id")
    eligible_high = high_activity.to_numpy(dtype=bool) & negatives
    return {
        "model": name,
        "n": int(len(y)),
        "positives": int(positives.sum()),
        "scored_coverage": float(scores.notna().mean()),
        "pr_auc": float(average_precision_score(y, score_values)),
        "recall@1%fpr": evaluate.recall_at_fpr(y, score_values, 0.01),
        "recall@5%fpr": evaluate.recall_at_fpr(y, score_values, 0.05),
        "precision@5%": float(positives[order].mean()),
        "recall@5%": float(positives[order].sum() / positives.sum()),
        "false_positive_rate@5%": float((flagged & negatives).sum() / negatives.sum()),
        "ring_recall@5%": evaluate.ring_recall(
            ring_scores, ring_metadata, alert_budget
        )["ring_recall"],
        "legitimate_high_activity": {
            "eligible_accounts": int(eligible_high.sum()),
            "false_positives": int((flagged & eligible_high).sum()),
            "false_positive_rate": (
                float((flagged & eligible_high).sum() / eligible_high.sum())
                if eligible_high.any()
                else None
            ),
        },
    }


def _select_hybrid_weights(validation_evidence, y_validation, banks):
    candidates = [
        DEFAULT_WEIGHTS,
        {"local_xgb": 0.65, "graph": 0.25, "propagated": 0.10},
        {"local_xgb": 0.35, "graph": 0.50, "propagated": 0.15},
        {"local_xgb": 0.50, "graph": 0.50, "propagated": 0.0},
    ]
    best_weights = candidates[0]
    best_ap = -1.0
    for weights in candidates:
        combined = combine_risk(
            validation_evidence["local_xgb"],
            validation_evidence["graph"],
            validation_evidence["propagated"],
            banks=banks,
            weights=weights,
        )
        values = combined.risk.fillna(0.0).to_numpy()
        ap = float(average_precision_score(y_validation, values))
        if ap > best_ap:
            best_ap, best_weights = ap, weights
    return dict(best_weights), best_ap


def run_benchmark(accounts_count=2000, rings_count=30, rounds=4, epochs=20):
    cfg = config.load()
    cfg.simulation.n_accounts = accounts_count
    cfg.simulation.n_rings = rings_count
    cfg.simulation.n_days = 45
    cfg.model.epochs = epochs
    cfg.federated.rounds = rounds
    cfg.federated.local_epochs = 2
    cfg.federated.clients = 4
    rng_seed = int(cfg.simulation.seed)

    accounts, raw_transactions = simulate.run(cfg)
    transactions, _ = clean.clean(raw_transactions, accounts, cfg)
    partitions, cutoffs = chronological_ring_split(
        accounts,
        transactions,
        train_fraction=1.0 - cfg.preprocess.val_size - cfg.preprocess.test_size,
        validation_fraction=cfg.preprocess.val_size,
    )

    snapshots = {}
    for name in ("train", "validation", "test"):
        snapshot = _snapshot(accounts, transactions, cutoffs[name], cfg)
        snapshots[name] = snapshot
        if not set(partitions[name]).issubset(snapshot[2].index):
            raise RuntimeError(f"{name} cohort contains accounts not visible at its cutoff")

    train_accounts, train_tx, train_all_features = snapshots["train"]
    train_ids = partitions["train"]
    train_features = train_all_features.loc[train_ids]
    train_meta = accounts.set_index("account_id").loc[train_ids]
    train_labels = train_meta.is_mule.to_numpy(dtype=int)
    train_banks = train_meta.bank

    feature_space = preprocess.FeatureSpace(cfg).fit(train_features)
    train_graph = graph.build(train_tx, train_all_features, train_accounts, feature_space)
    train_pos, train_neg = weak.seeds(train_features, train_banks.to_numpy())
    graph_pos = np.zeros(train_graph.n, dtype=bool)
    graph_neg = np.zeros(train_graph.n, dtype=bool)
    train_positions = {account_id: i for i, account_id in enumerate(train_graph.node_ids)}
    for account_id, is_pos, is_neg in zip(train_ids, train_pos, train_neg):
        position = train_positions[account_id]
        graph_pos[position] = is_pos
        graph_neg[position] = is_neg
    if not graph_pos.any():
        raise ValueError("training cohort produced no weak positive seeds for FedGraphSAGE")
    prior = weak.estimate_prior(train_pos)

    start = time.perf_counter()
    fed_model, transcript = federated.run(
        train_graph,
        cfg,
        graph_pos,
        graph_neg,
        prior,
        seed=rng_seed,
        verbose=False,
    )
    fed_training_seconds = time.perf_counter() - start

    start = time.perf_counter()
    xgb_models, xgb_training_seconds_by_bank = _train_xgb_models(
        train_features,
        train_labels,
        train_banks,
        rng_seed,
    )
    xgb_training_seconds = time.perf_counter() - start
    if not xgb_models:
        raise ValueError("no per-bank XGBoost model could be trained from the training cohort")

    train_rule_thresholds, rule_constants = _training_rule(train_features, train_banks)
    bank_series_by_partition = {}
    evidence_by_partition = {}
    rule_by_partition = {}
    inference_seconds = {}
    labels_by_partition = {}
    metas_by_partition = {}
    features_by_partition = {}

    for name in ("validation", "test"):
        visible_accounts, visible_tx, visible_features = snapshots[name]
        ids = partitions[name]
        meta = accounts.set_index("account_id").loc[ids]
        labels = meta.is_mule.to_numpy(dtype=int)
        bank_series_by_partition[name] = meta.bank
        labels_by_partition[name] = labels
        metas_by_partition[name] = meta
        feature_subset = visible_features.loc[ids]
        features_by_partition[name] = feature_subset

        start = time.perf_counter()
        xgb_scores = _xgb_scores(xgb_models, visible_features, meta.bank, ids)
        xgb_inference_seconds = time.perf_counter() - start

        start = time.perf_counter()
        graph_object = graph.build(visible_tx, visible_features, visible_accounts, feature_space)
        graph_scores, propagated_scores = _graph_evidence(fed_model, graph_object, ids)
        graph_inference_seconds = time.perf_counter() - start
        inference_seconds[name] = {
            "local_xgb": xgb_inference_seconds,
            "graph_and_propagation": graph_inference_seconds,
        }
        evidence_by_partition[name] = {
            "local_xgb": xgb_scores,
            "graph": graph_scores,
            "propagated": propagated_scores,
        }
        start = time.perf_counter()
        rule_by_partition[name] = _rule_scores(
            feature_subset,
            meta.bank,
            train_rule_thresholds,
            rule_constants,
        )
        inference_seconds[name]["rule"] = time.perf_counter() - start

    selected_weights, validation_pr_auc = _select_hybrid_weights(
        evidence_by_partition["validation"],
        labels_by_partition["validation"],
        bank_series_by_partition["validation"],
    )

    test_ids = partitions["test"]
    test_evidence = evidence_by_partition["test"]
    test_banks = bank_series_by_partition["test"]
    start = time.perf_counter()
    xgb_only = combine_risk(
        local_scores=test_evidence["local_xgb"],
        banks=test_banks,
        weights={"local_xgb": 1.0},
    ).risk
    graph_only = combine_risk(
        graph_scores=test_evidence["graph"],
        banks=test_banks,
        weights={"graph": 1.0},
    ).risk
    integrated = combine_risk(
        test_evidence["local_xgb"],
        test_evidence["graph"],
        test_evidence["propagated"],
        banks=test_banks,
        weights=selected_weights,
    )
    fusion_seconds = time.perf_counter() - start
    scores_to_evaluate = {
        "typology_rule": rule_by_partition["test"],
        "per_bank_xgboost": xgb_only,
        "FedGraphSAGE": graph_only,
        "integrated_hybrid": integrated.risk,
    }

    test_accounts = metas_by_partition["test"].copy()
    test_accounts.index.name = "account_id"
    train_activity_cutoff = float(train_features.ft_total.quantile(0.95))
    high_activity = features_by_partition["test"].ft_total >= train_activity_cutoff
    results = [
        _report_metrics(
            name,
            score,
            labels_by_partition["test"],
            test_accounts,
            high_activity,
            cfg.scoring.alert_budget,
        )
        for name, score in scores_to_evaluate.items()
    ]
    inference_seconds["test"]["hybrid_fusion"] = fusion_seconds

    ring_members = accounts.set_index("account_id").ring_id
    ring_sets = {
        name: set(ring_members.reindex(ids).loc[lambda values: values >= 0].to_numpy())
        for name, ids in partitions.items()
    }
    if ring_sets["train"] & ring_sets["validation"] or ring_sets["train"] & ring_sets["test"] or ring_sets["validation"] & ring_sets["test"]:
        raise RuntimeError("planted ring members leaked across data partitions")

    return {
        "protocol": {
            "synthetic_only": True,
            "cutoffs_unix_seconds": cutoffs,
            "features_use_only_events_at_or_before_each_partition_cutoff": True,
            "feature_space_and_rule_thresholds_fit_on_training_partition_only": True,
            "ring_ids_disjoint_across_partitions": True,
            "test_labels_used_for_training_or_weight_selection": False,
            "graph_evaluation": "GraphSAGE is trained on training-cutoff graph and evaluated on bank-local graphs at validation/test cutoffs.",
            "hybrid_weights": selected_weights,
            "hybrid_validation_pr_auc": validation_pr_auc,
            "hybrid_scaling": "Each evidence source is percentile-ranked within bank; available source weights are renormalized.",
            "rank_scores_are_calibrated_probabilities": False,
            "alert_budget": cfg.scoring.alert_budget,
            "high_activity_definition": "Test legitimate accounts with ft_total at or above the training-cohort 95th percentile.",
            "fedavg_records_exchanged": int(sum(item["records_exchanged"] for item in transcript)),
            "fund_interception": None,
            "fund_interception_note": "Not measured; the fund-tracing track is not integrated into this benchmark.",
        },
        "split_sizes": {name: len(ids) for name, ids in partitions.items()},
        "training_seconds": {
            "per_bank_xgboost": xgb_training_seconds,
            "per_bank_xgboost_by_bank": xgb_training_seconds_by_bank,
            "FedGraphSAGE": fed_training_seconds,
        },
        "results": [
            {
                **result,
                "latency": {
                    "elapsed_seconds": inference_seconds["test"][
                        {
                            "typology_rule": "rule",
                            "per_bank_xgboost": "local_xgb",
                            "FedGraphSAGE": "graph_and_propagation",
                            "integrated_hybrid": "local_xgb",
                        }[result["model"]]
                    ] + (
                        inference_seconds["test"]["graph_and_propagation"]
                        + inference_seconds["test"]["hybrid_fusion"]
                        if result["model"] == "integrated_hybrid"
                        else 0.0
                    ),
                    "test_accounts": len(test_ids),
                    "milliseconds_per_test_account": 1000.0 * (
                        inference_seconds["test"][
                            {
                                "typology_rule": "rule",
                                "per_bank_xgboost": "local_xgb",
                                "FedGraphSAGE": "graph_and_propagation",
                                "integrated_hybrid": "local_xgb",
                            }[result["model"]]
                        ] + (
                            inference_seconds["test"]["graph_and_propagation"]
                            + inference_seconds["test"]["hybrid_fusion"]
                            if result["model"] == "integrated_hybrid"
                            else 0.0
                        )
                    ) / len(test_ids),
                },
            }
            for result in results
        ],
        "inference_seconds": inference_seconds["test"],
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--accounts", type=int, default=2000)
    parser.add_argument("--rings", type=int, default=30)
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--epochs", type=int, default=20)
    parser.add_argument("--output", default="artifacts/b3_benchmark.json")
    args = parser.parse_args()

    result = run_benchmark(args.accounts, args.rings, args.rounds, args.epochs)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()