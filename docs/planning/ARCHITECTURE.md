# MuleTrace Development Architecture (3-Track Security-First Design)

**Goal:** Deliver **MuleTrace** on top of the working **MuleNet** codebase within 24 hours with 3 developers, prioritizing cybersecurity, transaction integrity, customer privacy, and explainable fraud prevention while keeping the existing GraphSAGE, FedAvg, FastAPI, and React architecture intact.

**No Heavy Infrastructure:** No Flower (`flwr`), no PyTorch Geometric (`torch_geometric`), no Kafka, no PostgreSQL/Docker rewrites. Uses Python stdlib (`sqlite3`, `hmac`, `hashlib`), PyTorch, `xgboost`, `shap`, FastAPI, and Vite/React.

---

## 1. System Architecture & Trust Boundaries

```text
+------------------------------------------------------------------------------------+
|                   REACT DASHBOARD (dashboard/src/ — Design Retained)               |
|  Overview (Chrono Benchmarks + Funds Saved) | AlertQueue (SHAP + Analyst Auth)     |
|  Rings (Louvain) | LiveTrace (Hop Tracer + Paise Conservation) | AuditLog          |
+-----------------------------------------+------------------------------------------+
                                          | REST JSON (/api/*)
+-----------------------------------------v------------------------------------------+
|                       FASTAPI SERVER (api/main.py — Retained)                      |
|  +---------------------------+  +-----------------------+  +--------------------+  |
|  | Secure Ingestion & Replay |  | Fraud Detection       |  | Tracing & Workflow |  |
|  | - Bank HMAC MAC Verify    |  | - Local XGBoost+SHAP  |  | - Paise Tracer     |  |
|  | - Nonce & Idempotency     |  | - FedAvg GraphSAGE    |  | - Risk Propagator  |  |
|  | - Paise Normalization     |  | - Chrono Evaluation   |  | - Analyst Auth Gate|  |
|  +-------------+-------------+  +-----------+-----------+  +----------+---------+  |
|                |                            |                         |            |
|  +-------------v----------------------------v-------------------------v---------+  |
|  |               LOCAL BANK TRUST BOUNDARY (No Cross-Bank Raw Joins)            |  |
|  |  BankDB (HDFC | ICIC | PYTM | SBIN)  -->  Versioned HMAC Tokenizer (tok_v1_) |  |
|  +---+--------------------+--------------------+--------------------+-----------+  |
|      |                    |                    |                    |              |
|      v                    v                    v                    v              |
|  [bank_HDFC.db]      [bank_ICIC.db]       [bank_PYTM.db]       [bank_SBIN.db]      |
|  - raw account_id, KYC, local features, SHAP, raw txns (amount_paise INTEGER)      |
|  - local unrestricted customer appeal text & evidence refs                         |
|                                                                                    |
|  Authenticated, Privacy-Reduced Intelligence ONLY (MAC verified, zero PII)         |
|                                     |                                              |
|                                     v                                              |
|                            [data/hub.db — Shared Intelligence]                     |
|  - shared_signals (tok_v1_*, risk, bands, flags)  - cross_bank_edges (paise)       |
|  - interventions (PENDING_ANALYST_AUTH gating)    - appeal_status (reason_code)    |
|  - audit_logs (SHA-256 hash-chained)              - seen_nonces                    |
+------------------------------------------------------------------------------------+
```

---

## 2. Proposed Folder Structure (Retaining Existing Layout)

