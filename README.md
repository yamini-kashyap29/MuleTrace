# MuleNet

Cross-bank money mule detection that never moves customer data, and never uses
a confirmed fraud label.

![tests](https://github.com/USERNAME/mulenet/actions/workflows/tests.yml/badge.svg)
![python](https://img.shields.io/badge/python-3.11-blue)
![license](https://img.shields.io/badge/license-MIT-green)

Final year project. Python + PyTorch on the model side, FastAPI + React on the
product side.

![dashboard](artifacts/figures/ui_overview.png)

---

## The problem

A money mule account is a real account, opened with valid KYC by a real person,
that has been rented or sold to a fraud operator. Stolen money lands in one,
gets forwarded through four to eight more inside a few minutes, and is cashed
out. India flagged **524,121** suspected mule accounts and VPAs in March 2026
alone. Of the ₹2,294 crore lost to cyber fraud in 2022, **₹0.57 crore** made it
back to victims — a recovery rate of 0.02%.

Three things make this genuinely hard, and each one shapes a design decision
here:

**1. No single bank can see the chain.** A laundering path hops HDFC → Paytm →
SBI. Each bank holds one link and, in isolation, that link looks like an
ordinary transfer. Pooling the data would fix it, and the DPDP Act 2023 plus
RBI confidentiality norms make pooling illegal.

**2. Labels arrive months late, if at all.** An account is confirmed as a mule
when a police complaint closes, typically 3–6 months after the money is gone.
Any supervised model is training on a pattern the operators have already moved
on from.

**3. Another alert is not a solution.** 85–95% of AML alerts are false
positives; only 1–5% lead to a filing. An institution running 10,000 alerts a
day burns roughly 4,500 analyst hours a day on nothing. A model that adds
volume to that queue makes the problem worse.

## What this does about it

| Constraint | Response |
|---|---|
| Data cannot be shared | FedAvg over bank-owned subgraphs. Only weights cross the wire, and the round transcript records that zero customer records did. |
| Labels are unavailable | A typology rule produces high-precision, low-recall weak positives; a non-negative PU objective generalises past it. Ground truth is loaded once, at the end, only to score. |
| Alerts are worthless without context | Flagged accounts are clustered into rings, and each alert ships as a case note with named evidence and a recommended action. |

Everything runs on a laptop. No GPU, no cloud, no Kaggle download required —
the simulator generates the data.

---

## Results

15,000 accounts across 4 banks. 547,641 raw transactions → 535,877 after
cleaning. 2.68% of accounts are mules, in 60 planted rings.

Both of the first two rows score **exactly the same inputs**: every bank applies
a model to its own subgraph and its own customers only. The single difference is
what the weights learned from.

| | PR-AUC | Recall @1% FPR | Best F1 |
|---|---|---|---|
| Typology rule alone | 0.443 | 0.428 | 0.599 |
| Siloed — each bank trains alone | 0.808 | 0.811 | 0.764 |
| **MuleNet — federated** | **0.832** | **0.831** | **0.813** |
| Centralised — all data pooled | 0.732 | 0.672 | 0.667 |
| *Supervised HGB (needs labels)* | *0.954* | *0.941* | *0.953* |

Per bank, federation helped every one of them:

| Bank | Solo PR-AUC | Federated | Δ |
|---|---|---|---|
| HDFC | 0.817 | 0.830 | +0.013 |
| ICIC | 0.831 | 0.846 | +0.015 |
| PYTM | 0.804 | 0.805 | +0.002 |
| SBIN | 0.791 | 0.856 | **+0.066** |

Note where the gain lands: SBIN, whose book contributed the fewest usable seeds,
gains six points. PYTM, which was already doing fine on its own data, gains
almost nothing. That is the expected shape of a federated benefit and it is a
better result than a uniform lift would have been.

Ring level, at a 5% alert budget: **100% of planted rings surfaced** (60/60),
with 87.8% of members caught on average. All 25 rings the system assembled
spanned more than one bank.

Customer records exchanged between banks over 20 federated rounds: **0**.

### Three findings worth reading twice

**Pooling the data did not win.** The centralised model — all four banks' graphs
merged, the thing the regulation forbids — scored PR-AUC 0.732, *below* both
siloed and federated. Popular merchants are shared by every bank, so on the
pooled graph two unrelated accounts sit two hops apart through a common payee
and message passing smooths the signal away. The per-bank subgraphs are sparse
enough to avoid it. Federation turns out to buy shared learning without
inheriting that problem, which is a better argument for it than the one this
project started with.

**The model nearly doubles its own seed rule.** The typology rule that generates
the weak labels scores 0.443 on its own. The model trained on those labels
reaches 0.832. It is not memorising the rule; the graph is doing real work.

**The supervised baselines caught a bug in this repo.** Their cross-validated
PR-AUC came back as exactly 1.0000 while their test score sat around 0.95. That
gap is the signature of a leak, and it was one: SMOTE was being applied to the
training set *before* the CV split, so synthetic copies of the same positive
landed in both the train and validation folds. Moving the sampler inside an
`imblearn` Pipeline, where it runs per fold, dropped CV to a believable
0.83–0.85. The fix is in `baselines.py` and the reasoning is in its docstring.

The supervised numbers are the honest upper reference, not a target. They were
handed several hundred confirmed labels that in production would not exist for
another six months.

### Charts

![results](artifacts/figures/results.png)

Where mules separate from ordinary accounts. `ft_total` is the windowed
throughput feature described below — the one that came out of a failure:

![features](artifacts/figures/feature_separation.png)

![per bank](artifacts/figures/per_bank.png)

The alert queue and the money-flow graph. Selecting an account opens its case
note, its two-hop network, its last 50 transactions and its full feature vector:

![alerts](artifacts/figures/ui_alerts.png)

Rings assembled from the queue. Every ring found here crosses bank boundaries,
so no single member bank could have seen it end to end:

![rings](artifacts/figures/ui_rings.png)

All of it is regenerated by `scripts/make_figures.py` and `scripts/screenshot.py`.

---

## Running it on Colab

Upload `mulenet.zip`, open `notebooks/MuleNet_Colab.ipynb`, run all. About six minutes on the
free CPU runtime -- no GPU, no Kaggle download. The notebook walks through cleaning, features
and the weak-label rule cell by cell, then runs the full pipeline and renders the interactive
report inline.

## Running it locally

```bash
pip install -r requirements.txt
# torch cpu build is plenty:
#   pip install torch --index-url https://download.pytorch.org/whl/cpu

make data     # generate the raw multi-bank extract  (~10s)
make run      # full pipeline, writes artifacts/     (~6 min with baselines)
```

Then, in two terminals:

```bash
make api      # FastAPI on :8000
make dash     # Vite dev server on :5173
```

If the dashboard shows `Error: 500`, check that the API is running at
`http://127.0.0.1:8000/health`. When the API is stopped, Vite cannot proxy
`/api/overview` and returns a proxy error. Start `make api` in one terminal
and `make dash` in another. If `/health` responds with `"ready": false`, run
`make run` first to regenerate the required pipeline artifacts.

Or skip the servers entirely -- `make report` writes `artifacts/mulenet_report.html`,
one self-contained file with the alert queue, the ring networks and every case note
embedded in it. No server, no build step, works offline. That is the easiest thing to
demo from and the easiest thing to email.

Shortcuts:

```bash
make run-fast                              # skip the CV baseline search
make report                                # standalone interactive html
make figures                               # charts for the report
make test                                  # 11 smoke tests
python scripts/run_pipeline.py --dp 0.01   # federated with DP noise on updates
python scripts/dp_sweep.py                 # privacy/utility curve
```

### Synthetic ML comparison

```bash
python scripts/benchmark_ml.py --accounts 2000 --rings 30
```

This compares the typology rule, per-bank XGBoost, FedGraphSAGE and a hybrid
score on chronological, ring-disjoint synthetic cohorts. Hybrid weights are
selected on validation data; test metrics are written to
`artifacts/b3_benchmark.json`. Scores are rankings, not calibrated fraud
probabilities. Fund interception is not measured by this benchmark.

### B4 — ML API integration

Train the per-bank XGBoost models from the deterministic synthetic simulator:

```powershell
python scripts\train_xgb.py --accounts 2000 --output artifacts\xgb
$env:MULETRACE_XGB_MODEL_DIR = "artifacts\xgb"
```

The script writes `xgb_HDFC.json`, `xgb_ICIC.json`, `xgb_PYTM.json`,
`xgb_SBIN.json` and matching metadata files. Model files are generated locally
and are not committed. The API loads the bank-specific model on demand from
`MULETRACE_XGB_MODEL_DIR` (default: `artifacts\xgb`).

Run the API from the repository root:

```powershell
python -m uvicorn api.main:app --reload --port 8000
```

`POST /transactions/ingest` returns the local XGBoost score, evidence
availability, approved SHAP reason codes, `missing_features`,
`feature_coverage` and `assessment_incomplete`. The score is the uncalibrated
XGBoost `predict_proba` output, not a calibrated fraud probability. Inference
reads only the sender's bank database, resolves the account token there, and
uses completed local transfers strictly before the earlier of the signed
transaction timestamp and current server time. It
excludes pending, held, cancelled and released records; settled transfers are eligible only when
their settlement timestamp is also before the cutoff. The existing B1 feature
builder and feature units are reused. The bank database does not currently
contain KYC or account-opening metadata, so those model inputs use B1's
zero-default compatibility behavior and are reported as missing. Fewer than
two completed local transactions, a missing model, or an inference failure
produces an explicitly unavailable/incomplete assessment. Incomplete evidence
keeps the transaction pending review; it does not settle or restrict funds.
Graph evidence is currently reported unavailable. Propagated evidence is
accepted only from trusted server context and is never read from client request
fields. The live API does not use the population percentile combiner on a
single account.

The following endpoints are mounted both at the root and under `/api`:

```text
GET /benchmarks
GET /accounts/{account_token}/explain?bank_id=HDFC
```

`/benchmarks` serves the generated synthetic report at
`artifacts\b4_benchmark.json`. Generate or refresh it with:

```powershell
python scripts\benchmark_ml.py --accounts 2000 --rings 30 --output artifacts\b4_benchmark.json
```

The account explanation endpoint requires an authenticated analyst, auditor
or admin. Detailed local feature values and SHAP contributions are returned
only by that authorized endpoint; transaction ingestion exposes allowlisted
reason codes only.

The B4 run on 2,000 synthetic accounts (1,200 train / 300 validation / 500
test; 160 test positives) produced:

| Model | PR-AUC | Recall @5% FPR | Ring recall @5% alert budget | Precision @5% |
|---|---:|---:|---:|---:|
| Rule-Based | 0.4135 | 0.1375 | 0.5652 | 0.88 |
| XGBoost | 0.6436 | 0.3938 | 0.6957 | 0.92 |
| FedGraphSAGE | 0.2849 | 0.0375 | 0.3043 | 0.28 |
| Hybrid MuleTrace | 0.5251 | 0.2063 | 0.4348 | 0.60 |

These are results from one synthetic run, not production guarantees. Validation
selected hybrid weights of 0.65 XGBoost / 0.25 graph / 0.10 propagated. The
hybrid did not outperform XGBoost in this run; fund interception was not
measured because tracing is not integrated into the benchmark.

---

## Pipeline

```
scripts/make_data.py
   simulate 4 banks, 15k accounts, 90 days, plant 60 laundering rings,
   then dirty the extract on purpose
        |
        v
1  clean.py        11 rules, every removal counted and reported
2  features.py     58 account features, mostly temporal
3  preprocess.py   skew correction, robust scaling, variance + correlation
                   pruning, stratified 3-way split
4  graph.py        account graph, plus the per-bank views
5  weak.py         typology seeds -> weak positives + reliable negatives
6  train.py        solo model per bank            (the status quo)
7  federated.py    FedAvg over the same views     (MuleNet)
8  train.py        centralised on the pooled graph (ablation)
9  baselines.py    tuned supervised models         (upper reference)
10 rings.py        Louvain over the flagged subgraph
   explain.py      robust z-scores -> named evidence
   report.py       evidence -> case note
11 evaluate.py     PR-AUC, recall@FPR, precision@k, ring recall
        |
        v
artifacts/  ->  api/  ->  dashboard/
```

### 1. Cleaning

The simulator writes a deliberately broken extract, because a clean CSV teaches
nothing. It contains duplicate rows from a re-run batch job, nulls in `amount`
and `channel`, sign-flipped amounts from a debit/credit mapping bug, timestamps
400 days in the future from a timezone mix-up, foreign-currency rows, and
sub-rupee penny tests.

Eleven rules handle it. Two are worth calling out:

- **Near-duplicates.** Exact `txn_id` duplicates are trivial. The nasty case is
  the same transfer landing twice under different IDs, which is what a retried
  batch does. Same pair, same amount, within 90 seconds counts as one.
- **Winsorising, not deleting.** Extreme amounts get capped at the 99.95th
  percentile and flagged, not dropped. A few genuine corporate transfers live up
  there and deleting them removes real edges from the graph.

Sign errors are *repaired* rather than dropped — they are a known mapping bug,
and those are real transactions.

`artifacts/cleaning_report.csv` has the per-rule counts.

### 2. Features

58 features per account. The ones that carry the model are all temporal, and the
strongest group came out of a failure.

The obvious features — pass-through ratio, share of debits that leave fast — all
performed badly at first. The reason is that a rented account still runs its
owner's ordinary life: salary, groceries, UPI to friends. Laundering is a
*minority* of its rows, so any ratio over the whole history gets diluted to
nothing. `fast_forward_ratio` peaked at 0.22 across the entire population.

The fix is **windowing**. Bucket each account into 6-hour windows and take
`min(money_in, money_out)` per window:

- A salaried account has a big credit and small debits → min is small.
- A festival collection or small trader has big credits and few debits → min is small.
- A conduit needs both, in the same window → min is large.

`ft_total` alone reaches AUC 0.945. `ft_buckets`, `ft_balance_at_max` and
`n_fast_out_1h` follow. Counts beat ratios throughout, for the dilution reason
above.

### 3. Weak supervision, not labels

`weak.py` encodes one rule an investigator would recognise:

> throughput in the top 2% of this bank's book, **and** in its busiest window
> over 75% of everything received was forwarded on, **and** at least two
> transfers left within an hour of money arriving, **and** it is not a merchant.

On the test data that fires on 176 accounts at **precision 1.00, recall 0.44**.
Percentiles are computed *within each bank*, so a bank can evaluate the rule on
its own book without knowing anything about the others — which is what makes the
federated setup work at all.

Those seeds feed the non-negative PU risk estimator (Kiryo et al., 2017).
Treating the unlabelled pool as clean negatives biases the model badly, because
a couple of percent of it really is positive; nnPU subtracts that expected
contamination out and clamps the negative term at zero. The class prior is
backed out of the rule's assumed recall, and `scripts/dp_sweep.py`'s structure
makes it easy to sweep that assumption.

### 4. Model

GraphSAGE trunk, written directly on `torch.sparse` — `torch_geometric` pins
hard to a specific torch build and neighbourhood aggregation is fifteen lines.
Two heads:

- a decoder that rebuilds the node's own feature vector (self-supervised)
- a scoring head trained under the PU risk against the seeds

The reconstruction term is what stops the scoring head collapsing onto the seed
rule. It has to keep an embedding that explains the account's whole behaviour,
so accounts sitting next to seeds in the money graph get pulled up even when
their own numbers are unremarkable — which is precisely the middle-hop mule the
rule misses.

Final risk = 0.70 × head probability + 0.10 × reconstruction error + 0.20 ×
isolation forest over the raw features. All three rank-normalised first; raw
magnitudes are not comparable across banks.

### 5. Federation

`federated.py` implements FedAvg by hand rather than through `flwr`. The whole
claim is that no customer data crosses the wire, and that is far easier to show
an examiner when the only object passed between client and server is a
`state_dict` you can print. Per-client update clipping and optional Gaussian
noise are in the same file; `federated_transcript.csv` logs what moved each
round.

`graph.bank_view()` is the honest part. A bank sees only edges where **both**
endpoints are its own customers, and zero features for everyone else. It knows a
counterparty account number exists; it knows nothing about that account's
behaviour. Every cross-bank hop is invisible.

### 6. Rings and case notes

A single flagged account is not actionable — freezing it just tells the operator
to route around it. Louvain community detection over the flagged subgraph
assembles rings; only flagged account IDs are shared to do this, which is the
same signal-sharing model RBI's DPIP uses, not raw data sharing.

`explain.py` finds each account's biggest deviations using median/IQR z-scores
(mean-based z would be dragged around by the tail on these distributions) and
its structural context. `report.py` renders that as a case note. There is an LLM
hook in `polish()`, deliberately unwired: if the API is down mid-viva, the
template output has to stand on its own.

Sample:

```
CASE NOTE  ·  PYTM0004417  ·  PYTM
================================================================
Risk score : 0.999  (CRITICAL)
Ring       : cluster 4

Why it was flagged
----------------------------------------------------------------
  - 412,880 of throughput, i.e. money that arrived and left again
    inside the same 6h window
  - in its busiest window 97% of everything received was forwarded on
  - 6 transfers sent within an hour of receiving money
  - account is only 74 days old

Network
----------------------------------------------------------------
  - 9 distinct senders, 3 distinct recipients
  - 4 counterparties already flagged (33% of the neighbourhood)
  - money crosses into HDFC, SBIN

Recommended action
----------------------------------------------------------------
  Hold outgoing credit transfers on the full cluster 4 pending review,
  pull 90 days of statements for every member, and prepare an STR.
```

---

## Layout

```
config.yaml              every tunable, one file
src/mulenet/
  simulate.py            multi-bank generator + deliberate data quality issues
  clean.py               cleaning rules + audit report
  features.py            58 account features
  preprocess.py          scaling, pruning, splits, resampling
  graph.py               graph build + per-bank views
  weak.py                typology seed rules
  models.py              GraphSAGE, nnPU risk, MuleNet
  train.py               local training loop
  federated.py           FedAvg, clipping, DP noise
  scoring.py             risk ensemble, alert queue
  rings.py               Louvain clustering, ego networks
  explain.py             evidence extraction
  report.py              case note rendering
  baselines.py           tuned supervised comparators
  evaluate.py            metrics (no accuracy, on purpose)
scripts/
  make_data.py           generate the raw extract
  run_pipeline.py        everything end to end
  make_figures.py        charts for the report
  make_report_html.py    one self-contained html report
  screenshot.py          ui captures
  dp_sweep.py            privacy/utility curve
notebooks/
  MuleNet_Colab.ipynb    guided walkthrough, runs on free Colab CPU
api/                     FastAPI over artifacts/
dashboard/               React + Vite + Cytoscape + Recharts
```

## Using the IBM dataset instead

The simulator exists so the project runs with no downloads and so ground truth
is exact. To swap in real-shaped data, use **IBM Transactions for AML**
(`kaggle.com/datasets/ealtman2019/ibm-transactions-for-anti-money-laundering-aml`).
It models multiple banks, so `Bank ID` gives genuine federated clients rather
than an artificial random split. Map its columns to
`txn_id, ts, src_account, dst_account, amount, currency, channel` and everything
downstream of `clean.py` runs unchanged. Start with the HI-Small variant.

## Notes on evaluation

`evaluate.py` will not compute accuracy. At a 2.7% base rate a model that
predicts "everyone is clean" scores 97.3% and catches nothing. Everything
reported is either threshold-free (PR-AUC) or pinned to an operating point a
review team could actually staff (recall at 1% and 5% FPR, precision at a 5%
alert budget). ROC-AUC is included but is the least informative number in the
table — it flatters imbalanced problems.

Ring recall is reported separately because account-level recall undersells a
detector that catches two members of every ring. Operationally, whether the ring
surfaces at all is what matters.

## Limitations

- **The simulator is the ceiling on realism.** Ground truth is exact and mule
  behaviour follows five typologies. Real operators improvise. Numbers here
  should be read as relative comparisons between methods, not as absolute
  expectations.
- **The class prior is assumed.** The PU objective needs one and it cannot be
  measured without labels. It is derived from an assumed rule recall of 0.45 and
  should be sensitivity-tested before anyone believes a specific figure.
- **4 clients, IID-ish partition.** Real federation has dozens of participants
  with very different book sizes and, worse, banks that free-ride or send
  corrupted updates. None of that is modelled.
- **No device or identity graph.** Shared devices, IPs and KYC selfies are the
  strongest pre-emptive mule signal and none of it is here. That is the obvious
  next piece — see below.

## Where this goes next

- **Identity graph.** Link accounts by device fingerprint, IP and geolocation
  rather than money. Mule rings cluster there *before* any money moves, and
  given the 0.02% recovery rate, prevention is worth far more than detection.
- **Formal DP accounting.** The noise mechanism is implemented; the ε bookkeeping
  is not.
- **Streaming.** Kafka ingestion with incremental graph updates, so time-to-
  detection becomes minutes rather than a batch cycle.
- **Adversarial evaluation.** If an operator slows the chain down to defeat the
  windowed features, what does that cost them in throughput? A detector that
  makes laundering slower has value even when it does not fire.

## References

- IBM, *Realistic Synthetic Financial Transactions for Anti-Money Laundering
  Models*, arXiv:2306.16424
- Kiryo et al., *Positive-Unlabeled Learning with Non-Negative Risk Estimator*,
  NeurIPS 2017
- Hamilton et al., *Inductive Representation Learning on Large Graphs*
  (GraphSAGE), NeurIPS 2017
- McMahan et al., *Communication-Efficient Learning of Deep Networks from
  Decentralized Data* (FedAvg), AISTATS 2017
- Blondel et al., *Fast unfolding of communities in large networks* (Louvain),
  J. Stat. Mech. 2008
- RBC Borealis, *Detecting Mule Account Fraud with Federated Learning*
- RBI, Digital Payments Intelligence Platform and MuleHunter.AI
