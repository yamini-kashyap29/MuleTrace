# Track C Implementation

## Architecture

Track C is additive to the existing MuleNet application:

- `src/mulenet/tracer.py` performs chronological, seed-priority fund attribution.
- `src/mulenet/propagate.py` propagates timestamped risk evidence over settled transfers.
- `src/mulenet/intervention.py` converts trusted risk/evidence into an analyst-gated recommendation.
- `api/trace_history.py` verifies the hub audit chain and normalizes supported ledger lifecycles.
- `api/trace_adapters.py` adapts existing ingestion data without replacing Track A ledger ownership.
- `api/trace_cases.py` persists allowlisted case and decision metadata.
- `api/routers_trace.py` exposes protected trace, signal, case, hold, release, and decision routes.
- `api/scenario_replay.py` executes isolated deterministic synthetic scenarios.
- `dashboard/src/components/LiveTrace.jsx` and `AuditLog.jsx` render live/mock evidence and audit data.

Existing Overview, Alerts, and Rings remain in place. Track C adds Live Trace and Audit tabs.

## Ownership boundaries

- Track A owns bank authentication, ingestion, ledger balances, holdings, settlements, audit storage, replay paths, and account-wide enforcement adapters.
- Track B owns XGBoost/hybrid scoring and approved SHAP reason codes.
- Track C owns fund attribution, evidence propagation, policy recommendations, case metadata, protected case routes, and investigation UI.
- Track C does not update account balances or `restriction_status` with direct SQL.

## Lifecycle and trace algorithms

Lifecycle events are deduplicated by event ID. Reused IDs with conflicting content are rejected. Events are sorted by authoritative `event_order`, and effective timestamps must agree with that order. The seed must be the same settled transaction requested by the caller and must match the explicit timestamp/order cutoff.

The trace engine maintains integer-paise lower/upper lot bounds, seed-attributed availability, sender reservations, terminal exits, and unknown funds. Settlements consume available seed lots; held transfers reserve the sender and credit the destination zero; released reservations restore sender availability; settlement-after-hold clears the reservation and credits the destination once; explicit exits move funds to the synthetic trace boundary. Splits preserve lot paths. Merges combine lot bounds. Cycles and repeated terminal transitions are validated or conservatively accounted.

For exact synthetic amounts, conservation requires:

`seed = retained + reserved_at_sender + exited_boundary + unknown -/ no discrepancy`.

For banded estimates, exact totals are not asserted. Lower and upper bounds are carried through and displayed as ranges. Missing history is `UNKNOWN`, not zero.

Complexity: event deduplication and stream validation are O(E) on the typical case, with sorting O(E log E). Lot transfers require scanning seed lots by account/path; worst-case attribution is O(E x L), where L is the number of active lot ranges.

## Risk propagation

For each directed settled transfer, propagation uses:

`candidate = upstream_risk * attenuation * amount_weight * exp(-delta_t / tau_sec)`

`amount_weight` is `min(1, transaction_amount / approved_reference_amount)` when an approved exact reference exists. Otherwise it is 1.0 with a documented no-reference or amount-unavailable mode. `delta_t` is elapsed from the source observation for the first hop and from the previous settlement for a later hop on the same path. Aggregation is max-based. Local, propagated, and combined risk remain separate; without an approved combined-risk contract, combined risk is missing.

## Policy and enforcement

The prototype thresholds are:

- MONITOR below 0.40
- VERIFY 0.40 to below 0.75
- RESTRICT 0.75 to below 0.95
- RECOMMEND_LIEN 0.95 to 1.00

These are demonstration thresholds, not calibrated production thresholds. Missing or invalid risk produces pending review and never substitutes zero. Recommendation, authorization, hold/other enforcement, and acknowledgement are separate states.

Track C case storage uses versioned metadata and idempotency identifiers. Track A ledger authorization scopes remain narrow: `SETTLE`, `HOLD`, `RELEASE_HOLD`, or `SETTLE_HELD`; `ALL` is not used. Holds are bound to a transaction, reserve only at the sender, use bounded TTL, and are synthetic.

## Privacy

Shared APIs use account tokens. Shared responses do not include raw account IDs, local feature vectors, private balances, appeal text, evidence-file content, MACs, secrets, or raw credentials. Audit details contain allowlisted metadata only. Analyst identity is derived by server-verified bearer credentials; payload identity fields are not trusted.

## Scenario modes

MOCK responses are deterministic fixtures. LIVE_SYNTHETIC uses the real authenticated ingestion and ledger paths in isolated generation directories. SCN-04 and SCN-05 scores are fixture-backed, not trained inference. SCN-06 has no risk score. Scenario-relative offsets are display-only; authenticated, ledger, risk-observation, and audit timestamps use the server clock.

The latest upstream `develop` integration adds `api/ml_service.py` for
bank-local XGBoost inference and `src/mulenet/hybrid.py` for batch
bank-percentile fusion. The local service does not provide complete graph and
propagated inputs for a trusted per-account hybrid score; Track C therefore
does not manufacture a combined score or wire an unverified combined provider.
SCN-04/05 retain deterministic fixture provenance. Model-specific inference
requires separately generated model files in `artifacts/xgb`.

## Known limitations

- No complete live Track B account-token hybrid scoring provider is registered with the Track C policy route.
- No Track A account-wide restriction/restoration adapter is available.
- A lien is a synthetic recommendation only.
- Free-text appeal storage is deferred; the structured release/override path remains available.
- The audit chain is tamper-evident and unanchored, not immutable or externally witnessed.
- Historical activity without a complete supported audit timeline is incomplete or unsupported.

## Reproducible run

```powershell
cd C:\Users\Raksha\MuleTrace
python -m pytest -q
cd dashboard
npm ci
npm run build
```

Start the API and dashboard in separate terminals. The API requires existing
pipeline artifacts; run `python scripts\run_pipeline.py` if `/health` reports
`ready: false`.

```powershell
# Terminal 1, repository root
python -m uvicorn api.main:app --reload --host 127.0.0.1 --port 8000

# Terminal 2, repository root
Set-Location dashboard
npm run dev -- --host 127.0.0.1 --port 5173
```
