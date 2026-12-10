# MuleTrace Verification & Test Cases

All tests execute via `.\.venv\Scripts\python.exe -m pytest tests/ -v`. All 11 existing tests in `tests/test_pipeline.py` must remain green alongside the three new issue-aligned test suites.

---

## 1. Existing Regression Suite (`tests/test_pipeline.py`)
- **11/11 existing tests retained:** Simulator dirtiness, cleaning report, finite aligned features, `ft_total` separation, leak-free `FeatureSpace`, `bank_view` isolation, weak seed rule precision/recall, `MuleNet` beats seed rule, FedAvg `records_exchanged == 0`, rings + case note + ego network, and non-accuracy metrics.

---

## 2. Issue 1 Tests — Secure Banking Infrastructure (`tests/test_issue1_infra.py`)

| Test ID | Scenario Ref | Test Case & Assertions |
| :--- | :---: | :--- |
| `INF-01` | `SEC-01` | `test_versioned_hmac_tokenization_and_rotation`: `tokenize_account("HDFC", "HDFC0009362", "v1")` returns deterministic `tok_v1_<24hex>`; `"v2"` produces a distinct `tok_v2_<24hex>`; raw account ID never appears as substring. |
| `INF-02` | `SEC-02` / `SCN-02` | `test_bank_specific_hmac_authentication`: Signing with `HDFC` key verifies for `src_bank="HDFC"` (`True`), fails (`False` / HTTP `401`) if `amount_paise` is tampered by even `1` paise, or if signed with `ICIC`'s key. |
| `INF-03` | `SEC-03` / `SCN-03` | `test_replay_protection_and_idempotency`: (a) Exact duplicate `idempotency_key` + matching payload hash returns cached `200` with `idempotent_replay=True` and does NOT increment ledger balance twice; (b) reusing `(bank_id, nonce)` returns `409 Conflict`; (c) same `idempotency_key` with different `amount_paise` returns `409 Conflict`; (d) timestamp outside `±300s` returns `400`. |
| `INF-04` | `SCN-01` | `test_bank_db_isolation_and_integer_paise`: `bank_HDFC.db` contains only `HDFC` accounts (`0` from other banks); all `transactions.amount_paise` are Python `int` (`> 0`); `hub.db` contains zero raw `account_id` strings (`(HDFC|ICIC|PYTM|SBIN)\d{7}`) and zero `kyc_score` values. |
| `INF-05` | `SEC-07` | `test_audit_log_hash_chain_and_tamper_detection`: Appending 5 events yields `verify_audit_chain(conn) == (True, None)`; updating 1 byte of `details_json` on row `seq=3` causes `verify_audit_chain(conn)` to return `(False, 3)`. |

---

## 3. Issue 2 Tests — Intelligent Fraud Detection (`tests/test_issue2_ml.py`)

| Test ID | Scenario Ref | Test Case & Assertions |
| :--- | :---: | :--- |
| `ML-01` | `SEC-08` | `test_chronological_split_zero_leakage`: `chronological_split(tx, feats)` guarantees `max(train_window_ts) < min(val_window_ts) < min(test_window_ts)` and verifies `FeatureSpace` fit statistics depend strictly on train indices. |
| `ML-02` | — | `test_local_bank_xgboost_isolation`: `train_bank_xgb` for `PYTM` trains strictly on `PYTM` accounts, saves `artifacts/xgb_PYTM.json`, and `predict_account` outputs finite floats in `[0.0, 1.0]`. |
| `ML-03` | — | `test_shap_tree_explainer_additivity`: `explain_account_shap()` returns `base_value` and `top_contributors[]`; full SHAP vector satisfies `abs(base_value + sum(shap_vals) - raw_margin) < 1e-3`. |
| `ML-04` | — | `test_baselines_importances_hgb_fix`: `baselines.importances(hgb_estimator, feature_cols)` returns non-empty DataFrame (`len > 0`) with columns `["feature", "importance"]`. |
| `ML-05` | — | `test_benchmarks_reject_accuracy_and_preserve_fedsage`: Chronological benchmark output includes `Rule-Based`, `Single-Bank XGBoost`, `MuleNet (FedGraphSAGE)`, and `MuleTrace Hybrid`, reporting `pr_auc`, `recall@1%fpr`, `ring_recall`, `funds_intercepted_pct`, and strictly omitting `"accuracy"`. |

---

## 4. Issue 3 Tests — Fund Tracing & Customer Protection (`tests/test_issue3_trace.py`)

| Test ID | Scenario Ref | Test Case & Assertions |
| :--- | :---: | :--- |
| `TRC-01` | — | `test_time_ordered_causality_blocks_back_edges`: Tracer ignores edges where `edge.ts < arrival_ts[from_token]`. |
| `TRC-02` | `SEC-04` / `SCN-06` | `test_integer_paise_conservation_split_and_cycle`: Executes exact `SCN-06` (`20000000` paise seed across `HDFC -> PYTM -> (ICIC HELD, SBIN -> PYTM -> Merchant)`). Asserts exact integer locations (`PYTM: 2000000`, `ICIC held: 11500000`, `SBIN: 2500000`, `Merchant cashed out: 4000000`), `discrepancy_paise == 0`, `double_counted == False`. |
| `TRC-03` | `SEC-05` / `SCN-05` | `test_analyst_authorization_required_before_debit_restriction`: Triggering `combined_risk = 0.974` creates `workflow_state = "PENDING_ANALYST_AUTH"` and `enforced_level = "NONE_PENDING_AUTH"`, keeping `accounts.restriction_status == "ACTIVE"`. Submitting `POST /interventions/{case_id}/decision` with `APPROVE` + `analyst_id` updates account to `LIEN_ACTIVE` and logs to `audit_logs`. |
| `TRC-04` | `SEC-06` / `SCN-04` | `test_appeal_pii_isolation_and_overturn_release`: Filing `SCN-04` appeal with sensitive `customer_statement` stores statement strictly in `bank_SBIN.db:local_appeals`; querying every table in `hub.db` confirms statement text is completely absent (`hub.db` stores only `reason_code="BUSINESS_PEAK"`). Resolving `OVERTURN` releases staged holds (`RELEASED`) and restores `ACTIVE`. |
| `TRC-05` | — | `test_cross_bank_risk_propagation_decay`: High-risk `u -> v` transfer raises `v`'s `propagated_risk` higher for `Δt = 180s` than for `Δt = 14400s`, bounded within `[0.0, 1.0]`. |

---

## 5. Frontend Build & End-to-End Verification Checklist

1. **Production Build:** `Push-Location dashboard; npm run build; Pop-Location` exits `0`.
2. **Existing API Compatibility:** `GET /health`, `/overview`, `/alerts`, `/rings`, `/accounts/{id}`, `/accounts/{id}/network`, `/accounts/{id}/note` all return HTTP `200`.
3. **Interactive Demo Walkthrough:**
   - Run `SCN-01` (valid), `SCN-02` (tampered MAC rejected `401`), `SCN-03` (idempotent retry + replay rejected `409`).
   - Run `SCN-06` live replay -> verify hop timeline & `discrepancy_paise == 0` in `LiveTrace.jsx`.
   - Run `SCN-05` -> verify analyst `APPROVE` required before `LIEN_ACTIVE` -> verify hash chain in `AuditLog.jsx`.
   - Run `SCN-04` -> file appeal -> verify zero PII in `GET /hub/signals` & `hub.db` -> analyst `OVERTURN` releases funds.
