# PR: Issue #3 — Fund tracing and customer protection

## Target

Target branch: `develop`

Issue: upstream [Fund Tracing and Customer Protection](https://github.com/yamini-kashyap29/MuleTrace/issues/3)

This PR must not target `main`.

## Summary

Adds Track C fund tracing, risk evidence propagation, intervention policy/cases, authenticated trace APIs, replay scenarios, and React dashboard extensions. The branch also merges the latest upstream `develop` Track B model API/hybrid integration. It preserves existing Track A ledger authority and Track B model ownership.

## Files and areas changed

- Core tracing and policy: `src/mulenet/tracer.py`, `propagate.py`, `intervention.py`, `trace_contracts.py`
- Trace APIs: `api/trace_history.py`, `api/trace_adapters.py`, `api/trace_cases.py`, `api/routers_trace.py`
- Scenario replay: `api/scenario_replay.py`, replay/infra integration, scenario initialization
- Upstream Track B integration: `api/ml_service.py`, `src/mulenet/hybrid.py`, `scripts/benchmark_ml.py`
- Dashboard: Live Trace, Audit, App/API integration, intervention controls and CSS
- Tests: all `tests/test_issue3_*` files and scenario fixtures
- Documentation: Track C implementation, verification, demo, and contract documentation

## Features

- Seed-anchored chronological trace with exact and banded amount support
- Deduplication and split/merge/cycle handling
- Pending/held lifecycle semantics with sender reservation
- Release, settlement-after-hold, cancellation, boundary exit and unknown categories
- Risk propagation and pure policy evaluation
- Persistent, versioned, idempotent analyst cases
- Transaction hold/release routes through Track A ledger authority
- SCN-04, SCN-05, SCN-06 deterministic replay generations
- Context-aware audit and privacy-safe tokenized output
- Live Trace and Audit dashboard tabs

## Architecture decisions

- Track C never mutates balances or restriction status directly.
- Risk recommendations are separate from analyst authorization and confirmed enforcement.
- Scenario fixtures are visibly labeled as fixture-backed.
- SCN-06 is an actual synthetic ledger lifecycle; the boundary exit is analytical, not real cash-out.
- Scenario reset advances an isolated generation rather than deleting primary or replay databases.
- Replay/case/trace/audit share server-resolved data context.
- Credentials remain in React memory only.

## Test evidence

- Collection: 265 tests collected
- Track C: 156 passed
- Full suite: 265 passed
- `git diff --check`: passed
- `npm ci`: succeeded
- `npm run build`: succeeded
- Browser smoke: Live Trace and scenario/Audit context verified

## Demo

See [TRACK_C_DEMO.md](./TRACK_C_DEMO.md).

## Integration blockers

- No complete live Track B account-token hybrid score is registered with Track C policy evaluation; local inference and batch fusion are available, but complete trusted hybrid evidence is not.
- SCN-04/05 are fixture-backed rather than trained model inference.
- No Track A account-wide restriction/restoration adapter is available.
- Account-wide enforcement remains unavailable rather than inferred.
- No real lien capability exists.
- Credentialed deployments require HTTPS/TLS termination outside loopback.

## Acceptance checklist

- [ ] Existing static ring and ring visualization preserved
- [ ] Trace seed and as-of cutoff validated
- [ ] SCN-06 exact 20,000,000 paise conservation verified
- [ ] Held funds reserved at sender with zero ICIC credit
- [ ] SCN-05 remains pending analyst authorization
- [ ] SCN-04 legitimate release works
- [ ] Audit chain context verified
- [ ] Protected routes enforce server identity and role
- [ ] No direct balance/restriction SQL in Track C
- [ ] Full test suite passes
- [ ] Dashboard build passes
- [ ] PR targets develop
