# Track C Setup and Baseline Results

Read [TRACK_C_GUIDELINES.md](./TRACK_C_GUIDELINES.md) before beginning any
implementation stage.

## Git setup

- Current branch: `feat/issue-3-tracing-and-protection`
- Base commit: `92c430e8163d797ed64cd10fd2c1535f219ca035`
- `origin/develop` and `upstream/develop` both resolve to the base commit after
  fetching.
- The requested local feature branch already existed and was clean at that
  commit. There were no feature commits to merge or rebase. No matching
  `feat/issue-3-tracing-and-protection` branch exists on either remote; the
  local branch continues to track `origin/develop`.
- `main` was not used, changed, or merged. No push or merge into `develop` was
  performed.
- At verification time, the only worktree changes were the two new Track C
  setup documents.

## Existing implementation and boundaries

- Track A provides bank-local and hub SQLite databases, HMAC authentication,
  nonce/idempotency validation, integer-paise ledger operations, sender-side
  holds/releases, analyst authentication, audit chaining, and controlled
  synthetic replay.
- Existing analyst and ledger integration points include `require_analyst`,
  `authorize_ledger_action`, `get_tokenized_edges`, `settle_transaction`,
  `hold_transaction`, `release_hold`, `settle_held_transaction`, and
  `release_expired_holds`. Financial state and enforcement remain Track A
  owned.
- `api/routers_infra.py` exposes `RiskPredictorPort.predict_risk`,
  `InterventionPolicyPort.recommend_action`, and `INTEGRATION_HOOKS`. The
  current risk and intervention hook instances are simulated adapters, not
  live scoring or policy. Accepted ingestion remains pending processing.
- Track B provides per-bank XGBoost, chronological split support, TreeSHAP,
  and approved reason codes.
- Track C implementation files are absent: `propagate.py`, `tracer.py`,
  `intervention.py`, `api/routers_trace.py`, `tests/test_issue3_trace.py`,
  `LiveTrace.jsx`, and `AuditLog.jsx`. Trace, intervention decision, and
  appeal routes are also absent. The dashboard currently has Overview, Alerts,
  and Rings tabs; these must be preserved.
- No Track C feature code was implemented during setup.

## Python baseline

The first collection attempt could not import `imblearn`. Installing the
project-declared dependencies from `requirements.txt` resolved collection; the
environment is Python 3.13.

| Command | Result |
| --- | --- |
| `python -m pytest --collect-only -q` | 109 tests collected |
| Initial `python -m pytest -q` | 108 passed, 1 failed. The existing overview endpoint returned 503 because generated `data/raw/accounts.csv` and the processed pipeline data were absent. |

The failure was investigated against the repository's actual setup:
`README.md` and `Makefile` specify `make data` to generate synthetic raw data,
then `make run` (or `make run-fast`) to produce the processed files and
artifacts consumed by the API store. The pipeline reads configured raw
accounts/transactions, cleans them, and writes processed Parquet inputs; the
API store reads both those inputs and the existing pipeline artifacts. No
response was hardcoded and no test was modified.

The documented generator and fast pipeline were then run. Raw and processed
inputs were generated at the repository's default `data/` paths, which are
ignored by `.gitignore`. A temporary config directed pipeline artifacts to
`%TEMP%\\MuleTrace-TrackC-Outputs-20261211\\artifacts` so existing tracked
artifacts were not overwritten:

```text
python scripts/make_data.py
python scripts/run_pipeline.py --skip-baselines --rounds 15
```

Both completed successfully. The generator produced synthetic data for 15,000
accounts and 547,641 raw transactions. The fast pipeline took 258.0 seconds
and wrote processed Parquet inputs under `data/processed/`. Its artifacts were
isolated in the temporary directory and have been removed. The reduced run is
for generated API baseline data only; it is not a full model benchmark.

With the documented synthetic inputs available at the normal project paths,
the required full suite completed without a custom config:

| Command | Result |
| --- | --- |
| `python -m pytest -q` | **109 passed**, 5 warnings, 77.11 seconds |

Warnings were from existing PyTorch sparse invariant checks, SHAP pending
deprecations, and a Pandas 4 compatibility warning in `src/mulenet/features.py`.

## Dashboard baseline

| Command | Result |
| --- | --- |
| `cd dashboard; npm ci` | Exit 0; installed from the lockfile. `npm` reported 3 dependency audit findings (1 moderate, 2 high); none were auto-fixed. |
| `cd dashboard; npm run build` | Exit 0; Vite 5.4.21 production build succeeded. |

The build reported that its minified JavaScript chunk is 988.31 kB, above
Vite's 500 kB advisory threshold. No dashboard code or dependency manifest was
changed.

## Setup outcome

The feature branch is ready for Track C implementation from the synchronized
`develop` base. Existing pytest coverage passes after generating the documented
synthetic raw and processed inputs; those ignored inputs remain available under
`data/` for subsequent local test runs. No tracked artifacts, existing tests,
or feature behavior were changed.
