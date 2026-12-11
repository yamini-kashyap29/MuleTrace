# MuleTrace Finalized API & Data Contracts

**Scope:** Shared JSON contracts for **Transaction**, **Risk-Signal**, **Fund-Trace**, and **Intervention** plus **6 Synthetic Mock Scenarios (`SCN-01`–`SCN-06`)** enabling all three workstreams to build independently.  
**Monetary Unit:** All financial fields use **integer paise** (`amount_paise: int`, `1 INR = 100 paise`). The React UI formats `amount_paise / 100` for display only.  
**Routing Convention:** Preserves dual-mounted FastAPI routes (`/` and `/api`) and all 9 existing MuleNet endpoints.

---

## 1. Preserved MuleNet Endpoints (Non-Breaking)

| Method | Path | Behavior in MuleTrace |
| :--- | :--- | :--- |
| `GET` | `/health` | Returns `{"ready": bool, "error": str\|null, "banks": ["HDFC","ICIC","PYTM","SBIN"]}` |
| `POST` | `/reload` | Reloads artifacts & bank DB metadata |
| `GET` | `/overview` | Existing overview payload + optional `recovery_metrics` |
| `GET` | `/alerts` | Existing paginated alert queue + `account_token`, `recommended_level`, `workflow_state` |
| `GET` | `/rings` / `/rings/{cluster}` | Retained Louvain rings |
| `GET` | `/accounts/{account_id}` | Retained account detail + `shap_drivers` + `intervention` |
| `GET` | `/accounts/{account_id}/network` | Retained 2-hop Cytoscape ego network |
| `GET` | `/accounts/{account_id}/note` | Case note (computed on-demand if outside top 30) |

---

## 2. Finalized Shared Core Contracts

### 2.1 Authenticated Transaction Contract (`POST /transactions/ingest`)
Signed by the originating bank using its bank-specific HMAC key (`MULETRACE_BANK_AUTH_KEYS[src_bank][auth_key_version]`).

**Request JSON:**
```json
{
  "txn_id": "LIVE_20261210_0001",
  "idempotency_key": "idem_hdfc_20261210_0001",
  "nonce": "n_9f4b2c1a88e1",
  "ts": 1765386000,
  "src_bank": "HDFC",
  "dst_bank": "PYTM",
  "src_account": "HDFC0009362",
  "dst_account": "PYTM0013380",
  "amount_paise": 4950000,
  "currency": "INR",
  "channel": "UPI",
  "auth_key_version": "k1",
  "mac": "3d8a7e91f0c441b2e6a9c3d801f5b2a477c90e12d45a67b89c01d23e45f60789"
}
```

**Canonical MAC Input:**
`"{auth_key_version}|{src_bank}|TXN_INGEST|{idempotency_key}|{nonce}|{ts}|{txn_id}|{src_account}|{dst_account}|{amount_paise}|{currency}|{channel}"`

**Response JSON (`200 OK`):**
```json
{
  "txn_id": "LIVE_20261210_0001",
  "idempotency_key": "idem_hdfc_20261210_0001",
  "idempotent_replay": false,
  "status": "PENDING_REVIEW_HOLD",
  "amount_paise": 4950000,
  "src": {
    "bank_id": "HDFC",
    "account_token": "tok_v1_8a3f91c04e7b2d1a9c04e211",
    "token_version": "v1",
    "local_risk": 0.912,
    "combined_risk": 0.942,
    "recommended_level": "RESTRICT",
    "enforced_level": "NONE_PENDING_AUTH"
  },
  "dst": {
    "bank_id": "PYTM",
    "account_token": "tok_v1_3c91f02b8d44e119a7b8c9d0",
    "token_version": "v1",
    "local_risk": 0.610,
    "propagated_risk": 0.875,
    "combined_risk": 0.840,
    "recommended_level": "VERIFY",
    "enforced_level": "VERIFY"
  },
  "signal_id": "sig_9f8e7d6c",
  "audit_event_id": "evt_000101"
}
```
*Error Responses:* `401` (`ERR_INVALID_MAC`), `400` (`ERR_TS_SKEW` / `ERR_INVALID_AMOUNT`), `409` (`ERR_REPLAY_NONCE` / `ERR_IDEMPOTENCY_MISMATCH`).

---

### 2.2 Privacy-Reduced Shared Risk-Signal Contract (`GET /hub/signals`, internal Bank -> Hub)
Contains **zero raw account numbers, KYC scores, balances, or appeal text**.

