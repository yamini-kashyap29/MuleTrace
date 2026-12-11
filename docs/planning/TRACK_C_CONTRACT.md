# Track C Versioned Contracts and Synthetic Fixtures

This is an additive Track C contract for lifecycle events, risk evidence, and
fund-trace requests/responses. It does not replace the existing
[API_CONTRACT.md](./API_CONTRACT.md), transaction API, or existing dashboard
response shapes. New payloads carry `contract_version: "1.0"`; incompatible
changes require a new version.

The Python validators live in `src/mulenet/trace_contracts.py`. Deterministic
shared scenarios are in `api/mocks/scenarios.json`; edge-focused cases are in
`tests/fixtures/issue3/edge_cases.json`.

## Context and modes

| Field | Values | Meaning |
| --- | --- | --- |
| `synthetic_data_mode` | `MOCK`, `LIVE_SYNTHETIC` | Identifies mock fixture data versus a live run against the synthetic prototype. It is not a production or real-bank claim. |
| `amount_mode` | `EXACT_SYNTHETIC`, `BANDED_ESTIMATE` | Separately describes whether money is an exact synthetic paise amount or only a bounded estimate. |
| `history_completeness` | `COMPLETE`, `PARTIAL`, `UNKNOWN` | Describes the event-history evidence independently of amount mode. |

`amount_paise` is a strict positive integer and is mutually exclusive with
`amount_band_paise`. A band must include ordered
`amount_lower_bound_paise` / `amount_upper_bound_paise`; a band is never
silently converted into an invented exact value. Timestamps, orders, and
financial integers reject booleans, floats, and negative values. Currency is
currently `INR`.

`token_version` is nullable and is populated only when the source provides it.
The validator does not infer a key version from a token's appearance.

## Normalized lifecycle event

`LifecycleEvent` contains the version, unique `event_id`, ordered `event_order`,
`txn_id`, lifecycle `event_type`, `effective_ts`, tokenized source/destination,
bank codes, INR currency, amount or amount band, channel, optional token
version, reservation data, synthetic-data mode, and history source. It also
carries the distinct optional `initiated_ts` / `initiated_order` when known.
Initiation describes the transaction request; `effective_ts` describes the
later acceptance, settlement, hold, release, cancellation, or trace-boundary
classification.

Lifecycle values:

| Event | Fund-state meaning |
| --- | --- |
| `ACCEPTED` | Request/history record only; no destination credit. |
| `SETTLED` | Confirmed transfer credit, except a historical seed is not inferred as this event. |
| `HELD` | Requires explicit sender-reservation evidence, `reservation_bank == src_bank`, an exact matching `sender_reserved_paise`, and zero destination credit. |
| `RELEASED` | A real hold was released; sender availability is restored and the destination is not credited. |
| `SETTLED_AFTER_HOLD` | A previously held transaction settled; reservation is cleared and the destination credit is recorded once. |
| `CANCELLED` | Cancelled/blocked state; it does not credit the destination. |
| `EXPLICIT_EXIT` | A documented synthetic trace-boundary classification. It is not proof of an exit from an actual ledger. |

The `event_type_for_ledger_status()` adapter maps existing states without
claiming more than their evidence supports:

- `VALIDATED_PENDING_PROCESSING` -> `ACCEPTED`; it is not a settled credit.
- `PENDING_REVIEW_HOLD` -> `ACCEPTED`; that status alone is not reservation evidence.
- `HELD` -> `HELD` only when the caller provides sender-reservation evidence.
- `RELEASED` -> `RELEASED`.
- `SETTLED` after `HELD` -> `SETTLED_AFTER_HOLD`; otherwise -> `SETTLED`.
- `CANCELLED` and `BLOCKED` -> `CANCELLED`; neither credits the destination.
- `HISTORICAL_SEED` -> `ACCEPTED` with the original status/history source preserved. The initializer labels imported rows as historical seeds, not new live ledger settlements.

The adapter consumes facts; it does not mutate `api/db.py`, account balances,
reservations, or ledger statuses. `get_tokenized_edges()` provides ordered hub
edges with `status`, `reservation_bank`, `hold_expires_ts`, and `settled_ts`.
For `HELD`, the caller must additionally establish reservation evidence from
the Track A ledger before creating a normalized held event.