```text
MuleTrace/
├── api/
│   ├── main.py                  # [RETAIN + MOUNT] Mount routers_infra, routers_ml, routers_trace
│   ├── store.py                 # [EXTEND] Decouple startup from accounts.is_mule
│   ├── db.py                    # [NEW - Issue 1] SQLite connection factory & schema bootstrap (4 banks + hub)
│   ├── bank_service.py          # [NEW - Issue 1] Authenticated ingest, replay guard, idempotency, paise ledger
│   ├── routers_infra.py         # [NEW - Issue 1] /transactions/ingest, /replay/*, /banks/*/status, /audit
│   ├── routers_ml.py            # [NEW - Issue 2] /accounts/*/explain, /benchmarks
│   ├── routers_trace.py         # [NEW - Issue 3] /trace/*, /hub/signals, /interventions/*, /appeals/*
│   └── mocks/                   # [NEW - Shared] Static mock JSON scenarios SCN-01..SCN-06
├── dashboard/src/
│   ├── api.js                   # [EXTEND - Issue 3] New API calls + mock fixture mode
│   ├── App.jsx                  # [EXTEND - Issue 3] Add LiveTrace & AuditLog tabs cleanly
│   └── components/
│       ├── Overview.jsx         # [EXTEND] Chronological benchmark table + funds saved KPI
│       ├── AlertQueue.jsx       # [EXTEND] SHAP panel, analyst auth gate buttons, appeal workflow
│       ├── NetworkGraph.jsx     # [RETAIN] Cytoscape graph
│       ├── Rings.jsx            # [RETAIN] Louvain rings view
│       ├── LiveTrace.jsx        # [NEW] Replay controls, hop timeline, integer-paise conservation check
│       └── AuditLog.jsx         # [NEW] Hash-chained audit log viewer + integrity verify badge
├── data/
│   ├── banks/                   # [NEW] bank_HDFC.db, bank_ICIC.db, bank_PYTM.db, bank_SBIN.db
│   └── hub.db                   # [NEW] Privacy-reduced shared intelligence & audit DB
├── scripts/
│   ├── init_banks.py            # [NEW - Issue 1] Seed 4 bank DBs + hub.db in integer paise
│   ├── train_xgb.py             # [NEW - Issue 2] Chronological local XGBoost training + SHAP check
│   └── [existing scripts]       # [RETAIN] make_data.py, run_pipeline.py, dp_sweep.py, etc.
├── src/mulenet/
│   ├── privacy.py               # [NEW - Issue 1] Versioned HMAC pseudonymizer & bank-specific MAC auth
│   ├── audit.py                 # [NEW - Issue 1] Hash-chained append-only audit logger & verifier
│   ├── xgb_model.py             # [NEW - Issue 2] Local XGBoost + SHAP TreeExplainer + chrono split
│   ├── propagate.py             # [NEW - Issue 3] Cross-bank temporal risk propagation
│   ├── tracer.py                # [NEW - Issue 3] Integer-paise time-ordered tracer (zero double-counting)
│   ├── intervention.py          # [NEW - Issue 3] 4-tier policy + analyst-auth gate + appeal state machine
│   └── [existing modules]       # [RETAIN] simulate, clean, features, preprocess, graph, models, federated, etc.
└── tests/
    ├── test_pipeline.py         # [RETAIN] All 11 existing tests
    ├── test_issue1_infra.py     # [NEW] HMAC key versions, bank MACs, replay/idempotency, DB isolation, audit chain
    ├── test_issue2_ml.py        # [NEW] Chronological non-leakage, local XGBoost, SHAP additivity, importances fix
    └── test_issue3_trace.py     # [NEW] Paise conservation, cycle handling, analyst auth gate, appeal PII isolation
```

---

## 3. Database Schemas (SQLite — Integer Paise & Trust Isolation)

### 3.1 Per-Bank Database (`data/banks/bank_{BANK}.db`)
Only the owning bank's accounts, transactions, local ML scores, and full customer appeal statements live here.

```sql
CREATE TABLE accounts (
    account_id TEXT PRIMARY KEY,
    account_token TEXT NOT NULL,         -- active versioned token e.g. tok_v1_<24hex>
    token_version TEXT NOT NULL DEFAULT 'v1',
    bank TEXT NOT NULL,
    kind TEXT NOT NULL,                  -- personal | merchant | employer
    opened_ts INTEGER NOT NULL,
    kyc_score REAL NOT NULL,
    restriction_status TEXT NOT NULL DEFAULT 'ACTIVE',
        -- ACTIVE | VERIFY_CHALLENGE | PENDING_ANALYST_AUTH | RESTRICTED | LIEN_ACTIVE
    held_paise INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE transactions (
    txn_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE NOT NULL,
    nonce TEXT NOT NULL,
    ts INTEGER NOT NULL,
    src_account TEXT NOT NULL,
    dst_account TEXT NOT NULL,
    src_bank TEXT NOT NULL,
    dst_bank TEXT NOT NULL,
    src_token TEXT NOT NULL,
    dst_token TEXT NOT NULL,
    amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
    channel TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'SETTLED', -- SETTLED | PENDING_REVIEW_HOLD | HELD | RELEASED | BLOCKED
    hold_reason TEXT,
    is_replay INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE local_scores (
    account_id TEXT PRIMARY KEY,
    xgb_prob REAL NOT NULL,
    fedsage_prob REAL NOT NULL,
    local_risk REAL NOT NULL,
    shap_top_json TEXT NOT NULL,
    updated_ts INTEGER NOT NULL
);

-- Unrestricted appeal text stays strictly inside the owning bank's DB
CREATE TABLE local_appeals (
    appeal_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    reason_code TEXT NOT NULL,           -- LEGIT_FAMILY_TRANSFER | BUSINESS_PEAK | SALARY_BONUS | OTHER
    customer_statement TEXT NOT NULL,    -- NEVER copied to hub.db
    evidence_ref TEXT,
    status TEXT NOT NULL DEFAULT 'OPEN', -- OPEN | UPHOLD | OVERTURN
    reviewer_note TEXT,
    created_ts INTEGER NOT NULL,
    resolved_ts INTEGER
);

CREATE TABLE seen_nonces (
    bank_id TEXT NOT NULL,
    nonce TEXT NOT NULL,
    ts INTEGER NOT NULL,
    PRIMARY KEY (bank_id, nonce)
);

CREATE TABLE idempotency_records (
    idempotency_key TEXT PRIMARY KEY,
    payload_sha256 TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_ts INTEGER NOT NULL
);
```

