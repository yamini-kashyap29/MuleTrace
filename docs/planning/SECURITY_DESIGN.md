# MuleTrace Security Design & Threat Model

**Project:** MuleTrace — Privacy-Preserving Cross-Bank Mule-Chain Detection and Real-Time Fraud Prevention  
**Original Base:** MuleNet (`MIT License`, Copyright (c) 2026 Bhuvan Patyal)  
**Scope:** Threat model, cryptographic & architectural security controls, operational safeguards, limitations, and security verification plan for the 3-member hackathon build.

---

## 1. Security Objectives

MuleTrace operates under simulated Indian banking constraints (DPDP Act 2023, RBI data-localisation/confidentiality norms, and RBI Digital Payments Intelligence Platform / MuleHunter.AI principles):

1. **Zero Raw PII Leakage Across Banks:** Customer account numbers, KYC scores, raw transaction histories, and free-text customer appeal statements never leave the owning bank's database.
2. **Inter-Bank Message Authenticity & Replay Resistance:** Every cross-bank transaction event and shared risk signal is authenticated by the originating bank and protected against tampering, spoofing, and replay.
3. **Financial Arithmetic Integrity:** Zero floating-point rounding errors or double-counting during multi-hop splits, merges, cycles, and holds.
4. **Human-in-the-Loop Authorization:** Automated ML/graph models cannot unilaterally impose account-level debit restrictions or statutory liens without explicit analyst authorization.
5. **Non-Repudiation & Tamper-Evident Auditing:** Every signal exchange, hold, restriction, analyst decision, and appeal resolution is recorded in an append-only SHA-256 hash-chained audit log.
6. **Leak-Free ML Evaluation:** Temporal ordering is preserved during model training and evaluation so future fraud patterns never leak backward into training metrics.

---

## 2. Threat Model (STRIDE + FinTech Domain Threats)

| Threat ID | Threat Category | Attack / Failure Vector | Impact | Mitigation Mechanism |
| :--- | :--- | :--- | :--- | :--- |
| **T1** | Information Disclosure (Cross-Bank) | Central hub or Bank B scrapes raw `account_id`, KYC score, or customer appeal text belonging to Bank A | Regulatory breach (DPDP Act / RBI confidentiality) | Strict DB isolation (`bank_{BANK}.db` vs `hub.db`); versioned HMAC-SHA256 pseudonymization (`tok_v1_<hash>`); appeal statements stored locally only (`reason_code` only in hub) |
| **T2** | Spoofing / Tampering | Rogue actor or compromised client injects forged risk signal or alters `amount_paise` / `src_bank` in transit | False freezes or missed mule chains | Bank-specific HMAC-SHA256 message authentication (`mac`, `auth_key_version`) verified before DB write or hub ingestion |
| **T3** | Replay / Double-Processing | Attacker or flaky network replays a valid signed transaction or reuses an `idempotency_key` with altered amount | Double-counting balances, false velocity spikes | `(bank_id, nonce)` uniqueness check + `±300s` timestamp skew window + `idempotency_key` payload-hash lock (`200` cached vs `409 Conflict`) |
| **T4** | Arithmetic Drift / Double-Counting | IEEE-754 float errors (`0.1 + 0.2`) or naive graph edge summation across cycles/splits | Corrupted lien recommendations exceeding stolen principal | Integer **paise** (`1 INR = 100 paise`) everywhere + `min(tainted[u], edge.amount_paise)` flow conservation solver |
| **T5** | Unauthorized Automated Harm | High false-positive score immediately locks a legitimate customer's debit access (e.g., wedding/trader) | Customer harm, regulatory complaints | Policy gate: models emit `RESTRICT_RECOMMENDED` / `LIEN_RECOMMENDED` (`PENDING_ANALYST_AUTH`); account debit restriction requires analyst sign-off |
| **T6** | Audit Log Tampering | Insider deletes or alters historical freeze/release decisions after an incident | Loss of forensic accountability | Append-only `audit_logs` table with cryptographic `prev_hash` -> `entry_hash` SHA-256 chaining and integrity verification endpoint |
| **T7** | Evaluation Data Leakage | Random `train_test_split` mixes future ring members/timestamps into training folds | Inflated offline PR-AUC that fails in live replay | Strict chronological train/val/test split (`ts_train < ts_val < ts_test`); `FeatureSpace` fit on train window only |

---

## 3. Security Mechanisms & Specifications

### 3.1 Versioned HMAC-SHA256 Account Pseudonymization
- **Purpose:** Link cross-bank hops consistently at the hub without exposing raw account IDs, while supporting key rotation.
- **Key Separation:** Uses a dedicated consortium pseudonymization keyring (`MULETRACE_TOKEN_KEYS`), completely separate from per-bank message authentication keys.
- **Format:**
  ```text
  tok_{version}_{hex_digest_24}
  Example: tok_v1_8a3f91c04e7b2d1a9c04e211
  ```
