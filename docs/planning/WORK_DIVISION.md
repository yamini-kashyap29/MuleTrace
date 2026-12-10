# MuleTrace 3-Member Track Division & 24-Hour Schedule

**Team Size:** 3 Members (**Unassigned at Planning Stage** — assign Track A, Track B, Track C to individual developers at Kickoff)  
**Umbrella Issues:** Maps 1:1 to the 3 consolidated issues in [GITHUB_ISSUES.md](file:///c:/Users/AUSU/Hackathon/MuleTrace/docs/planning/GITHUB_ISSUES.md).  
**Core Rule:** Retain existing `src/mulenet/` GraphSAGE/FedAvg, FastAPI, and React UI design without adding `flwr`, `torch_geometric`, Kafka, or Docker rewrites.

---

## 1. Track Ownership & Work Classification

| Track | Umbrella Issue | Owned Modules / Files | Independent Tasks (Hour 2–12) | Dependent Tasks (Hour 12–17) | Optional Enhancements (Hour 20+) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Track A** *(Unassigned)* | **Issue 1: Secure Banking Infrastructure** | `.gitignore`, `src/mulenet/privacy.py`, `src/mulenet/audit.py`, `api/db.py`, `api/bank_service.py`, `api/routers_infra.py`, `api/store.py`, `scripts/init_banks.py`, `api/mocks/scenarios.json`, `tests/test_issue1_infra.py` | - Versioned HMAC pseudonymization & bank-specific MAC auth<br>- 4 isolated `bank_*.db` + `hub.db` integer-paise schemas & seeder<br>- Nonce replay & idempotency guard<br>- SHA-256 hash-chained audit logger | - Hook `ingest_transaction()` into Track B's XGBoost scorer & Track C's propagator/policy gate<br>- Mount Track B/C routers in `api/main.py` | - Live HMAC key rotation (`v1 -> v2`) demo helper |
| **Track B** *(Unassigned)* | **Issue 2: Intelligent Fraud Detection** | `requirements.txt`, `src/mulenet/xgb_model.py`, `src/mulenet/baselines.py`, `src/mulenet/evaluate.py`, `src/mulenet/explain.py`, `src/mulenet/report.py`, `src/mulenet/features.py` (warning), `src/mulenet/scoring.py`, `src/mulenet/graph.py` (warning), `scripts/train_xgb.py`, `api/routers_ml.py`, `tests/test_issue2_ml.py` | - Install `xgboost` & `shap`<br>- Chronological splitter (`max(train_ts) < min(test_ts)`)<br>- Local per-bank XGBoost trainer<br>- SHAP `TreeExplainer` + `importances()` fix<br>- Retained FedGraphSAGE hybrid scoring & benchmark evaluation | - Expose live `predict_account()` & `/accounts/{id}/explain` to Track A & Track C UI<br>- Run chronological benchmark with Track C's `funds_intercepted_pct` | - DP noise curve (`dp_sweep.py`) panel endpoint |
| **Track C** *(Unassigned)* | **Issue 3: Fund Tracing & Customer Protection** | `src/mulenet/propagate.py`, `src/mulenet/tracer.py`, `src/mulenet/intervention.py`, `api/routers_trace.py`, `dashboard/src/api.js`, `dashboard/src/App.jsx`, `dashboard/src/styles.css`, `dashboard/src/components/Overview.jsx`, `AlertQueue.jsx`, `LiveTrace.jsx`, `AuditLog.jsx`, `tests/test_issue3_trace.py` | - Integer-paise time-ordered hop tracer (`discrepancy_paise == 0`)<br>- Temporal cross-bank risk propagator<br>- 4-tier policy + analyst authorization gate + PII-isolated appeal state machine<br>- React UI extensions built against `api/mocks/scenarios.json` | - Bind `routers_trace.py` to Track A's `db.py` & `audit.py`<br>- Switch `dashboard/src/api.js` from mock mode to live FastAPI `:8000` | - Sanitized STR JSON/Markdown export on `LIEN_ACTIVE` cases |

---

## 2. Realistic 24-Hour Implementation Schedule (3 Members)

Reserves explicit blocks for **technical understanding**, **parallel development**, **integration**, **security testing**, and **presentation rehearsal**.

| Time Window | Duration | Phase | Activities & Deliverables |
| :--- | :---: | :--- | :--- |
| **Hours 0.0 – 2.5** | 2.5h | **Technical Understanding & Contract Alignment** | - Team reads `src/mulenet/` (`simulate.py`, `clean.py`, `features.py`, `models.py`, `federated.py`, `api/main.py`) & `docs/planning/SECURITY_DESIGN.md`.<br>- Assign Track A, Track B, Track C to the 3 members.<br>- Run baseline checks (`pytest`, `npm run build`).<br>- Land shared setup: `.gitignore`, `requirements.txt` (`xgboost`, `shap`), `config.yaml`, and `api/mocks/scenarios.json` (`SCN-01`..`SCN-06`). |
| **Hours 2.5 – 11.5** | 9.0h | **Parallel Independent Development** | - **Track A:** Build `privacy.py` (versioned HMAC + bank MACs), `db.py`, `init_banks.py` (integer paise), `bank_service.py` (replay/idempotency), `audit.py`.<br>- **Track B:** Build chronological splitter, `xgb_model.py`, `shap.TreeExplainer`, `train_xgb.py`, `baselines.importances()` fix, FedGraphSAGE hybrid scorer.<br>- **Track C:** Build `tracer.py` (paise conservation), `propagate.py`, `intervention.py` (analyst auth gate + appeal PII boundary), and React UI extensions (`LiveTrace.jsx`, `AuditLog.jsx`, `AlertQueue.jsx` actions) using `api/mocks/`. |
| **Hours 11.5 – 13.0** | 1.5h | **Midpoint Contract Check & Unit Tests** | - Each track verifies its own unit test file passes (`test_issue1_infra.py`, `test_issue2_ml.py`, `test_issue3_trace.py`) independently.<br>- Confirm exact JSON keys & integer-paise field names match `API_CONTRACT.md`. |
| **Hours 13.0 – 17.5** | 4.5h | **End-to-End Integration** | - Mount `routers_infra`, `routers_ml`, `routers_trace` in `api/main.py`.<br>- Wire Track B's XGBoost/SHAP & Track C's Propagator/Tracer/Interventions into `bank_service.py`.<br>- Switch `dashboard/src/api.js` from mocks to live FastAPI `:8000` and run `npm run build`. |
| **Hours 17.5 – 20.5** | 3.0h | **Security Testing & Regression Verification** | - Execute all 8 security controls (`SEC-01`–`SEC-08`) and all 6 synthetic scenarios (`SCN-01`–`SCN-06`) live.<br>- Verify all 11 existing `test_pipeline.py` tests + all new `test_issue*.py` tests pass.<br>- Fix edge-case bugs (only apply optional enhancements if all P0 tests pass before Hour 20.0). |
| **Hours 20.5 – 22.5** | 2.0h | **Demo Data Freeze & Pitch Assets** | - Freeze `main` branch.<br>- Run `POST /replay/reset` and test cold-start recovery.<br>- Prepare architecture/security talking points (zero PII in hub, integer paise conservation, analyst auth gate, chronological non-leakage, FedAvg `0` records exchanged). |
| **Hours 22.5 – 24.0** | 1.5h | **Final Rehearsal & Contingency Check** | - Full 3-minute live demo dry-run across `Overview`, `LiveTrace`, `Alerts` (SHAP + Analyst Auth + Appeal), and `AuditLog`.<br>- Backup static report (`make report`) verified as fallback. |

---

## 3. Merge-Conflict Prevention Protocol

1. **Zero overlap on new modules:** Every new `.py` and `.jsx` file belongs exclusively to one umbrella issue.
2. **Contract lock at Hour 2.5:** Any schema change to `transactions`, `shared_signals`, `trace`, or `interventions` requires updating `API_CONTRACT.md` first and notifying all 3 tracks.
3. **Shared file gates:** Only Track A edits `api/main.py` at Hour 13 to include the 3 routers; only Track C edits `dashboard/src/App.jsx` and `api.js`.
