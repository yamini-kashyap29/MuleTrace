# MuleTrace GitHub Umbrella Issues (3-Issue Consolidated Plan)

> **Policy:** Exactly **three independent umbrella issues** aligned to a 3-member team. **Do not assign individual team members yet** (assign tracks at Hackathon Kickoff). Do not create remote GitHub issues or push commits until reviewed.

---

## Issue 1: Secure Banking Infrastructure

- **Suggested Branch:** `feat/issue-1-secure-banking-infra`
- **Track Ownership (Unassigned):** Infrastructure, Privacy & Transaction Security Track
- **Primary Goals:** Build isolated per-bank SQLite databases (`HDFC`, `ICIC`, `PYTM`, `SBIN`), central privacy-reduced hub DB, versioned HMAC pseudonymization, separate bank-specific HMAC message authentication, nonce/idempotency replay protection, integer-paise financial ledger, live ingestion/replay, and hash-chained audit logging.

### Subtask Checklist
- [ ] **1.1 Repo Hygiene & Config:** Add `.gitignore` (`.venv/`, `data/`, `*.db`, `dashboard/dist/`, `node_modules/`, `__pycache__/`), preserve `LICENSE` (`Copyright (c) 2026 Bhuvan Patyal`), and add `privacy`, `auth`, and `paise` sections to `config.yaml`.
- [ ] **1.2 Versioned HMAC & Bank Message Auth (`src/mulenet/privacy.py`):** Implement versioned HMAC-SHA256 pseudonymization (`tok_v1_...`, key rotation support) and separate per-bank HMAC-SHA256 request signing/verification (`mac`, `auth_key_version`, constant-time `hmac.compare_digest`).
- [ ] **1.3 Isolated SQLite DBs & Integer-Paise Seeding (`api/db.py`, `scripts/init_banks.py`):** Bootstrap 4 isolated `bank_{BANK}.db` files and 1 `hub.db` converting `amount_inr` to integer `amount_paise`, keeping zero raw PII/appeal text in `hub.db`. Decouple `api/store.py` from reading `accounts.is_mule` at startup.
- [ ] **1.4 Replay Guard, Idempotency & Bank Service (`api/bank_service.py`):** Enforce `±300s` timestamp skew, `(bank_id, nonce)` uniqueness in `seen_nonces`, `idempotency_key` payload-SHA256 locking, integer-paise ledger updates, and `clean.py` single-event currency/floor validation.
- [ ] **1.5 Hash-Chained Audit Log (`src/mulenet/audit.py`):** Implement append-only `audit_logs` writer (`prev_hash` -> `entry_hash` SHA-256) and `verify_audit_chain()` integrity checker.
- [ ] **1.6 FastAPI Infra Endpoints (`api/routers_infra.py`, `api/main.py`):** Implement `POST /transactions/ingest`, `POST /replay/start`, `POST /replay/reset`, `GET /banks/{bank_code}/status`, `GET /audit`, and create `api/mocks/scenarios.json` (`SCN-01`..`SCN-06`).

### Exact File Ownership
- **Create:** `.gitignore`, `src/mulenet/privacy.py`, `src/mulenet/audit.py`, `api/db.py`, `api/bank_service.py`, `api/routers_infra.py`, `scripts/init_banks.py`, `api/mocks/scenarios.json`, `tests/test_issue1_infra.py`
- **Extend / Reuse:** `config.yaml`, `api/store.py`, `api/main.py` (router mount only), `src/mulenet/clean.py`, `src/mulenet/simulate.py`

### Key Function Signatures
```python
# src/mulenet/privacy.py
def tokenize_account(bank_id: str, account_id: str, version: str = "v1") -> str: ...
def sign_message(bank_id: str, msg_type: str, payload: dict, key_version: str = "k1") -> str: ...
def verify_message(bank_id: str, msg_type: str, payload: dict, mac: str, key_version: str) -> bool: ...
def build_shared_signal(account_token: str, token_version: str, bank_id: str, ts: int,
                        local_risk: float, propagated_risk: float, amount_paise: int,
                        velocity_band: str, typology_flags: list[str]) -> dict: ...

# src/mulenet/audit.py
def append_audit_event(conn, actor_type: str, actor_id: str, action: str,
                       target_type: str, target_id: str, details: dict) -> str: ...
def verify_audit_chain(conn) -> tuple[bool, int | None]: ...

# api/bank_service.py
def ingest_transaction(event: dict, replay_mode: bool = False) -> dict: ...
def replay_ring(ring_id: int, speed: str = "step", max_events: int = 15) -> dict: ...
```