### 3.2 Central Privacy-Reduced Intelligence Hub (`data/hub.db`)
Contains **zero raw `account_id`s**, **zero `kyc_score`**, and **zero unrestricted `customer_statement` text**.

```sql
CREATE TABLE shared_signals (
    signal_id TEXT PRIMARY KEY,
    ts INTEGER NOT NULL,
    ts_bucket INTEGER NOT NULL,
    account_token TEXT NOT NULL,
    token_version TEXT NOT NULL,
    bank_id TEXT NOT NULL,
    auth_key_version TEXT NOT NULL,
    mac TEXT NOT NULL,
    local_risk REAL NOT NULL,
    propagated_risk REAL NOT NULL,
    velocity_band TEXT NOT NULL,         -- LOW | ELEVATED | BURST
    typology_flags_json TEXT NOT NULL,
    amount_band_paise TEXT NOT NULL      -- <1M | 1M-5M | 5M-10M | >10M (i.e. <10K..>1L INR)
);

CREATE TABLE cross_bank_edges (
    edge_id TEXT PRIMARY KEY,
    txn_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    src_token TEXT NOT NULL,
    dst_token TEXT NOT NULL,
    src_bank TEXT NOT NULL,
    dst_bank TEXT NOT NULL,
    amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
    channel TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'SETTLED'
);

CREATE TABLE interventions (
    case_id TEXT PRIMARY KEY,
    account_token TEXT NOT NULL,
    bank_id TEXT NOT NULL,
    recommended_level TEXT NOT NULL,     -- MONITOR | VERIFY | RESTRICT | RECOMMEND_LIEN
    enforced_level TEXT NOT NULL,        -- MONITOR | VERIFY | NONE_PENDING_AUTH | RESTRICT | LIEN_ACTIVE
    combined_risk REAL NOT NULL,
    tainted_paise INTEGER NOT NULL DEFAULT 0,
    workflow_state TEXT NOT NULL DEFAULT 'PENDING_ANALYST_AUTH',
        -- AUTO_ACTIVE (MONITOR/VERIFY) | PENDING_ANALYST_AUTH | ANALYST_APPROVED | RELEASED | UNDER_APPEAL | OVERTURNED
    assigned_analyst TEXT,
    rationale TEXT NOT NULL,
    updated_ts INTEGER NOT NULL
);

-- Hub holds ONLY structured appeal status & reason_code (no raw customer_statement)
CREATE TABLE hub_appeal_status (
    appeal_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    account_token TEXT NOT NULL,
    bank_id TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN', -- OPEN | UPHOLD | OVERTURN
    created_ts INTEGER NOT NULL,
    resolved_ts INTEGER
);

CREATE TABLE audit_logs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT UNIQUE NOT NULL,
    ts INTEGER NOT NULL,
    actor_type TEXT NOT NULL,            -- SYSTEM | MODEL | ANALYST | CUSTOMER
    actor_id TEXT NOT NULL,              -- e.g. analyst_01 or tokenized ref (no raw PII)
    action TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    details_json TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL
);
```

---

## 4. Integration & Decoupled Parallel Development

1. **Contracts Frozen First:** `API_CONTRACT.md` defines the exact JSON envelopes for **Transaction**, **Risk-Signal**, **Fund-Trace**, and **Intervention** plus **6 mock scenarios (`SCN-01`–`SCN-06`)** in `api/mocks/`.
2. **Independent Execution:**
   - **Issue 1 (Secure Banking Infrastructure)** builds `privacy.py`, `db.py`, `bank_service.py`, `audit.py`, and `init_banks.py` with unit tests against synthetic payloads.
   - **Issue 2 (Intelligent Fraud Detection)** builds `xgb_model.py`, chronological split evaluation, SHAP explainer, and `train_xgb.py` directly on `data/processed/features.parquet` + `transactions_clean.parquet`.
   - **Issue 3 (Fund Tracing & Customer Protection)** builds `tracer.py`, `propagate.py`, `intervention.py`, and React UI extensions (`LiveTrace.jsx`, `AuditLog.jsx`, `AlertQueue.jsx`) against `api/mocks/`.
3. **Minimal Integration Touchpoints:** Only `api/main.py` (router mounts) and `dashboard/src/api.js` (switching from mocks to live endpoints) connect the three tracks during Hours 12–16.
