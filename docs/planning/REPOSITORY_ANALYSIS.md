# MuleNet Existing Implementation Audit & README Comparison

**Scope:** Line-by-line source inspection of `src/mulenet/`, `api/`, `dashboard/src/`, `scripts/`, `tests/`, `config.yaml`, and `README.md`.  
**Original License & Attribution:** MIT License — `Copyright (c) 2026 Bhuvan Patyal` (`LICENSE`). Must be preserved across all MuleTrace planning, code, and documentation.

> **Note on Attached/Referenced READMEs:** The repository contains `README.md` (the original MuleNet README, 454 lines). No separate team-lead README file was present in the workspace directory; therefore, this audit compares the live repository against `README.md` and incorporates all stronger security and evaluation requirements explicitly specified in the team lead's MuleTrace directive.

---

## 1. Feature Classification Summary

| # | Subsystem | Classification | Primary Source Files |
| :--- | :--- | :--- | :--- |
| 1 | Synthetic banking transaction generation | **Fully Implemented** (batch, float INR) | `src/mulenet/simulate.py`, `scripts/make_data.py` |
| 2 | Multiple simulated banks | **Partially Implemented** (shared CSV + `bank_view` tensor mask; no isolated DBs) | `src/mulenet/simulate.py`, `src/mulenet/graph.py` |
| 3 | Data cleaning and feature engineering | **Fully Implemented** (batch Pandas pipeline) | `src/mulenet/clean.py`, `src/mulenet/features.py`, `src/mulenet/preprocess.py` |
| 4 | GraphSAGE | **Fully Implemented** (2-layer custom PyTorch sparse GraphSAGE — **RETAIN**) | `src/mulenet/models.py`, `src/mulenet/train.py` |
| 5 | Federated learning | **Fully Implemented** (in-process FedAvg + optional DP noise — **RETAIN**) | `src/mulenet/federated.py`, `scripts/dp_sweep.py` |
| 6 | Account risk scoring | **Fully Implemented** (rank-normalized PU head + recon error + IsolationForest) | `src/mulenet/scoring.py`, `src/mulenet/weak.py` |
| 7 | Mule-ring detection | **Fully Implemented** (Louvain community detection on flagged subgraph) | `src/mulenet/rings.py` |
| 8 | Graph visualization | **Fully Implemented** (2-hop ego-network backend + Cytoscape `cose` UI — **RETAIN**) | `src/mulenet/rings.py`, `dashboard/src/components/NetworkGraph.jsx` |
| 9 | Explainability | **Partially Implemented** (z-score drivers + template notes; no SHAP, broken `importances()`) | `src/mulenet/explain.py`, `src/mulenet/report.py`, `src/mulenet/baselines.py` |
| 10 | Model benchmarking | **Fully Implemented** (random split; lacks XGBoost, chronological split, recovery metrics) | `src/mulenet/evaluate.py`, `src/mulenet/baselines.py`, `scripts/run_pipeline.py` |
| 11 | FastAPI endpoints | **Partially Implemented** (read-only artifact server — **RETAIN & EXTEND**) | `api/main.py`, `api/store.py` |
| 12 | React dashboard | **Partially Implemented** (3-tab dark UI — **RETAIN DESIGN & EXTEND**) | `dashboard/src/App.jsx`, `dashboard/src/components/*.jsx` |

---

## 2. Comparison: `README.md` vs Actual Code & Security Requirements