```json
{
  "signal_id": "sig_9f8e7d6c",
  "ts": 1765386000,
  "ts_bucket": 1765386000,
  "account_token": "tok_v1_8a3f91c04e7b2d1a9c04e211",
  "token_version": "v1",
  "bank_id": "HDFC",
  "auth_key_version": "k1",
  "mac": "a1b2c3d4e5f6...",
  "local_risk": 0.912,
  "propagated_risk": 0.948,
  "velocity_band": "BURST",
  "typology_flags": ["FAST_PASSTHROUGH_10M", "CROSS_BANK_FAN_OUT"],
  "amount_band_paise": "1M-5M"
}
```

---

### 2.3 Fund-Trace Contract (`GET /trace/{account_id}?window_hours=48&seed_amount_paise=`)
Strict chronological order (`t_next >= t_arrival`) and exact integer-paise conservation (`discrepancy_paise == 0`).

```json
{
  "seed_account_token": "tok_v1_8a3f91c04e7b2d1a9c04e211",
  "seed_amount_paise": 20000000,
  "window_hours": 48,
  "hops": [
    {
      "hop": 1,
      "txn_id": "T000412900",
      "ts": 1739001020,
      "delta_sec": 0,
      "from_token": "tok_v1_v00100000000000000000001",
      "from_bank": "HDFC",
      "to_token": "tok_v1_8a3f91c04e7b2d1a9c04e211",
      "to_bank": "PYTM",
      "txn_amount_paise": 20000000,
      "attributed_flow_paise": 20000000,
      "channel": "IMPS",
      "status": "SETTLED"
    },
    {
      "hop": 2,
      "txn_id": "T000412915",
      "ts": 1739001200,
      "delta_sec": 180,
      "from_token": "tok_v1_8a3f91c04e7b2d1a9c04e211",
      "from_bank": "PYTM",
      "to_token": "tok_v1_3c91f02b8d44e119a7b8c9d0",
      "to_bank": "ICIC",
      "txn_amount_paise": 11500000,
      "attributed_flow_paise": 11500000,
      "channel": "IMPS",
      "status": "HELD"
    }
  ],
  "estimated_fund_locations": [
    {
      "account_token": "tok_v1_8a3f91c04e7b2d1a9c04e211",
      "bank_id": "PYTM",
      "location_type": "RETAINED_IN_ACCOUNT",
      "amount_paise": 8500000,
      "recommended_action": "VERIFY"
    },
    {
      "account_token": "tok_v1_3c91f02b8d44e119a7b8c9d0",
      "bank_id": "ICIC",
      "location_type": "HELD_IN_TRANSIT",
      "amount_paise": 11500000,
      "recommended_action": "RESTRICT"
    }
  ],
  "conservation_check": {
    "seed_amount_paise": 20000000,
    "retained_total_paise": 8500000,
    "held_total_paise": 11500000,
    "cashed_out_total_paise": 0,
    "accounted_total_paise": 20000000,
    "discrepancy_paise": 0,
    "double_counted": false
  }
}
```

---

### 2.4 Intervention, Analyst Authorization & PII-Isolated Appeal Contracts

- **`POST /interventions/{account_id}/evaluate`** -> Evaluates 4-level policy (`MONITOR | VERIFY | RESTRICT | RECOMMEND_LIEN`). For `RESTRICT` / `RECOMMEND_LIEN`, sets `enforced_level = "NONE_PENDING_AUTH"` and `workflow_state = "PENDING_ANALYST_AUTH"` until analyst authorization.
- **`POST /interventions/{case_id}/decision`** -> Request: `{"decision": "APPROVE" | "RELEASE", "analyst_id": "analyst_01", "rationale": "Verified 3-bank pass-through"}`. Only `"APPROVE"` transitions `accounts.restriction_status` to `RESTRICTED` or `LIEN_ACTIVE`.
- **`POST /transactions/{txn_id}/hold`** & **`POST /transactions/{txn_id}/release`** -> Requires `actor_id` and `reason`; logs to hash-chained `audit_logs`.
- **`POST /appeals`** -> Request:
  ```json
  {
    "account_id": "HDFC0009362",
    "reason_code": "BUSINESS_PEAK",
    "customer_statement": "Festival retail collections from 22 customers",
    "evidence_ref": "GST-INV-2026-881"
  }
  ```
  `customer_statement` and `account_id` are stored **only** in `bank_HDFC.db:local_appeals`. `hub.db:hub_appeal_status` receives only `{appeal_id, case_id, account_token, bank_id, reason_code, status, created_ts}`.
