# MuleTrace Gap Analysis (Security-First, 3-Issue Consolidation)

Comparison of the existing **MuleNet** repository against **MuleTrace** functional and cybersecurity requirements, explicitly separating **Existing**, **New**, **Independent**, **Dependent**, and **Optional** work.

---

## 1. Feature-by-Feature Comparison & Classification

| # | MuleTrace Requirement | Existing Status in MuleNet | Classification | Umbrella Issue |
| :-: | :--- | :--- | :--- | :--- |
| 1 | Independent per-bank SQLite DBs + isolated hub DB | Single global CSV/Parquet; logical `bank_view` only | **New (Independent Core)** | Issue 1: Secure Banking Infrastructure |
| 2 | HMAC-SHA256 pseudonymization with **versioned keys** | Raw `account_id` strings everywhere | **New (Independent Core)** | Issue 1: Secure Banking Infrastructure |
| 3 | Separate **bank-specific HMAC message authentication** | No message signing or authentication | **New (Independent Core)** | Issue 1: Secure Banking Infrastructure |
| 4 | **Replay protection** (`nonce`, `ts` skew) & **idempotency** | Batch `drop_near_duplicates` only; no live API guard | **New (Independent Core)** | Issue 1: Secure Banking Infrastructure |
| 5 | **Integer paise** financial calculations (`1 INR = 100 paise`) | Float `amount_inr` throughout `simulate.py` & `clean.py` | **New (Cross-Cutting Contract)** | Issue 1 & Issue 3 |
| 6 | Live transaction ingestion & chronological attack replay | Static `simulate.py` dump only | **New (Reuses `clean.py` & `simulate.py`)** | Issue 1: Secure Banking Infrastructure |
| 7 | **Hash-chained append-only audit logs** | CSV cleaning/federated summaries only | **New (Independent Core)** | Issue 1: Secure Banking Infrastructure |
| 8 | Local **XGBoost** fraud detection (per-bank isolated) | `logreg`, `rf`, `hgb` in `baselines.py`; no `xgboost` | **New (Independent Core)** | Issue 2: Intelligent Fraud Detection |
| 9 | **SHAP-based explainable AI** (`TreeExplainer`) + `importances()` fix | Z-scores (`explain.py`); broken `importances()` on `hgb` | **New + Fix (Independent Core)** | Issue 2: Intelligent Fraud Detection |
| 10 | Retained **GraphSAGE + FedAvg** integration | Fully implemented in `models.py` & `federated.py` | **Existing (Retain & Wire)** | Issue 2: Intelligent Fraud Detection |
| 11 | **Chronological model evaluation** without data leakage | Random `preprocess.split()` (`preprocess.py:98`) | **New + Fix (Independent Core)** | Issue 2: Intelligent Fraud Detection |
| 12 | Baseline comparison (Rule vs Solo XGB vs FedSAGE vs MuleTrace) | Offline `results.csv` without XGBoost or recovery % | **Extend (Reuses `evaluate.py`)** | Issue 2: Intelligent Fraud Detection |
| 13 | Cross-bank graph-based temporal risk propagation | Undirected static Louvain (`rings.py`) | **New (Independent Core)** | Issue 3: Fund Tracing & Customer Protection |
| 14 | Time-ordered, hop-by-hop stolen-fund tracing (integer paise) | Undirected `ego_network()` without timestamps | **New (Independent Core)** | Issue 3: Fund Tracing & Customer Protection |
| 15 | Estimated location of suspected stolen funds (no double-counting) | Missing | **New (Independent Core)** | Issue 3: Fund Tracing & Customer Protection |
| 16 | 4-level interventions (`Monitor`, `Verify`, `Restrict`, `Recommend Lien`) + **analyst authorization before debit restrictions** | Static text strings in `report.py` | **New (Dependent on Risk + Auth Gate)** | Issue 3: Fund Tracing & Customer Protection |
| 17 | Simulated transaction hold/release + **PII-isolated appeals** | Missing | **New (Dependent on Bank DB + Hub)** | Issue 3: Fund Tracing & Customer Protection |
| 18 | Live investigation dashboard (preserving existing React design) | Read-only 3-tab React UI (`Overview`, `AlertQueue`, `Rings`) | **Extend (Uses Mocks First, Then Live API)** | Issue 3 (UI panels) + All Tracks |