Event streams reject duplicate event IDs, conflicting content under an event
ID, and duplicate event orders. Events at the same timestamp are valid and use
`event_order` as the deterministic tie-breaker.

## Risk signal

`RiskSignal` contains:

- `account_token`, `bank`, `observation_ts`, and optional `observation_order`
- bounded `score` in `[0, 1]`
- `model_provenance` (`model_name`, `model_version`, `evidence_source`)
- `approved_reason_codes`, validated against Track B's existing reason-code allowlist
- `propagation_included`, so downstream consumers do not propagate an already-propagated score twice
- `evidence_completeness`, `history_completeness`, and `synthetic_data_mode`

A score and its linked accounts are investigative evidence, not proof or an
authorization to restrict an account.

## Trace request and response

`TraceRequest` requires `seed_txn_id`, `start_ts`, `start_order`, `as_of_ts`,
`synthetic_data_mode`, `amount_mode`, `history_completeness`, and `data_context`;
`as_of_order` and `scenario_id` are optional. `as_of_ts` is inclusive; when
`as_of_order` is supplied, same-timestamp events after that order are excluded.
The start is also inclusive and uses `start_order` to resolve same-timestamp
events. `resolve_seed_event()` requires one settled seed event whose effective
timestamp/order exactly match the request.

`TraceResponse` retains the documented names
`seed_account_token`, `seed_txn_id`, `seed_amount_paise`, `hops`,
`estimated_fund_locations`, and `conservation_check`, and adds
`contract_version`, `synthetic_data_mode`, `amount_mode`,
`history_completeness`, `attribution_method`, `uncertainty`, and
`limitations`.

`estimated_fund_locations` distinguish `RETAINED_IN_ACCOUNT`,
`RESERVED_AT_SENDER`, `EXITED_FROM_TRACE_BOUNDARY`, and `UNKNOWN`. Reserved
locations include `reservation_bank`, `sender_reserved_paise`,
`destination_token`, and `destination_credited_paise`; sender reservations are
counted once in the conservation total, never as an ICIC destination credit.
`conservation_check` includes `unknown_total_paise`, sender-reserved totals,
held destination credit, accounted total, discrepancy, and a double-count
flag. Exact conservation totals are not asserted for banded estimates; their
uncertainty bounds are mandatory.

The SCN-06 deterministic fixture uses FIFO attribution and a separately
classified trace-boundary exit. Expected final distribution:

| Location | Paise |
| --- | ---: |
| PYTM retained | 2,000,000 |
| PYTM reserved at sender | 11,500,000 |
| ICIC destination credit for held transfer | 0 |
| SBIN retained | 2,500,000 |
| Exit from defined synthetic trace boundary | 4,000,000 |
| Unknown | 0 |
| Seed / accounted total | 20,000,000 |
| Discrepancy | 0 |

The `EXPLICIT_EXIT` event is settled only in the synthetic scenario
classification. It does not claim that funds left an actual bank ledger.

## Scenarios and fixture coverage

`api/mocks/scenarios.json` keeps SCN-01 through SCN-06 in a single shared
fixture. SCN-01 represents authenticated acceptance as pending, not automatic
settlement. SCN-02 retains the invalid-signature 401/no-state-change case.
SCN-03 records idempotent retry, nonce replay, and payload-conflict behavior.
SCN-04 sets a legitimate high-activity risk fixture to `0.89` with a possible
`RESTRICT` recommendation and a release override; enforcement remains pending
analyst authorization. SCN-05 sets combined risk to `0.974`, attributed funds
to `11,500,000` paise, and `RECOMMEND_LIEN` pending analyst authorization;
account restriction remains inactive.

`tests/fixtures/issue3/edge_cases.json` adds duplicate/conflicting IDs,
same-timestamp ordering, splits/merges, a cycle, hold/release/settlement-after-
hold, incomplete history, an outgoing-before-arrival causal example, future
events, unrelated funds, a banded amount, and an intra-bank transfer.