### Dependencies
- **Independent core:** Subtasks 1.1–1.5 start immediately at Hour 0 with zero dependencies on Issues 2 or 3.
- **Integration dependency:** In `ingest_transaction()`, calls into Issue 2 (`predict_account`) and Issue 3 (`propagate_risk`, `evaluate_intervention`) via clean adapter hooks (defaulting to contract stubs until integration).

### Acceptance Criteria & Required Tests (`tests/test_issue1_infra.py`)
- `bank_{BANK}.db` holds strictly that bank's accounts/txns; `hub.db` contains zero raw `account_id`, `kyc_score`, or appeal text.
- Rotating token key `v1 -> v2` changes token prefix/digest while remaining deterministic per version.
- Tampered `mac` or cross-bank key mismatch fails with `401`; replayed `(bank_id, nonce)` or mutated `idempotency_key` fails with `409`; identical `idempotency_key` returns cached `200`.
- `verify_audit_chain()` returns `(True, None)` on clean DB and `(False, seq)` if any row is altered.
- Existing `tests/test_pipeline.py` (11/11) continues passing.

---

## Issue 2: Intelligent Fraud Detection

- **Suggested Branch:** `feat/issue-2-intelligent-fraud-detection`
- **Track Ownership (Unassigned):** ML, Explainability & Chronological Evaluation Track
- **Primary Goals:** Add local per-bank XGBoost models + SHAP `TreeExplainer`, preserve existing FedAvg + GraphSAGE (`federated.py`, `models.py`) without introducing `flwr` or `torch_geometric`, fix existing pipeline bugs (`importances()`, `Pandas4Warning`, `report.py` phrase mismatch), and enforce **strictly chronological model evaluation without data leakage**.

### Subtask Checklist
- [ ] **2.1 ML Dependencies & Bug Fixes:** Pin `xgboost>=2.0` and `shap>=0.45` in `requirements.txt` (verify `numpy 2.4.6` compatibility); fix `src/mulenet/baselines.py:importances()` (`permutation_importance` fallback so `feature_importance.csv` is populated); fix `Pandas4Warning` in `src/mulenet/features.py:62` and `tight_passthrough_n` in `src/mulenet/report.py`.
- [ ] **2.2 Chronological Split & Leak-Free Preprocessing (`src/mulenet/xgb_model.py`, `src/mulenet/preprocess.py`):** Implement `chronological_split(acc_or_tx, feats, train_frac=0.65, val_frac=0.15)` ordered strictly by timestamp (`max(train_ts) < min(val_ts) < min(test_ts)`); ensure `FeatureSpace` and samplers fit on the training time window only.
- [ ] **2.3 Local Per-Bank XGBoost (`src/mulenet/xgb_model.py`, `scripts/train_xgb.py`):** Train one `XGBClassifier` per bank strictly on that bank's customer slice (`artifacts/xgb_{BANK}.json`) and expose sub-10ms `predict_account(bank_id, feature_row)` inference.
- [ ] **2.4 SHAP Explainability (`src/mulenet/xgb_model.py`, `src/mulenet/explain.py`, `src/mulenet/report.py`):** Implement `explain_account_shap()` using `shap.TreeExplainer` (top positive/negative contributors + base value), integrate with `explain.py` structural evidence, and enable on-demand case note rendering for any alert.
- [ ] **2.5 Retain FedAvg GraphSAGE & Chronological Benchmarks (`src/mulenet/evaluate.py`, `src/mulenet/scoring.py`, `api/routers_ml.py`):** Align federated epochs (`rounds=25, local_epochs=5`), create hybrid scoring helper combining `xgb_prob`, `fedsage_prob` (from retained `models.py`/`federated.py`), and `propagated_risk`; benchmark Rule-Based vs Solo XGBoost vs FedGraphSAGE vs MuleTrace on chronological test split (`GET /benchmarks`, `GET /accounts/{id}/explain`).

