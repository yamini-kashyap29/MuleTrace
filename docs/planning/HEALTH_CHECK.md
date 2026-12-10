# MuleTrace — Repository Health Check

**Inspected Date:** 2026-12-10  
**Repository:** `MuleNet` (preparing for **MuleTrace**, 3-member hackathon plan)  
**Working Directory:** `c:\Users\AUSU\Hackathon\MuleTrace`  
**Constraint Compliance:** Read-only inspection performed; no existing source code was modified, no features were implemented, no models were retrained, and no remote commits or issues were created.

---

## 1. Executive Summary

| Check | Status | Key Observation |
| :--- | :--- | :--- |
| Python Virtual Environment (`.venv`) | **PASS** | Python 3.11.9; all `requirements.txt` packages installed; `pip check` reports zero conflicts. |
| Existing Backend Tests (`pytest`) | **PASS** | `11 passed, 2 warnings in 16.48s` (`tests/test_pipeline.py`). |
| Frontend Dependencies & Prod Build | **PASS** | `node v24.22.0`, `npm 11.19.1`; `npm run build` succeeds in `5.84s` (bundle size warning `988.31 kB`). |
| FastAPI Endpoints (`api.main:app`) | **PASS** | All 11 tested GET/POST endpoints return HTTP `200` (and `404` for unknown account). |
| Generated Artifacts (`artifacts/`) | **PARTIAL / STALE** | Latest run (`2026-12-10 21:22:09`) has empty `feature_importance.csv` (20 bytes) and skipped supervised baselines; HTML report & PNG figures are from an earlier `21:09` snapshot. |
| MuleTrace Readiness Gaps | **ACTION NEEDED** | `xgboost` and `shap` are not installed; no `.gitignore` exists; `api/store.py` couples startup to `accounts.csv`; current `preprocess.split()` uses random split rather than chronological evaluation; no security/HMAC/paise layer exists yet. |

---

## 2. Exact Commands & Observed Results

### 2.1 Git Working Tree & Environment Check

**Command:**
```powershell
git status -s
Test-Path .gitignore
python --version
node --version
npm --version
```

**Observed Output:**
```text
 M artifacts/alerts.csv
 M artifacts/cases.json
 M artifacts/federated_transcript.csv
 M artifacts/meta.json
 M artifacts/mulenet_federated.pt
 M artifacts/results.csv
 M artifacts/rings.csv
 M artifacts/scores.csv
?? .venv/
?? api/__pycache__/
?? dashboard/dist/
?? dashboard/node_modules/
?? data/
?? src/mulenet/__pycache__/
?? tests/__pycache__/

False   # (.gitignore does not exist)
Python 3.11.9
v24.22.0
11.19.1
```

> **Note:** `dashboard/dist/` was produced during the production build verification in Section 2.4. The 8 modified files in `artifacts/` reflect a local pipeline run (`21:19`–`21:22`) prior to this audit.

---

### 2.2 Python Virtual Environment & Dependency Audit

**Command:**
```powershell
.\.venv\Scripts\python.exe --version
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m pip list
```

**Observed Output:**
- Python version: `Python 3.11.9`
- `pip check`: `No broken requirements found.`
- Installed core/API packages vs `requirements.txt`:

| Requirement (`requirements.txt`) | Installed in `.venv` | Status |
| :--- | :--- | :--- |
| `numpy>=1.26` | `2.4.6` | Installed |
| `pandas>=2.1` | `3.1.2` | Installed |
| `pyarrow>=14.0` | `26.0.1` | Installed |
| `scipy>=1.11` | `1.17.1` | Installed |
| `scikit-learn>=1.4` | `1.9.1` | Installed |
| `imbalanced-learn>=0.12` | `0.14.2` | Installed |
| `networkx>=3.2` | `3.6.1` | Installed |
| `PyYAML>=6.0` | `6.0.4` | Installed |
| `torch>=2.2` | `2.15.0+cpu` | Installed |
| `fastapi>=0.110` | `0.166.0` | Installed |
| `uvicorn[standard]>=0.29` | `0.56.0` | Installed |
| `matplotlib>=3.8` | `3.11.2` | Installed |
| `jupyter>=1.0` | `1.1.1` | Installed |
| `pytest` (test runner) | `9.2.0` | Installed |
| `httpx` (used by `TestClient`) | `0.29.0` | Installed |

**Dependency Policy & Missing Packages:**
- **Required additions:** `xgboost` and `shap` are **not installed** (needed for Issue 2: Intelligent Fraud Detection).
- **Explicitly excluded:** Do **not** add `flwr`, `torch_geometric`, Kafka clients, or heavy external DB drivers; retain existing PyTorch sparse GraphSAGE (`models.py`), manual FedAvg (`federated.py`), and Python stdlib `hmac`/`hashlib`/`sqlite3`.
- **Optional script gap:** `playwright` (imported only by `scripts/screenshot.py`) is not installed.

---

### 2.3 Backend Test Suite (`pytest`)

**Command:**
```powershell
.\.venv\Scripts\python.exe -m pytest tests/ -v
```