## Track A funding coordination

`scripts/init_banks.py` currently gives a personal fixture account an opening
balance of only `5,000,000` paise. SCN-06's HDFC seed transfer is
`20,000,000` paise, so it requires a dedicated, adequately funded synthetic
scenario opening balance. The scenario fixture declares `20,000,000` paise for
its HDFC seed account; coordinate any database seeding with Track A. Do not
change the shared personal-account fixture or ledger balance checks to make the
scenario pass.

## Scope boundary

This stage defines and validates contracts/fixtures only. It does not add a
fund-tracing algorithm, change ledger state, create routes, or implement an
intervention workflow. Track A remains authoritative for settlement,
reservation, release, account balance, and enforcement state.

## Stage 3: audit-backed lifecycle history

`api/trace_history.py` reads `tokenized_edges` and the hub audit log from one
SQLite read snapshot, verifies the full chain with `verify_audit_chain()`, then
uses audit `seq` as the candidate lifecycle order. A cutoff with `as_of_order`
must identify an audit entry at that exact `as_of_ts`; otherwise the adapter
rejects the ambiguous cutoff. Events sharing a timestamp are ordered by audit
sequence.

Lifecycle effective times come from audit timestamps: ingestion records the
server-validated acceptance time, and Track A ledger operations record the
server time for hold, release, and settlement. The edge's `timestamp` is kept
separately as transaction initiation time. The adapter rejects backwards
effective timestamps and an acceptance time earlier than initiation. Hold
expiration is carried only as reservation metadata; it never supplies a hold
or release event time.

The adapter emits only the four supported audit actions, joined to tokenized
edge metadata. It cross-checks identifiers, banks, token endpoints, amounts,
transition ordering, reservation fields, settlement time, and the final edge
state. The latest edge state is used only as a consistency check against the
complete verified timeline; it is never used to rewrite a past as-of result.
An edge marked settled without a settlement audit produces `INCOMPLETE`
history and no fabricated settled event. Expiry alone never produces a
release.

`TraceHistoryResult.history_status` distinguishes `COMPLETE`, `INCOMPLETE`,
and `UNSUPPORTED_HISTORICAL_TRANSACTION`. A broken hash chain raises
`InvalidAuditChainError` (`INVALID_AUDIT_CHAIN`); impossible or conflicting
metadata raises `InvalidLifecycleHistoryError`. Results include only normalized
tokenized events and safe limitations, never raw account IDs, audit actors,
reasons, or raw audit details. The adapter is an internal API and does not
expose client-selectable database paths through HTTP.
The result status summarizes the loaded hub history; each normalized event's
`history_completeness` indicates its transaction-level evidence status.

The current audit actions are sufficient to reconstruct complete supported
post-ingestion lifecycles when their full sequence is present:
`TRANSACTION_ACCEPTED`, `TRANSACTION_HELD`, `TRANSACTION_SETTLED` (including
`from_held`), and `HOLD_RELEASED`. The adapter does not add a duplicate history
table or require a Track A schema change for those flows.

The audit history is not sufficient to claim complete history for every edge:
the initializer creates `HISTORICAL_SEED` edges without audit events, and
unsupported or unaudited state changes cannot be reconstructed. These rows are
reported as unsupported/incomplete and are never emitted as new settlements.
The existing chain also has no external anchor; it detects edits within the
surviving chain but cannot prove that all events were captured or detect
tail-truncation/full-database rewrites. Completeness is therefore limited to
the current hub snapshot, verified audit rows, and final-state cross-checks.

If Track A later requires complete coverage of imported historical activity,
the minimum extension is a versioned audit event emitted by the initializer
with explicit historical provenance (not a live `SETTLED` event). Any newly
supported cancellation/block transition likewise needs its own atomic audit
action. A stronger guarantee against tail truncation requires an externally
stored or signed periodic chain-head anchor; a second local history table would
not provide that guarantee.

## Stage 4: directed time-decayed risk propagation