---

## 2. Classification: Existing vs New vs Independent vs Dependent vs Optional

### A. Existing Implementations (Retained Without Redesign)
- `src/mulenet/simulate.py`, `clean.py`, `features.py`, `weak.py` — batch generator, 11-rule cleaner, 50-feature temporal builder, within-bank weak seeds.
- `src/mulenet/models.py`, `graph.py`, `train.py`, `federated.py`, `scoring.py` — custom PyTorch sparse GraphSAGE + nnPU + hand-rolled FedAvg (no `flwr`, no `torch_geometric`).
- `src/mulenet/rings.py` — Louvain ring detection and Cytoscape ego-network graph extraction.
- `api/main.py` — dual-mounted FastAPI server (`/` and `/api`).
- `dashboard/src/` — existing dark-theme layout (`Overview`, `AlertQueue`, `Rings`, `NetworkGraph`).

### B. Independent Tasks (Can Start Immediately at Hour 0 Against Contracts & Mocks)
- **Track 1 (Issue 1):**
  - Versioned HMAC pseudonymizer + bank-specific HMAC message signer/verifier (`privacy.py`).
  - SQLite schema & seeder converting `amount_inr` -> `amount_paise: int` (`db.py`, `init_banks.py`).
  - Nonce/timestamp replay guard & idempotency store (`security.py` / `bank_service.py`).
  - Hash-chained audit logger & chain verifier (`audit.py`).
- **Track 2 (Issue 2):**
  - Chronological data splitter (`max(train_ts) < min(val_ts) < min(test_ts)`).
  - Per-bank local `XGBClassifier` training & persistence (`xgb_model.py`, `train_xgb.py`).
  - `shap.TreeExplainer` local attribution generator & `baselines.importances()` fix.
  - Rule vs Solo XGBoost vs FedAvg GraphSAGE vs MuleTrace offline benchmark comparator.
- **Track 3 (Issue 3):**
  - Time-ordered hop-by-hop stolen-fund tracer & integer-paise mass-conservation locator (`tracer.py`) using synthetic mock edge fixtures.
  - Temporal cross-bank risk propagator (`propagate.py`) using mock signal fixtures.
  - 4-tier intervention policy state machine enforcing **analyst authorization before debit restriction** (`intervention.py`).
  - Dashboard extensions (`LiveTrace.jsx`, `AuditLog.jsx`, `AlertQueue.jsx` actions, `Overview.jsx` recovery cards) built against `api/mocks/*.json`.

### C. Dependent Tasks (Require Integration Between Tracks)
- Live `POST /transactions/ingest` scoring pipeline (connects Issue 1 bank ingestion -> Issue 2 `xgb_model.predict_account` + FedSAGE -> Issue 3 `propagate` + `intervention`).
- Live `POST /replay/start` end-to-end attack simulation & recovery % calculation (connects Issue 1 replay -> Issue 2 scoring -> Issue 3 tracing & holds).
- Live `POST /appeals` & `POST /interventions/{case_id}/decision` (connects Issue 3 workflow state machine -> Issue 1 `bank_{BANK}.db` local status/appeal text & `hub.db` anonymized status + `audit_logs`).
- Switching `dashboard/src/api.js` from `api/mocks/` to live FastAPI endpoints.

### D. Optional Enhancements (Implement Only After All MVP Acceptance Criteria Pass)
1. **Differential Privacy Live Utility Curve:** Expose `scripts/dp_sweep.py` metrics in `Overview.jsx` with interactive noise threshold indicator.
2. **STR / FIU Export Bundle:** Download sanitized JSON/Markdown Suspicious Transaction Report for analyst-approved `RECOMMEND_LIEN` cases.
3. **Key Rotation Demo Command:** Admin endpoint/CLI demonstrating `v1 -> v2` HMAC token rotation without invalidating historical `v1` tokens.
4. **Optional LLM Case Note Polish:** Wire `report.polish()` behind an explicit environment key with deterministic template fallback.
