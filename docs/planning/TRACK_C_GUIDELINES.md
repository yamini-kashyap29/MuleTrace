# Track C Setup and Engineering Guidelines

## Current branch setup

- Working branch: `feat/issue-3-tracing-and-protection`
- Integration base: `develop` at `92c430e8163d797ed64cd10fd2c1535f219ca035`
- Both `origin/develop` and `upstream/develop` resolve to that commit after fetch.
- The requested feature branch already existed locally, was clean, and had no commits beyond the integration base. No merge, rebase, or reset was needed to preserve its state.
- No matching feature branch exists on `origin` or `upstream`; the local branch currently tracks `origin/develop`. Do not push or change branch tracking as part of setup without a separate decision.
- `main` is not the development base.

## Scope and safeguards

Track C owns fund-trace attribution, evidence propagation, intervention recommendations, and investigation UI. Keep existing APIs and the Overview, Alerts, and Rings dashboard tabs. Use synthetic data only and integer paise for every monetary computation. Risk linkage is evidence, not proof; a model score must never automatically restrict an account.

Keep recommendation, analyst approval, and confirmed enforcement as distinct states. Only server-authenticated analysts may authorize enforcement. Never trust `analyst_id`, `actor_id`, or roles from request bodies. Track C must not modify account balances or restriction state directly; use Track A's authenticated authorization and ledger interfaces. Appeal statements and evidence remain bank-local, and shared responses/audit data must not expose raw customer identifiers or appeal text. Exact amounts are allowed only in explicitly labeled synthetic mode; amount bands require uncertainty bounds.

Do not reimplement bank isolation, HMAC authentication, nonce/idempotency checks, ledger settlement/holds, analyst authentication, audit-chain storage, replay, XGBoost, chronological splitting, or SHAP. Preserve the existing MuleNet dashboard and MIT attribution. Do not describe this educational prototype as production-secure or imply real liens, recovery, or law-enforcement actions.

Issue #3 is tracked in the upstream repository: [Fund Tracing and Customer Protection](https://github.com/yamini-kashyap29/MuleTrace/issues/3). Its latest corrections and the task requirements take precedence over conflicting examples in older planning documents:

- Anchor a trace to a unique `seed_txn_id`, start timestamp/order, and explicit as-of cutoff.
- A held transfer remains reserved at its sender bank; it is not credited to its destination.
- SCN-06 distribution: 2,000,000 paise retained at PYTM, 11,500,000 reserved at PYTM, 2,500,000 retained at SBIN, and 4,000,000 exited.
- Legitimate-customer release/override is mandatory; a full customer-facing appeal UI is optional.

## Existing implementation and integration interfaces

### Track A: data, authentication, and enforcement

- `api/db.py` provides isolated bank SQLite databases and a shared hub, with additive schema migrations and attached-database transactions.
- `api/auth.py` derives `AnalystIdentity` from server-verified bearer credentials. Reuse `require_analyst` and `authorize_ledger_action(identity, scope, reason)`; do not accept caller-supplied identity as authority.
- `api/ledger.py` exposes `get_tokenized_edges(...)` and capability-gated `settle_transaction`, `hold_transaction`, `release_hold`, `settle_held_transaction`, and `release_expired_holds`. Holds reserve funds at the sender; they do not credit the receiver. Ledger functions own financial mutations.
- `api/bank_service.py` validates bank HMAC, timestamp, nonce, and idempotency, then records accepted transactions as `VALIDATED_PENDING_PROCESSING`; ingestion does not settle them.
- `src/mulenet/audit.py` provides sanitized hash-chained audit writes and verification.
- `api/replay.py` and `/replay/start` / `/replay/reset` provide controlled synthetic replay through the authenticated ingestion path.
- `api/routers_infra.py` currently mounts ingestion, bank status, audit, and replay endpoints at both root and `/api`.

### Track B: model evidence

- `src/mulenet/xgb_model.py` contains per-bank XGBoost training/inference, TreeSHAP explanations, and allowlisted reason codes.
- `src/mulenet/preprocess.py` contains chronological splitting and train-fitted feature transforms.
- Track C consumes scores and approved reason codes; do not change model training, hybrid scoring, or SHAP modules without coordinating with Track B.

### Track C hooks and current gaps

- `api/routers_infra.py` declares `RiskPredictorPort.predict_risk(...)` and `InterventionPolicyPort.recommend_action(...)`; `INTEGRATION_HOOKS` currently contains simulated adapters. These placeholders are not live risk or intervention functionality and must not silently stand in for live data.
- `src/mulenet/intervention.py` provides a pure analyst-gated policy evaluator, and `api/trace_adapters.py` provides a compatibility adapter plus explicit hook registration. The router hook remains the simulated placeholder until application startup registers the adapter; current ingestion still supplies `risk_score=None` and empty edges.
- `get_tokenized_edges` returns pseudonymous hub edges, ordered by timestamp and including status and reservation metadata. It is the existing edge source for attribution, subject to the required seed, ordering, settlement, and as-of rules.
- Stages 2-7 have added versioned contracts/fixtures, audit-backed history, propagation, fund attribution, intervention policy, case persistence, authenticated trace/case routes, and focused tests. `api/main.py` mounts the Track C router at root and `/api`.
- The additive case tables are owned by `api/trace_cases.py` and do not alter Track A tables or `api/db.py`. Track A review/approval of this shared hub migration remains required before integration. Free-text appeals are deferred; customer release/override is implemented using structured reason codes.
- Track A has not provided an account-wide restriction/restoration operation. `api/routers_trace.py` exposes an explicit server-side adapter port and leaves enforcement pending/unavailable when no adapter is registered. It does not update `restriction_status` directly. Existing risk signals do not contain trusted combined-risk provenance; absent an explicitly configured provider, policy evaluation reports missing combined risk rather than using the simulated hook.
- The remaining planned Track C UI work is `dashboard/src/components/LiveTrace.jsx` / `AuditLog.jsx` and additive dashboard integration. Preserve Overview, Alerts, and Rings.
- `dashboard/src/App.jsx` currently exposes only Overview, Alerts, and Rings; `dashboard/src/api.js` currently wraps the existing read endpoints. Add functionality without removing or replacing those tabs.

## Ownership and coordination boundaries

Track C owns:

- `src/mulenet/propagate.py`, `src/mulenet/tracer.py`, `src/mulenet/intervention.py`
- `api/trace_cases.py`, `api/routers_trace.py`
- `tests/test_issue3_cases.py`, `tests/test_issue3_api.py`, `tests/test_issue3_trace.py`, and existing Stage 2-6 tests
- `dashboard/src/components/LiveTrace.jsx`, `dashboard/src/components/AuditLog.jsx`
- Additive changes to `dashboard/src/App.jsx`, `dashboard/src/api.js`, `dashboard/src/styles.css`, and relevant existing dashboard components

Coordinate before editing `api/db.py`, `api/auth.py`, `api/ledger.py`, `api/replay.py`, `api/routers_infra.py`, or ML modules. Track A owns authoritative ledger state, authentication, and financial enforcement. Track B owns model training, hybrid scoring, and SHAP. Prefer pure, deterministic functions and focused synthetic fixtures for independent Track C tests; integrate with the live bank/hub storage only through agreed interfaces.

## Baseline verification

The required Python and dashboard baseline commands and their actual results are recorded in [TRACK_C_BASELINE.md](./TRACK_C_BASELINE.md). Before any later implementation stage, read this file first and recheck the branch and worktree.