`src/mulenet/propagate.py` consumes validated `LifecycleEvent` and
`RiskSignal` contracts. Only `SETTLED` and `SETTLED_AFTER_HOLD` create directed
source-to-destination exposure. Pending, held, released, cancelled, future,
and trace-boundary events do not create settled destination evidence. Input
events with duplicate IDs, duplicate orders, or repeated settlement
transactions are rejected.

For an eligible event, each evidence path is updated by:

```text
candidate = upstream_risk
            * attenuation
            * amount_weight
            * exp(-delta_t / tau_sec)
```

`delta_t` is the elapsed time from the signal observation on the first hop and
from the previous settlement on later hops. This makes multi-hop decay
accumulate from the original observation. The demonstration amount function is
`min(1, amount_paise / amount_reference_paise)`. A supplied reference is
treated as caller-approved; when it is absent or an edge has only a band,
amount weight is `1.0` and the output labels that hop as unweighted. No amount
reference is calibrated or enabled by default.

The defaults (`tau_sec=3600`, `attenuation=0.75`, `max_hops=5`) are
demonstration assumptions, not trained or calibrated thresholds. The
`DIRECT_HIGH_RISK_LINK` reason uses a demonstration score threshold of `0.5`,
also not calibrated. `RECENT_SETTLED_TRANSFER` means a hop's elapsed interval
is at most `tau_sec`. These labels explain evidence construction; they are not
fraud decisions.

Scores are propagated with maximum-based aggregation, never summed, and the
attenuation, amount weight, and decay factors are each bounded by one. Paths
cannot revisit a token or reuse a transaction, and propagation stops at
`max_hops`. Events are processed chronologically and signals can affect a
same-timestamp transfer only when an earlier comparable `observation_order`
is supplied. Earlier signals remain in the path evidence even when a later
signal is stronger.

Per-token output keeps `local_risk` and `propagated_risk` separate.
`combined_risk` remains `None` because no Track B aggregation contract has
been approved; a signal marked `propagation_included` is excluded as an
upstream source to prevent duplicate propagation. `evidence_path` retains
source model/version, observation time/order, tokens, transaction IDs, hop
times, decay factors, amount weights, and candidate scores. `hop_depth` is the
maximum retained path depth; `observed_ts` identifies the strongest retained
path, with all other observation times preserved in the paths.

Risk linkage is investigative evidence, not proof of fraud. Scores and
demonstration parameters do not authorize account restrictions or enforcement.

## Stage 5: chronological fund attribution

`src/mulenet/tracer.py` is a pure consumer of validated `LifecycleEvent`
objects. It does not read the ledger or database, authenticate an analyst,
train a model, or mutate balances. A trace must identify exactly one settled
seed event and match its effective settlement timestamp and, when supplied,
event order. If `start_order` is omitted, the seed event's authoritative order
is used. The as-of timestamp is inclusive; `as_of_order` excludes later events
at that same timestamp. Events are ordered by effective time with authoritative
event order resolving ties; a timestamp regression against event order is
rejected.

The implementation uses a chronological event sweep rather than ordinary BFS.
Funds can only be transferred after they arrive, while a hold creates a
sender-side reservation that can later be released or settled. A graph-only
walk has no way to enforce those time-dependent state transitions and can
incorrectly use a future arrival to fund an earlier transfer. Each event is
processed once after the seed anchor:

- `ACCEPTED` and `CANCELLED` do not credit a destination.
- `SETTLED` consumes only the seed-attributed amount available at its sender
  and credits that amount once.
- `HELD` moves the attributed portion to a transaction-specific reservation
  at the sender; the destination credit remains zero. The actual
  `sender_reserved_paise` is reported separately from the attributed portion.
- `RELEASED` returns only that transaction's reservation to sender
  availability.
- `SETTLED_AFTER_HOLD` consumes only the recorded reservation. Funds arriving
  after the hold are not substituted.
- `EXPLICIT_EXIT` is counted as exited only for
  `SYNTHETIC_TRACE_BOUNDARY_EXIT_NOT_ACTUAL_LEDGER_EXIT`. An unapproved
  classification is placed in the unknown category. Ordinary merchant
  settlements remain in-network locations.

