# Track C Verification

## Measured test results

Environment:

- Platform: Windows
- Working branch: `feat/issue-3-tracing-and-protection`
- Integration base: `develop`
- Python suite: `265` tests collected
- Track C suite: 156 tests passed
- Complete suite: 265 passed, 5 warnings
- Dashboard: `npm ci` succeeded
- Dashboard build: succeeded
- `git diff --check`: passed
- Pylance syntax check for `api/scenario_replay.py`: no syntax errors

The following commands were run:

```text
python -m pytest --collect-only -q
python -m pytest -q
python -m pytest tests/test_issue3_api.py ... tests/test_issue3_trace.py -q
cd dashboard && npm ci && npm run build
git diff --check
```

The uploaded develop baseline reportedly contained 109 tests. The combined suite now contains 265 tests.

## Financial integrity acceptance

- Seed transactions are unique and required as an explicit anchor.
- `start_ts`, `start_order`, `as_of_ts`, and optional `as_of_order` are enforced.
- Effective event ordering comes from the verified audit sequence.
- Future events are excluded by inclusive time/order cutoffs.
- All calculations use integer paise or ordered integer bounds.
- Seed lots are initialized once and event IDs are deduplicated.
- Split, merge, cycle, hold, release, and settlement-after-hold cases have focused tests.
- Pending/accepted/cancelled lifecycle events do not credit destinations.
- Held funds reserve only at the sender and show zero destination credit.
- Release restores sender availability without settlement.
- Unknown funds are explicit and missing evidence is never converted to zero.
- Banded estimates remain ranges.
- SCN-06 exact synthetic conservation is 20,000,000 = 4,500,000 retained + 11,500,000 reserved + 4,000,000 boundary exit + 0 unknown. Discrepancy is zero.
- Attribution uses documented seed-priority assumptions.
- The SCN-06 boundary exit is explicitly not a real ledger cash-out or recovery claim.

## Security acceptance

- Trace and audit read routes use `require_auditor_or_analyst`.
- State-changing decision, hold, release, replay, and reset routes use `require_analyst`.
- Auditors cannot approve decisions.
- Identity and authority fields in payloads are not accepted as trusted identity.
- Risk alone never changes account restriction or ledger state.
- Policy recommendation, authorization, and enforcement acknowledgement are separate.
- Track C case storage SQL does not mutate balances or restriction status.
- Hold TTL is bounded by existing Track A limits.
- Operation IDs provide duplicate protection and expected versions prevent stale decisions.
- Concurrent decisions use version checks and idempotent operation records.
- Enforcement success is reported only after a confirmed ledger/adaptor result.
- Release requires the correct case and transaction binding.

## Security review

| # | Severity | File | Lines | Vulnerability | Confidence |
|---|----------|------|-------|---------------|------------|
| 1 | 🟡 MEDIUM | dashboard/src/api.js | 20-30 | Credential-bearing requests could be sent over non-local HTTP | 9/10 |

Selected follow-up: fix the highest-severity finding.

The dashboard now rejects credential-bearing requests from non-loopback HTTP hosts. It allows the existing loopback local prototype and HTTPS contexts. Docker deployment must terminate TLS or expose the UI/API only behind a TLS proxy for credentialed use.

## Privacy acceptance

- Shared trace/case/signal/audit responses use tokenized account references.
- Raw local model feature vectors are not returned.
- Local appeal text/evidence remain excluded by the deferred appeal design.
- Shared audit targets use token/case/scenario references, not raw account identifiers.
- The dashboard stores the entered credential only in React memory.
- No browser `localStorage` or `sessionStorage` credential persistence exists.
- No private key or known bearer credential was found in the frontend bundle.
- Environment variables contain only the API proxy target, not credentials.

## Replay acceptance

- Replay supports approved deterministic SCN-04, SCN-05, and SCN-06 scenarios.
- Scenario replay, trace, risk, case, and audit use a server-resolved generation/context.
- Scenario reset creates a new generation and preserves earlier generation data.
- Primary database directories are protected from replay reset.
- Stable scenario transaction references and operation IDs support idempotency.
- Cursor race, duplicate operation, stale generation, and stale cursor cases are tested.
- Accepted/pending transactions are not treated as settled.
- Missing SCN-06 risk remains missing instead of becoming zero.
- SCN-04/05 values are explicitly fixture-backed and not trained model output.

## Frontend acceptance

- Overview, Alerts, and Rings remain.
- Live Trace and Audit tabs work independently from overview artifacts.
- The trace view handles loading/error states and no silently switches from live failure to mock.
- The UI displays exact/ranged paise, sender reservations, hold TTL/release status, chronological order, graph lifecycle distinctions, and chain status.
- Approve, release, and override actions require confirmation and server-confirmed role state.
- The backend response is refreshed before the UI reports a server-confirmed state.

## Build results

`npm ci`:

- 103 packages added
- npm reported 1 moderate and 2 high dependency vulnerabilities
- No credential secrets were found in `dashboard/dist`

`npm run build`:

- 837 modules transformed
- Build succeeded
- Main bundle: 1,036.78 kB minified / 311.55 kB gzip
- A 500 kB chunk-size advisory was reported; this is not a build failure

## Browser smoke

The browser smoke test confirmed:

- Live Trace renders when overview data is unavailable.
- Mock SCN-06 renders exact conservation and sender reservation.
- Scenario context exposes SCN-04, SCN-05, and SCN-06.
- Audit remains context-aware and requests credentials before loading.

## Remaining dependencies

- Track A: account-wide restriction/restoration adapter.
- Track A: external/anchored audit continuity beyond the current verified chain.
- Track B: complete live account-token hybrid risk provider is not registered with Track C. Upstream now supplies local XGBoost inference and a batch fusion helper, but the complete trusted per-account hybrid input set is not available. Per-bank model files are generated separately and are not committed.
- Deployment: HTTPS/TLS termination for credentialed use outside loopback.

The initial UI 500 was reproduced with no process listening on `127.0.0.1:8000`.
This was a Vite proxy failure, not a missing or invalid artifact issue: with
the API started, `/health` returned 200 with `ready: true`, and `/overview`
returned 200 from the existing artifacts.