- **Computation:**
  Canonical JSON array `[version, bank_id, account_id]` serialized with `separators=(",", ":")` (preventing delimiter collisions) and signed with exact 32-byte (64-hex-char) keys from `MULETRACE_TOKEN_KEYS[version]`:
  `digest = hmac.new(key_bytes, json.dumps([version, bank_id, account_id], separators=(",", ":")).encode("utf-8"), hashlib.sha256).hexdigest()[:24]`
- **Rotation Behavior:** `version` defaults to `"v1"`. Multiple key versions (`v1`, `v2`) can coexist in `MULETRACE_TOKEN_KEYS`; tokenization keys remain consistent across restarts and must never be auto-generated per startup.

### 3.2 Separate Bank-Specific HMAC Message Authentication
- **Purpose:** Ensure only Bank `B` can originate transactions or risk signals claiming `src_bank = B` / `bank_id = B`, and detect any payload modification.
- **Key Separation:** Each bank owns an independent 32-byte (64-hex-char) secret keyring (`MULETRACE_BANK_AUTH_KEYS[bank_id][key_version]`) for `HDFC`, `ICIC`, `PYTM`, `SBIN`, validated to be strictly distinct across banks and disjoint from `MULETRACE_TOKEN_KEYS`.
- **Canonical JSON Envelope Signed (`src/mulenet/privacy.py:canonicalize_message`):**
  ```json
  {
    "auth_key_version": "k1",
    "bank_id": "HDFC",
    "msg_type": "TXN_INGEST",
    "payload": { "...all fields except mac, sorted keys, compact JSON, allow_nan=False..." }
  }
  ```
- **Verification:** `hmac.compare_digest()` constant-time check over the 64-char lowercase hex MAC; verifies `src_bank`/`bank_id`/`origin_bank` matches `bank_id`.
- **Failure Mode:** Any invalid or missing `mac`, unknown `auth_key_version`, or cross-bank key mismatch returns `401 Unauthorized` (`ERR_INVALID_MAC`) and logs a sanitized `INVALID_AUTHENTICATION` event to `hub.db:audit_logs`.

### 3.3 Replay Protection & Transaction Idempotency
- **Timestamp Window:** Incoming live events must satisfy `abs(server_now - event.ts) <= MAX_SKEW_SEC` (configurable, e.g., `300s` in live mode; replay mode uses an explicit `replay_session_id` + monotonically sequenced `nonce` verified by the replay harness).
- **Nonce Store:** `seen_nonces(bank_id, nonce, expires_ts)` in `bank_{BANK}.db` / `hub.db` rejects duplicate `(bank_id, nonce)` submissions with `409 Conflict` (`ERR_REPLAY_DETECTED`).
- **Transaction Idempotency:** `idempotency_records(idempotency_key, payload_sha256, response_json, status_code, created_ts)`:
  - Exact retry (`same idempotency_key` + `same payload_sha256`) returns the stored response idempotently without re-executing scoring, ledger updates, or signal emission.
  - Mutated retry (`same idempotency_key` + `different payload_sha256`) returns `409 Conflict` (`ERR_IDEMPOTENCY_MISMATCH`) and logs a tampering alert.

### 3.4 Integer Paise Financial Arithmetic & Held Funds
- **Rule:** All currency amounts in SQLite, Python domain models, tracing, holds, and API contracts are represented strictly as integer **paise** (`amount_paise: int`, where `₹1.00 = 100 paise`).
- **Conversion Boundary:** Legacy batch files (`transactions_clean.parquet` which stores float `amount_inr`) are converted once at DB seeding via `Decimal` arithmetic (`inr_to_paise()` with `ROUND_HALF_UP`).
- **Available Balance & Holds:** `balance_paise` is total balance including reserved funds; `available_paise = balance_paise - reserved_paise` with SQLite `CHECK (reserved_paise <= balance_paise)`. `HELD` funds remain at the sender bank (`0` credited to receiver) with bounded `hold_expires_ts`.
- **Single-Host Multi-DB Atomicity:** Cross-database ingestion and ledger settlement/hold operations use ONE SQLite connection with `ATTACH DATABASE`, `DELETE` rollback-journal mode, `PRAGMA synchronous = FULL`, `BEGIN IMMEDIATE`, and one `COMMIT` (not distributed two-phase commit).
- **Conservation Guarantee:** `sum(retained_paise) + sum(held_paise) + sum(cashed_out_paise) == seed_amount_paise` with **zero** tolerance (`discrepancy_paise == 0`).

### 3.5 Strict Separation of Local Records & Shared Intelligence
| Data Element | Local Bank DB (`bank_{BANK}.db`) | Central Hub DB (`hub.db`) |
| :--- | :---: | :---: |
| Raw `account_id`, `kyc_score`, `opened_ts` | Yes (owning bank only) | **Never** |
| Raw transaction ledger (`src_account`, `dst_account`) | Yes (own bank legs) | **Never** |
| Local feature vector (50 features) & SHAP values | Yes | **Never** |
| Unrestricted customer appeal text & evidence docs | Yes | **Never** |
| Versioned `account_token` (`tok_v1_...`) | Mapping stored locally | Yes |
| Privacy-reduced risk signal (`risk`, `velocity_band`, `typology_flags`, `amount_band_paise`) | Emitted outbound | Yes |
| Structured appeal metadata (`appeal_id`, `reason_code`, `status`) | Synced | Yes |