The function accepts `attribution_method="FIFO"` for compatibility, but
reports `SEED_PRIORITY`: its inputs do not include complete non-seed opening
balances and commingled account history, so it cannot claim verified FIFO
across all customer funds. Exact mode maintains integer-paise lots and
checks, after each event prefix, that retained + sender-reserved + exited +
unknown equals the seed amount. Repeated event IDs with identical content are
deduplicated; conflicting IDs, duplicate event orders, inconsistent
transaction metadata, impossible lifecycle transitions, and repeated
settlements fail closed. Explicitly incomplete event history moves affected
seed-attributed balances to `UNKNOWN` rather than asserting exact locations.
Unreported omissions cannot be detected from the event list alone.

The `reservations` list is detail for the same reserved lots already represented
in `estimated_fund_locations`; it is not an additional conservation bucket.
Likewise, `conservation_check` is a nested view of the top-level totals, not a
second amount to add.

In `BANDED_ESTIMATE` mode, interval arithmetic produces conservative marginal
location bounds without selecting a midpoint. The corresponding bounds are
correlated: they must not be summed as if independently attainable. The joint
accounted range remains the seed amount range because every transfer partitions
existing attribution rather than creating principal. Exact total fields and
point discrepancy are left unset when the trace is banded; the response carries
the amount ranges and zero discrepancy range implied by the conservative
partition operations. Interval bounds can widen over successive splits and
merges; they describe feasible outer bounds, not a calibrated probability or
an exact allocation.

The seed-priority sweep sorts `E` input events in `O(E log E)` time. Exact lot
consumption can scan all current lots for each event, so the worst-case time is
`O(E^2)` and retained trace state is `O(E)`. Banded transfers aggregate
source lots before splitting, keeping the interval state bounded per account
or reservation, at the cost of broader provenance and amount bounds.

These are synthetic attribution estimates, not proof of fraud, a legal
recovery claim, or evidence that funds exited an actual bank ledger.

## Stage 6: intervention policy and compatibility adapter

`src/mulenet/intervention.py:evaluate_policy()` is a pure recommendation
function. It accepts a trusted combined-risk value and reports local-model and
propagated scores separately; it never calculates a combined score from them.
Reason codes are checked against the project allowlist used by
`BankXGBModel.approved_reason_codes()`. The accepted safe code-object shape is
`{"code": ..., "direction": "increases_risk"}`; raw SHAP feature names, feature
values, and contributions are neither required nor returned. Model provenance
is an optional allowlisted metadata object.

No approved four-tier intervention thresholds exist in the current project.
The `BankXGBModel.threshold` (default `0.5`) is a binary model operating point,
not an intervention policy. The configurable demonstration defaults are:

| Recommendation | Combined risk |
| --- | --- |
| `MONITOR` | below `0.40` |
| `VERIFY` | `0.40` to below `0.75` |
| `RESTRICT` | `0.75` to below `0.95` |
| `RECOMMEND_LIEN` | `0.95` through `1.00` |

These are prototype assumptions, not calibrated or legally meaningful
thresholds. A `RECOMMEND_LIEN` tier is capped at `RESTRICT` unless risk evidence
and trace history are complete, the lower bound of attributed funds is
positive, and at least one corroborating approved reason code is present.
Incomplete evidence is surfaced as a review flag and limitation. Legitimate
activity indicators are preserved for review with guidance to consider the
release/override pathway; high activity alone is not proof of money muling.
Amount outputs distinguish `EXACT_SYNTHETIC`, `BANDED_ESTIMATE`, and unavailable
attribution without filling an unknown amount with a fabricated value.

`RESTRICT` and `RECOMMEND_LIEN` always return
`enforced_level="NONE_PENDING_AUTH"`,
`workflow_state="PENDING_ANALYST_AUTH"`, and
`requires_analyst_review=true`. The policy does not settle a transaction,
mutate a balance, restrict an account, place a hold, or issue ledger authority.
An analyst must use the existing server-authenticated Track A authorization
and ledger interfaces for any later enforcement decision.