### Exact File Ownership
- **Create:** `src/mulenet/xgb_model.py`, `scripts/train_xgb.py`, `api/routers_ml.py`, `tests/test_issue2_ml.py`
- **Extend / Fix:** `requirements.txt`, `src/mulenet/baselines.py`, `src/mulenet/evaluate.py`, `src/mulenet/explain.py`, `src/mulenet/report.py`, `src/mulenet/features.py` (warning fix only), `src/mulenet/scoring.py` (hybrid scoring wrapper), `src/mulenet/graph.py` (`torch.sparse` warning only)

### Key Function Signatures
```python
# src/mulenet/xgb_model.py
def chronological_split(tx: pd.DataFrame, feats: pd.DataFrame,
                        train_frac: float = 0.65, val_frac: float = 0.15) -> tuple[np.ndarray, np.ndarray, np.ndarray, dict]: ...
def train_bank_xgb(feats_bank: pd.DataFrame, y_bank: np.ndarray, tr_idx: np.ndarray,
                   va_idx: np.ndarray, fs: FeatureSpace, seed: int = 7) -> dict: ...
def predict_account(bank_id: str, feature_row: dict | pd.Series) -> float: ...
def explain_account_shap(bank_id: str, feature_row: dict | pd.Series, top_k: int = 6) -> dict: ...

# src/mulenet/scoring.py (additive wrapper)
def combine_risk(xgb_prob: float, fedsage_prob: float, propagated_risk: float) -> float: ...
```

### Dependencies
- **Independent core:** Trains and tests directly against `data/processed/features.parquet` and `transactions_clean.parquet` (or `simulate.py` in tests) from Hour 0.
- **No disallowed libraries:** Retains `src/mulenet/models.py` and `src/mulenet/federated.py` as-is (no `flwr` or `torch_geometric`).

### Acceptance Criteria & Required Tests (`tests/test_issue2_ml.py`)
- `chronological_split` guarantees `max(train_last_ts) < min(test_first_ts)` with zero overlapping future ring leakage.
- Local XGBoost model for `HDFC` trains exclusively on `HDFC` rows and outputs calibrated probabilities in `[0, 1]`.
- `shap.TreeExplainer` values satisfy additivity (`base_value + sum(shap_values) ≈ margin` within `1e-3`).
- `baselines.importances()` returns a non-empty DataFrame for `HistGradientBoostingClassifier`.
- `evaluate.py` benchmarks exclude `"accuracy"` and report `pr_auc`, `roc_auc`, `recall@1%fpr`, `ring_recall`, and `funds_intercepted_pct`.

---

## Issue 3: Fund Tracing and Customer Protection

- **Suggested Branch:** `feat/issue-3-tracing-and-protection`
- **Track Ownership (Unassigned):** Graph Tracing, Intervention Policy & Investigation UI Track
- **Primary Goals:** Implement cross-bank temporal risk propagation, integer-paise time-ordered hop-by-hop stolen-fund tracing without double-counting, 4-level fraud intervention gating (**analyst authorization before debit restrictions**), PII-isolated customer appeal workflow, and non-destructive React dashboard extensions.