### 3.6 Server-Side Analyst Authorization Before Debit Restrictions
- **Credential Authentication (`api/auth.py`):** Protected endpoints require `Authorization: Bearer <analyst_id>:<64_hex_secret>` verified against `MULETRACE_ANALYST_KEYS` via `hmac.compare_digest()`. Client-supplied `analyst_id`/`actor_id` fields in JSON bodies are ignored.
- **Capability Isolation (`api/ledger.py`):** Only verified server-side gates (`authorize_ledger_action()`) may mint a process-sealed `InternalLedgerAuthority`; `issue_internal_authority()` is never exposed via HTTP.
- **Four Intervention Tiers (Member C Policy):**
  1. `MONITOR` — Passive telemetry; no customer impact.
  2. `VERIFY` — Step-up KYC / confirmation challenge; no debit freeze.
  3. `RESTRICT` — **Account-level outbound debit restriction** (simulated).
  4. `RECOMMEND_LIEN` — **Statutory lien recommendation on estimated tainted paise** (simulated).
- **Authorization Gate:** Without active ML/policy integration, ingested transactions remain `VALIDATED_PENDING_PROCESSING`. Account-level restrictions require verified analyst approval.

### 3.7 Tamper-Evident Hash-Chained Audit Log (`src/mulenet/audit.py`)
- Each row in `hub.db:audit_logs` stores contiguous `seq`, `prev_hash` (`"0"*64` for genesis), and `entry_hash = sha256(json([seq, event_id, timestamp, actor_type, actor_id, action, target_type, target_id, details_json, prev_hash]))`.
- Financial state changes and their success audit entries commit inside the same `ATTACH` `BEGIN IMMEDIATE` transaction so failed/rolled-back operations leave zero misleading success entries.
- **Limitation:** This unanchored local hash chain is **tamper-evident** (detects in-chain edits, gaps, and intermediate deletions), not globally immutable or non-repudiable against full-file rewrites or tail truncation by a filesystem attacker.

### 3.8 Chronological Model Evaluation (Zero Data Leakage)
- Replace random `train_test_split` in XGBoost & MuleTrace evaluation with chronological cutoffs based on transaction/account activity timestamps (`train_ts <= T1 < val_ts <= T2 < test_ts`).
- `FeatureSpace` statistics (medians, IQRs, correlation filters), `IsolationForest`, `weak.seeds()` thresholds, and `XGBClassifier` are fit **only** on the training time window.

---

## 4. Known Hackathon Limitations & Assumptions

1. **Key Management:** Keys are loaded from environment variables / local dev config rather than an external HSM/KMS (appropriate for single-host hackathon demo; must use KMS in production).
2. **Transport Layer:** FastAPI runs locally over HTTP in the demo; production deployment requires mTLS between bank nodes and the intelligence hub.
3. **Pseudonym Correlation:** Deterministic HMAC tokens allow the hub to join cross-bank hops across time buckets; a consortium-wide linkage attack by an honest-but-curious hub is mitigated by limiting hub data to risk bands and omitting PII, though formal Private Set Intersection (PSI) / Oblivious PRF is deferred to post-hackathon scope.
4. **Simulated FedAvg & GraphSAGE:** Existing in-process `federated.py` (`state_dict` averaging) and `models.py` (`MuleNet`) are retained as-is to keep zero heavy dependencies (`flwr`/`torch_geometric` excluded).

---

## 5. Security Verification Checklist

| Control | Test Identifier | Verification Method |
| :--- | :--- | :--- |
| Versioned HMAC pseudonymization | `SEC-01` | Verify `tok_v1_*` vs `tok_v2_*` determinism and zero raw `account_id` leakage in `hub.db` |
| Separate bank HMAC message auth | `SEC-02` | Tamper `amount_paise` or sign with Bank B's key for Bank A's message -> assert `401/403` |
| Replay & idempotency protection | `SEC-03` | Resend same `(bank_id, nonce)` -> `409`; exact `idempotency_key` retry -> cached `200`; mutated payload -> `409` |
| Integer paise conservation | `SEC-04` | Multi-hop fan-out + cycle trace -> assert `discrepancy_paise == 0` with `int` arithmetic |
| Analyst auth before debit restriction | `SEC-05` | Trigger `RESTRICT` score -> assert `accounts.status` remains `ACTIVE` until analyst `APPROVE` |
| Appeal PII isolation | `SEC-06` | File appeal with sensitive text `"Medical emergency for John Doe"` -> verify string absent from `hub.db` |
| Hash-chain integrity | `SEC-07` | Run `verify_audit_chain()` -> `True`; mutate 1 row in test DB -> `verify_audit_chain()` returns `False` |
| Chronological split non-leakage | `SEC-08` | Assert `max(train_ts) < min(test_ts)` in evaluation pipeline |