**Observed Output:**
- `11 passed, 2 warnings in 16.48s` (`tests/test_pipeline.py`).
- Warning 1: `src/mulenet/features.py:62: Pandas4Warning: Using a fill_value that cannot be held in the existing dtype is deprecated` (in `_flow_through`).
- Warning 2: `src/mulenet/graph.py:64: UserWarning: Sparse invariant checks are implicitly disabled...` (in `_norm_adj`).

---

### 2.4 Frontend Dependencies & Production Build

**Command:**
```powershell
Push-Location dashboard; npm ls --depth=0; npm run build; Pop-Location
```

**Observed Output:**
- Direct packages (`react@18.3.1`, `react-dom@18.3.1`, `cytoscape@3.34.1`, `recharts@2.15.4`, `vite@5.4.21`, `@vitejs/plugin-react@4.7.0`) installed cleanly.
- `vite build` transformed 835 modules and built `dist/` in `5.84s` (emitting a standard chunk-size warning for `988.31 kB`).

---

### 2.5 FastAPI Endpoint Verification

**Command:**
Verified all routes of `api.main:app` using FastAPI `TestClient`:
- `/health`, `/api/health`, `/overview`, `/alerts?limit=2`, `/rings`, `/rings/19`, `/docs`, `/`, `/accounts/HDFC0009362`, `/accounts/HDFC0009362/network`, `/accounts/HDFC0009362/note`, and `POST /reload` all returned HTTP `200`.
- `/accounts/NONEXISTENT` returned HTTP `404`.
- Emitted `StarletteDeprecationWarning` requesting `httpx2`.

---

### 2.6 Data, Artifacts & README Discrepancy Check

- `data/raw/` (`accounts.csv`, `transactions_raw.csv`) and `data/processed/` (`features.parquet`, `transactions_clean.parquet`) exist and correspond to `2026-12-10 21:22:09`.
- **Observed discrepancies vs `README.md`:**
  1. `README.md` reports `58` features and `MuleNet (federated)` `PR-AUC 0.832` over `20` rounds; the latest local run in `artifacts/meta.json` & `artifacts/results.csv` used `15` rounds with `--skip-baselines`, producing `50` retained features (`n_features: 50`) and `MuleNet (federated)` `PR-AUC 0.7614` vs `siloed` `0.8086` (`recall@5%fpr` tied at `0.8756`).
  2. `artifacts/feature_importance.csv` is **20 bytes** (header only) because `--skip-baselines` skipped baselines AND `baselines.importances()` (`src/mulenet/baselines.py:104-113`) fails on `HistGradientBoostingClassifier` (`hgb`).
  3. `artifacts/mulenet_report.html`, `artifacts/labels.npy`, and `artifacts/figures/*.png` carry older timestamps (`21:09`) than `meta.json` (`21:22`).

---

## 3. Identified Errors & Security/Architecture Readiness Issues

1. **Bug — `baselines.importances()` produces empty `feature_importance.csv` (`src/mulenet/baselines.py:104-113`):** Only checks `feature_importances_` and `coef_`, returning empty when `hgb` wins CV.
2. **Data Leakage Risk for Time-Series Evaluation (`src/mulenet/preprocess.py:98-105`):** `preprocess.split()` performs a random stratified split across accounts rather than a strict chronological split (`ts_train < ts_val < ts_test`).
3. **API Coupling to Ground Truth (`api/store.py:57-65`):** Loads `data/raw/accounts.csv` (`is_mule`) at import time to rebuild the graph.
4. **Float Currency Representation (`src/mulenet/simulate.py`, `clean.py`):** Uses float INR (`amount_inr`), unsuitable for exact zero-drift multi-hop financial conservation without converting to integer paise.
5. **No Cryptographic Boundary or Auth (`api/main.py`, `src/mulenet/`):** No HMAC pseudonymization, no per-bank message authentication, no replay/idempotency protection, no analyst authorization gate, and no hash-chained audit log.
6. **Incomplete Stubs (`src/mulenet/report.py`):** `polish()` raises `NotImplementedError`, and `PHRASES` references `"tight_passthrough_ratio"` instead of `"tight_passthrough_n"`.
7. **Pre-rendered Note Limit (`scripts/run_pipeline.py:59,204`):** Only 30 of 750 alerts get case notes in `cases.json`.
8. **Missing `.gitignore` and Future Warnings:** No `.gitignore`; `Pandas4Warning` (`features.py:62`) and `UserWarning` (`graph.py:64`).

---

## 4. Recommended Non-Destructive Fixes (Scoped Into the 3 Umbrella Issues)

- **Under Issue 1 (Secure Banking Infrastructure):** Add `.gitignore`, decouple `api/store.py` from `is_mule`, convert currency fields to integer paise (`amount_paise`), and introduce versioned HMAC pseudonymization, per-bank HMAC authentication, replay/idempotency tables, and hash-chained audit logs.
- **Under Issue 2 (Intelligent Fraud Detection):** Pin `xgboost` & `shap` in `requirements.txt`, fix `baselines.importances()` (`permutation_importance` fallback), fix `features.py:62` `Pandas4Warning` and `report.py` phrase key, enforce chronological evaluation splits, and fix federated epoch parity.
- **Under Issue 3 (Fund Tracing and Customer Protection):** Implement integer-paise time-ordered fund tracing, analyst authorization gates before debit restrictions, PII-free appeal metadata sync, and dashboard extensions without altering the existing UI design.