- **`POST /appeals/{appeal_id}/resolve`** -> Request: `{"resolution": "OVERTURN" | "UPHOLD", "analyst_id": "analyst_01", "reviewer_note": "..."}`.
- **`GET /accounts/{account_id}/explain`** -> Returns local XGBoost + FedGraphSAGE + propagated scores + `shap.top_contributors[]` (`feature`, `value`, `shap_value`, `direction`).
- **`GET /benchmarks`** -> Chronological test comparison (`Rule-Based`, `Single-Bank XGBoost`, `MuleNet FedGraphSAGE`, `MuleTrace Hybrid`) including `pr_auc`, `recall@1%fpr`, `ring_recall`, `funds_intercepted_pct`, `split_mode: "chronological"`.
- **`GET /audit?verify_chain=true`** -> Returns hash-chained audit entries + `chain_valid: true|false`.

---

## 3. Six Required Synthetic Mock Scenarios (`api/mocks/`)

All six scenarios must be stored as deterministic JSON fixtures in `api/mocks/scenarios.json` (plus endpoint snapshots) so all 3 tracks test and develop against identical edge cases.

| Scenario ID | Name | Synthetic Input / Trigger | Expected System Behavior & Output |
| :--- | :--- | :--- | :--- |
| **`SCN-01`** | **Valid Cross-Bank Transaction** | `HDFC0001001 -> PYTM0002002`, `amount_paise: 1250000` (₹12,500), valid `k1` HDFC `mac`, fresh `nonce`, `ts` within `±300s`, low risk (`0.18`) | `200 OK`, `status: "SETTLED"`, `recommended_level: "MONITOR"`, `enforced_level: "MONITOR"`, tokenized signal stored in `hub.db`, zero PII in hub. |
| **`SCN-02`** | **Tampered Message / Wrong Bank Key** | Payload from `SCN-01` with `amount_paise` altered from `1250000` to `9950000` after signing (or signed with `ICIC` key while claiming `src_bank: "HDFC"`) | `401 Unauthorized` (`ERR_INVALID_MAC`), DB state unchanged, `SIGNATURE_INVALID` recorded in `audit_logs`. |
| **`SCN-03`** | **Duplicate / Replay Transaction** | (a) Exact retry with same `idempotency_key` & same payload (fresh valid `nonce` or cached idempotency); (b) Same `(bank_id, nonce)` replayed; (c) Same `idempotency_key` with different `amount_paise` | (a) `200 OK` cached response (`idempotent_replay: true`), no double-debit; (b) `409 Conflict` (`ERR_REPLAY_NONCE`); (c) `409 Conflict` (`ERR_IDEMPOTENCY_MISMATCH`). |
| **`SCN-04`** | **Legitimate High-Activity Customer (False-Positive Appeal)** | "Hot" wedding/trader account (`SBIN0004410`) with bursty inflows -> `combined_risk: 0.89` -> `RESTRICT` recommended (`PENDING_ANALYST_AUTH`) -> customer files appeal (`reason_code: "BUSINESS_PEAK"`, free text in `bank_SBIN.db` only) -> analyst resolves `OVERTURN` | Debit restriction never auto-enforced before analyst auth; appeal text never enters `hub.db`; on `OVERTURN`, staged holds move to `RELEASED` and account returns to `ACTIVE`. |
| **`SCN-05`** | **Held Transaction & Analyst-Authorized Restriction** | Suspect mule `PYTM0013380` (`combined_risk: 0.974`, `tainted_paise: 11500000`) attempts ₹1,15,000 outbound IMPS -> system stages txn as `PENDING_REVIEW_HOLD` -> analyst submits `APPROVE` on `RECOMMEND_LIEN` | Prior to `APPROVE`, `accounts.restriction_status == "ACTIVE"` (`NONE_PENDING_AUTH`); after `APPROVE`, txn transitions to `HELD` / `BLOCKED`, account transitions to `LIEN_ACTIVE`, hash chain updated. |
| **`SCN-06`** | **Cross-Bank 4-Hop Fund Tracing (Split + Cycle)** | Seed `₹2,00,000` (`20000000` paise) at `HDFC` (`t0`) -> `PYTM` (`t0+180s`, `20000000`) -> split to `ICIC` (`t0+300s`, `11500000`, `HELD`) & `SBIN` (`t0+420s`, `7500000`, `SETTLED`) -> `SBIN` back to `PYTM` (`t0+600s`, `5000000`, `SETTLED`) -> `Merchant` (`t0+900s`, `4000000`, `SETTLED`) | Time-ordered 5-hop trace (`t_next >= t_prev`). Locations: `PYTM` retained `2000000` (`1000000` initial cut + `1000000` cycle remainder), `ICIC` held `11500000`, `SBIN` retained `2500000`, `Merchant` cashed out `4000000`. Sum = `20000000` paise, `discrepancy_paise: 0`, `double_counted: false`. |