| Topic | What `README.md` States | What Actual Source Code Does | Security / MuleTrace Implication |
| :--- | :--- | :--- | :--- |
| **Feature Count** | Claims "58 account features" | `features.py` outputs ~58 raw columns; `preprocess.FeatureSpace` prunes correlated/low-variance columns leaving `n_features: 50` in `artifacts/meta.json` | Document exact post-pruning count (`50`) vs raw feature columns. |
| **Federated Lift** | Reports `MuleNet (federated)` `PR-AUC 0.832` vs `siloed 0.808` (20 rounds) | Latest `artifacts/results.csv` (`15` rounds `--skip-baselines`) shows `federated 0.7614` vs `siloed 0.8086` (`federated` ran `45` total local epochs vs `120` solo epochs) | Align federated epochs (`rounds * local_epochs`) and verify without modifying core FedAvg algorithm. |
| **Privacy Boundary** | "Zero customer records exchanged" during FedAvg | True for `federated.py` training, **but** `api/store.py`, `graph.py`, `rings.py`, and `cases.json` store/serve raw `account_id` and `accounts.csv` in one process | Add isolated per-bank DBs, versioned HMAC pseudonymization, bank-specific HMAC MACs, and hub PII isolation. |
| **Data Split / Leakage** | Highlights SMOTE-inside-CV fix in `baselines.py` | `preprocess.split()` (`preprocess.py:98-105`) still uses random `train_test_split`, which mixes future transactions/rings with past training accounts | Add strict **chronological evaluation split** (`ts_train < ts_val < ts_test`) for MuleTrace ML benchmarks. |
| **Currency Precision** | Reports amounts in INR (`₹40,000`, `₹0.57 crore`) | Uses floating-point `amount` / `amount_inr` (`simulate.py`, `clean.py`) | Adopt **integer paise (`amount_paise: int`)** for all financial ledger, tracing, and hold calculations. |
| **Explainability** | Template case notes from z-score drivers | `explain.py` computes robust z-scores; `baselines.importances()` returns empty on `hgb`; `report.py` has unused `tight_passthrough_ratio` and stub `polish()` | Add `shap.TreeExplainer` over local XGBoost + fix `importances()` + on-demand case notes. |
| **Actionability** | Static text: `"Hold outgoing credit transfers on the full cluster..."` | No state machine, no holds, no analyst sign-off, no appeals, no audit log | Enforce **analyst authorization before debit restrictions**, transaction holds/releases, PII-isolated appeals, and hash-chained audit logs. |

---

## 3. Detailed Subsystem Audit (Retained vs Extended)

### 3.1 Synthetic Data & Cleaning (`simulate.py`, `clean.py`, `features.py`, `preprocess.py`) — **Retain & Wrap**
- `simulate.py` (419 lines): `build_accounts`, `normal_traffic` (retail, salary, P2P, big transfers, 2% legitimate "hot" accounts), `plant_rings` (5 topologies: `chain`, `fan_in`, `fan_out`, `scatter_gather`, `cycle` with `UPI_CAP = 100000.0`), and `add_dirt`.
- `clean.py` (161 lines): `CleanReport` and 11 cleaning steps including FX conversion, sign repair, channel-median imputation, and 90s near-duplicate removal (`_drop_near_duplicates`).
- `features.py` (229 lines): `_events`, `_holding_times`, `_flow_through` (6h bucketed `min(in, out)`), `_per_day_peaks`, `_benford_gap`, `cross_bank_ratio`. (Minor `Pandas4Warning` at line 62).
- `preprocess.py` (128 lines): `FeatureSpace` (skew `log1p`, variance/correlation filter, Robust/Standard scaling), `split()` (random stratified), `resample()`.

### 3.2 GraphSAGE & FedAvg (`graph.py`, `models.py`, `train.py`, `federated.py`, `weak.py`, `scoring.py`) — **Retain As-Is**
- `graph.py` (119 lines): `Graph` dataclass, `_norm_adj` sparse symmetric normalization, `bank_view(g, bank)` masking cross-bank edges and non-owned features.
- `models.py` (189 lines): `SageLayer` (custom `torch.sparse.mm` — no `torch_geometric`), `Encoder`, `nnpu_risk`, `MuleNet` (reconstruction + PU scoring heads).
- `federated.py` (121 lines): Hand-rolled FedAvg (`_weighted_average`, `_clip_and_noise`) logging `weights_exchanged` and `records_exchanged = 0` — no `flwr`.
- `weak.py` (75 lines) & `scoring.py` (117 lines): Within-bank percentile typology seeds and rank-normalized `0.70*head + 0.10*recon + 0.20*iso` ensemble.

### 3.3 Rings, Explainability, Benchmarking & Serving (`rings.py`, `explain.py`, `report.py`, `baselines.py`, `evaluate.py`, `api/*`, `dashboard/*`) — **Retain & Extend**
- `rings.py` (138 lines): Louvain clustering (`detect`) and value-prioritized BFS (`ego_network`). Lacks time-ordered tracing and conservation.
- `explain.py` (100 lines) & `report.py` (152 lines): Median/IQR drivers + structural context + plain-text renderer.
- `baselines.py` (113 lines) & `evaluate.py` (91 lines): `ImbPipeline` CV search for `logreg`, `rf`, `hgb`; non-accuracy metrics (`pr_auc`, `roc_auc`, `recall@1%fpr`, `ring_recall`).
- `api/main.py` (126 lines) & `api/store.py` (144 lines): Dual-mounted FastAPI serving static artifacts + built `dashboard/dist/`.
- `dashboard/src/` (`App.jsx`, `Overview.jsx`, `AlertQueue.jsx`, `NetworkGraph.jsx`, `Rings.jsx`): Dark-theme React + Cytoscape + Recharts UI, which must be **preserved without visual redesign**.