If `combined_risk` is missing, the result is
`status="MISSING_RISK_EVIDENCE"` and `recommended_level="PENDING_REVIEW"`.
Local and propagated scores are not substituted or combined. Invalid and
non-finite scores, unsupported reason codes, and malformed amount ranges are
rejected rather than converted to defaults.

`api/trace_adapters.py:TrackCInterventionAdapter` implements the existing
`recommend_action(account_token, risk_score, edges)` hook. It treats the
provided `risk_score` as trusted scoring-layer input and never fabricates a
score when it is absent. Latest-state edges may identify a bank for a matching
token, but they are not treated as complete lifecycle history or traced funds;
without separately supplied trace evidence, amount attribution and trace
completeness remain unknown. This preserves current ingestion behavior
(`risk_score=None`, `edges=[]`) as pending review with no settlement.

The adapter labels `MOCK` and `LIVE_SYNTHETIC` explicitly. Both remain
synthetic-demo evaluations; `simulated` distinguishes mock behavior from a
live run against the synthetic prototype. The module does not import the
router. Application startup can explicitly replace the placeholder after
`INTEGRATION_HOOKS` is initialized:

```python
register_intervention_adapter(INTEGRATION_HOOKS, TrackCInterventionAdapter())
```

The registration helper receives the hook mapping rather than importing or
mutating `api/routers_infra.py`, avoiding an import cycle and leaving shared
Track A routing code unchanged. The policy output is a recommendation only;
it does not implement an appeal-resolution endpoint or claim that a real lien
or restriction exists.

## Stage 7: persistent cases and authenticated API

`api/trace_cases.py` adds a Track C-owned additive hub migration. It creates
`track_c_schema_meta` (version 2), `trace_cases`, `trace_case_operations`, and
`trace_case_transactions` with `CREATE TABLE IF NOT EXISTS`; it does not alter
Track A tables or `api/db.py`. Case rows contain tokenized account/bank and
transaction references, structured approved codes, evidence identifiers,
exact synthetic amounts or uncertainty bounds, allowlisted model provenance,
context/mode labels, versions, workflow/decision identity, operation IDs, and
an optional opaque enforcement acknowledgement reference.
No free-text customer statement or rationale is accepted or stored. The
migration is non-destructive; Track A review is still required before this
schema is treated as an integration-approved shared contract.

Case creation, analyst decisions, and enforcement acknowledgements append
allowlisted audit events. Case mutations refuse to append to an invalid audit
chain. The chain is still unanchored and tamper-evident, not immutable. Decision
requests use strict `extra="forbid"` schemas, server-verified Bearer
credentials, opaque operation UUIDs, and optimistic `expected_version`
checks. Analyst identity is persisted from the authentication dependency, not
from request data. Duplicate operation IDs replay idempotently; reusing one
with conflicting content or a stale version is rejected.

`api/routers_trace.py` exposes protected routes at root and `/api`:

| Route | Authorization | Behavior |
| --- | --- | --- |
| `GET /trace/{account_id}` | Auditor or analyst | `{account_id}` must be an account token; requires `seed_txn_id`, `start_ts`, and `as_of_ts`, with optional authoritative order and explicit data context. |
| `GET /hub/signals` | Auditor or analyst | Returns tokenized signals and allowlisted reason codes only; unavailable provenance/order/propagation flags remain unavailable. |
| `POST /interventions/{account_id}/evaluate` | Analyst | Uses the selected server-side trace and risk sources, creates an idempotent case, and never enforces a recommendation. |
| `GET /interventions` and `GET /interventions/cases/{case_id}` | Auditor or analyst | Paginated case metadata and protected case details. |
| `POST /interventions/{case_id}/decision` | Analyst | Versioned structured approval, release, or override. `RECOMMEND_LIEN` remains recommendation-only. |
| `POST /transactions/{txn_id}/hold` | Analyst | Requires a case-bound pending transaction, explicit synthetic confirmation, bounded ledger TTL, and `HOLD` scope; reservation remains at sender. |
| `POST /transactions/{txn_id}/release` | Analyst | Releases only a sender reservation bound to that same case, with `RELEASE_HOLD` scope and a structured customer-protection reason. |

