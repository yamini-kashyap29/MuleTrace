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
  `digest = hmac.new(TOKEN_KEYS[version], f"{version}:{bank_id}:{account_id}".encode("utf-8"), hashlib.sha256).hexdigest()[:24]`
- **Rotation Behavior:** `ACTIVE_TOKEN_KEY_VERSION` defaults to `"v1"`. Verification/lookup helpers can accept multiple active key versions (`v1`, `v2`) during rotation without exposing raw IDs.

### 3.2 Separate Bank-Specific HMAC Message Authentication
- **Purpose:** Ensure only Bank `B` can originate transactions or risk signals claiming `src_bank = B` / `bank_id = B`, and detect any payload modification.
- **Key Separation:** Each bank owns an independent secret keyring (`MULETRACE_BANK_AUTH_KEYS[bank_id][key_version]`), e.g. `HDFC`, `ICIC`, `PYTM`, `SBIN` each have distinct secrets.
- **Canonical String Signed:**
  ```text
  {auth_key_version}|{bank_id}|{msg_type}|{idempotency_key}|{nonce}|{ts}|{canonical_sorted_payload_json}
  ```
- **Headers / Envelope Fields:** `bank_id`, `auth_key_version`, `nonce`, `ts`, `mac` (`hmac.compare_digest` constant-time verification).
- **Failure Mode:** Any invalid or missing `mac`, unknown `auth_key_version`, or cross-bank key mismatch returns `401 Unauthorized` (or `403 Forbidden`) and logs a `SIGNATURE_INVALID` event to `audit_logs`.

### 3.3 Replay Protection & Transaction Idempotency
- **Timestamp Window:** Incoming live events must satisfy `abs(server_now - event.ts) <= MAX_SKEW_SEC` (configurable, e.g., `300s` in live mode; replay mode uses an explicit `replay_session_id` + monotonically sequenced `nonce` verified by the replay harness).
- **Nonce Store:** `seen_nonces(bank_id, nonce, expires_ts)` in `bank_{BANK}.db` / `hub.db` rejects duplicate `(bank_id, nonce)` submissions with `409 Conflict` (`ERR_REPLAY_DETECTED`).
- **Transaction Idempotency:** `idempotency_records(idempotency_key, payload_sha256, response_json, status_code, created_ts)`:
  - Exact retry (`same idempotency_key` + `same payload_sha256`) returns the stored response idempotently without re-executing scoring, ledger updates, or signal emission.
  - Mutated retry (`same idempotency_key` + `different payload_sha256`) returns `409 Conflict` (`ERR_IDEMPOTENCY_MISMATCH`) and logs a tampering alert.

### 3.4 Integer Paise Financial Arithmetic
- **Rule:** All currency amounts in SQLite, Python domain models, tracing, holds, and API contracts are represented strictly as integer **paise** (`amount_paise: int`, where `₹1.00 = 100 paise`).
- **Conversion Boundary:** Legacy batch files (`transactions_clean.parquet` which stores float `amount_inr`) are converted once at DB seeding via `int(round(amount_inr * 100))`.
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

### 3.6 Analyst Authorization Before Debit Restrictions
- **Four Intervention Tiers:**
  1. `MONITOR` — Passive telemetry; no customer impact.
  2. `VERIFY` — Step-up KYC / confirmation challenge; no debit freeze.
  3. `RESTRICT` — **Account-level outbound debit restriction**.
  4. `RECOMMEND_LIEN` — **Statutory lien recommendation on estimated tainted paise**.
- **Authorization Gate:**
  - When ML + propagation exceeds `RESTRICT` or `RECOMMEND_LIEN` thresholds, the system creates an intervention record in `PENDING_ANALYST_AUTH` state and may flag/stage an individual risky transfer as `PENDING_REVIEW_HOLD` (configurable simulated transaction-level hold) without locking the entire customer account's debit capability.
  - Account status in `bank_{BANK}.db` only transitions to `RESTRICTED` or `LIEN_ACTIVE` **after** an authenticated analyst submits `APPROVE` via `POST /interventions/{case_id}/decision` with a non-empty `analyst_id` and `rationale`.

### 3.7 Hash-Chained Append-Only Audit Log
- Each row in `audit_logs` stores `prev_hash` (the `entry_hash` of `seq - 1`, or `"0"*64` for genesis) and `entry_hash = sha256(f"{seq}|{event_id}|{ts}|{actor_type}|{actor_id}|{action}|{target_type}|{target_id}|{canonical_details}|{prev_hash}")`.
- Any manual modification or deletion of an intermediate row breaks `verify_audit_chain()`.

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