### Subtask Checklist
- [ ] **3.1 Cross-Bank Temporal Risk Propagation (`src/mulenet/propagate.py`):** Implement decay-weighted propagation over tokenized `cross_bank_edges` (`exp(-Δt / τ)` * amount weight), updating downstream `propagated_risk` cleanly.
- [ ] **3.2 Time-Ordered Integer-Paise Fund Tracer (`src/mulenet/tracer.py`):** Implement chronological BFS/flow-conservation solver (`t_next >= arrival_ts[u]`, `moved = min(tainted[u], edge.amount_paise)`) handling chains, fan-outs, scatter-gather merges, cycles, and `HELD` edges with `discrepancy_paise == 0`.
- [ ] **3.3 4-Level Intervention Policy & Analyst Auth Gate (`src/mulenet/intervention.py`):** Implement `MONITOR | VERIFY | RESTRICT | RECOMMEND_LIEN` evaluation where `RESTRICT` and `RECOMMEND_LIEN` enter `PENDING_ANALYST_AUTH` (`enforced_level = "NONE_PENDING_AUTH"`) and **never** restrict account debits until an analyst explicitly approves.
- [ ] **3.4 PII-Isolated Appeals & Trace/Workflow Routes (`api/routers_trace.py`):** Implement `GET /trace/{account_id}`, `GET /hub/signals`, `POST /interventions/{account_id}/evaluate`, `POST /interventions/{case_id}/decision`, `POST /transactions/{txn_id}/hold`, `POST /transactions/{txn_id}/release`, `POST /appeals`, `POST /appeals/{appeal_id}/resolve` — ensuring raw `customer_statement` is written only to `bank_{BANK}.db` and only `reason_code` + `status` sync to `hub.db`.
- [ ] **3.5 React Dashboard Extensions (`dashboard/src/`):** Retain existing dark-theme CSS and 3 tabs (`Overview`, `AlertQueue`, `Rings`); add SHAP tab + 4-level intervention badges + Analyst `Approve`/`Release` + Appeal modal in `AlertQueue.jsx`; add `LiveTrace.jsx` (replay controls, hop timeline, integer-paise conservation panel) and `AuditLog.jsx` (hash-chain verification badge); extend `Overview.jsx` with `Single-Bank XGBoost` vs `MuleTrace` + `Funds Intercepted %`.

### Exact File Ownership
- **Create:** `src/mulenet/propagate.py`, `src/mulenet/tracer.py`, `src/mulenet/intervention.py`, `api/routers_trace.py`, `dashboard/src/components/LiveTrace.jsx`, `dashboard/src/components/AuditLog.jsx`, `tests/test_issue3_trace.py`
- **Extend / Retain:** `dashboard/src/api.js`, `dashboard/src/App.jsx`, `dashboard/src/styles.css` (additive only), `dashboard/src/components/Overview.jsx`, `dashboard/src/components/AlertQueue.jsx`, `dashboard/src/components/NetworkGraph.jsx`, `src/mulenet/rings.py` (reference/retain)

### Key Function Signatures
```python
# src/mulenet/propagate.py
def propagate_risk(edges: list[dict], risk_map: dict[str, float],
                   tau_sec: int = 3600) -> dict[str, float]: ...

# src/mulenet/tracer.py
def trace_funds(edges: list[dict], seed_token: str, seed_amount_paise: int,
                start_ts: int, window_hours: int = 48,
                merchant_tokens: set[str] | None = None) -> dict: ...

# src/mulenet/intervention.py
def evaluate_policy(combined_risk: float, tainted_paise: int) -> str: ...
def authorize_intervention(case_id: str, decision: str, analyst_id: str, rationale: str) -> dict: ...
def submit_appeal(bank_conn, hub_conn, account_id: str, account_token: str,
                  bank_id: str, reason_code: str, customer_statement: str, evidence_ref: str) -> dict: ...
```

### Dependencies
- **Independent core:** `propagate.py`, `tracer.py`, `intervention.py`, and all React UI components develop independently from Hour 0 using `api/mocks/scenarios.json` (`SCN-01`..`SCN-06`).
- **Integration dependency:** Writes/reads against `api/db.py` (`bank_{BANK}.db` & `hub.db`) and `src/mulenet/audit.py` from Issue 1 once merged.

### Acceptance Criteria & Required Tests (`tests/test_issue3_trace.py`)
- Time-ordered tracer rejects backward-in-time edges (`edge.ts < arrival_ts[u]`).
- On `SCN-06` (fan-out + cycle + held edge), `retained + held + cashed_out == seed_amount_paise` with `discrepancy_paise == 0` and `double_counted == False`.
- High-risk `RESTRICT` / `RECOMMEND_LIEN` scores leave `accounts.restriction_status == "ACTIVE"` until analyst submits `APPROVE`.
- `POST /appeals` with PII text persists statement strictly in `bank_{BANK}.db:local_appeals`; `hub.db` contains zero occurrences of the statement string.
- `npm run build` passes with exit code `0`; all existing dashboard tabs continue rendering without visual redesign.