`PRIMARY_SYNTHETIC`, `ISOLATED_REPLAY`, and `MOCK_FIXTURES` resolve only to
server-configured directories or the checked-in fixture. Client paths are not
accepted. Mock cases are stored in the separately configured mock directory;
contexts are never silently combined. Ledger-backed routes do not depend on
`STORE.ready`.

The existing database has no authoritative model-provenance fields for
`risk_signals`; the route returns null provenance and does not invent a
combined score. Only an explicitly configured server-side risk provider may
supply trusted `combined_risk`; otherwise the stored score remains local
evidence and policy evaluation reports missing combined-risk evidence.

Track A has not supplied an account-wide restriction/restoration function.
`AccountRestrictionAdapter` is an explicit server-side port; absent an
implementation, decisions return `ENFORCEMENT_UNAVAILABLE` while the case
remains `ENFORCEMENT_PENDING`. Only a matching adapter acknowledgement with an opaque reference can mark
account enforcement `ENFORCED`. Adapter exceptions leave the operation pending
for idempotent reconciliation; a terminal failure must be explicitly
acknowledged. No Track C SQL changes account restrictions. A temporary
transaction hold uses the existing narrow ledger authority and can be
confirmed/released independently. If a ledger mutation commits but case
acknowledgement fails, retrying the same operation reconciles against the
case-bound ledger state.

Customer free-text appeals and evidence submission/resolution are deferred.
The mandatory structured `RELEASE`/`OVERRIDE` pathway remains available;
releasing an active temporary hold requires the case-bound transaction release
route. A legitimate-activity reason is recorded as a code only, never as
customer-authored text.

Integration blockers before merge:

- Track A must review and incorporate or explicitly approve the additive
  Track C hub migration.
- Track A must provide the account-level restriction/restoration adapter.
- Track B or the application must register a trusted combined-risk provider;
  the legacy simulated integration hook is not used as a fallback.

## Stage 8: dashboard context and evidence boundaries

The dashboard keeps the SCN-06 fund-trace fixture separate from the shared
scenario JSON so unrelated bank-local appeal examples are not bundled into the
frontend. Live traces call the authenticated Stage 7 route; replay controls use
the bounded replay APIs and never imply that accepted events settled. Bearer
credentials exist only in application memory.

`GET /audit` resolves `PRIMARY_SYNTHETIC`, `ISOLATED_REPLAY`, or
`SCENARIO_REPLAY` through server-configured paths. The dashboard passes the
selected scenario ID for scenario audit and case requests. It does not show
mock audit records because mock fixtures do not have a corresponding audit
chain; it never substitutes primary audit events.

Case listings persist recommendation/workflow metadata and provenance, but do
not persist trusted combined or propagated score values. The dashboard renders
those values as unavailable in case summaries; an explicit policy evaluation
shows only scores actually returned by the configured server-side providers.
Raw SHAP values and customer-authored evidence remain undisplayed.

## Stage 9: live synthetic scenario integration

The approved live synthetic scenarios are SCN-04, SCN-05, and SCN-06. Replay
uses the Track A authenticated ingestion and ledger APIs with stable transaction
references, fresh nonces/MACs, server timestamps, and bounded step advancement.
SCN-06 uses its isolated synthetic opening-balance fixture; ordinary account
balances and insufficient-funds checks are unchanged. Scenario-relative offsets
are display-only and do not backdate authenticated events.

Each scenario generation has a separate server-resolved database directory.
Reset advances the active generation and preserves earlier generation data; it
does not delete a replay directory. Replay operations include an idempotency
identifier and expected generation/cursor so a retry can recover a completed
step and stale or concurrent cursor advances are rejected.

SCN-04 and SCN-05 risk values are deterministic scenario fixtures, not trained
model predictions. They are reported with fixture provenance. SCN-06 has no
risk score and remains missing-risk evidence; the UI must not substitute zero
or silently fall back to mock data if a live request fails. The Live Trace page
can resume scenario status, shows the active generation and risk provenance,
and bounds scenario replay requests to five steps. Trace, case, and audit
requests use the same selected scenario context. Mock audit data remains
unavailable because it has no audit chain.
