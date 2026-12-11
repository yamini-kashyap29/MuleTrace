"""
Turns the raw feature table into a model-ready matrix.

Order matters here. Skew correction goes before scaling, selection goes before
resampling, and resampling only ever touches the training split -- oversampling
before the split is the classic leak that makes a fraud model look brilliant in
the notebook and useless in production.
"""

import numpy as np
import pandas as pd
from sklearn.model_selection import train_test_split

SKEWED_PREFIXES = ("amt_", "n_", "hold_", "net_flow", "dormancy", "tight_passthrough_n")


class FeatureSpace:
    """fit on train, apply everywhere. keeps column order stable across banks."""

    def __init__(self, cfg):
        self.cfg = cfg.preprocess
        self.columns = None
        self.center = None
        self.scale = None
        self.log_cols = None
        self.dropped = {"low_variance": [], "correlated": []}

    # ---- fit -------------------------------------------------------------
    def fit(self, df):
        X = self._encode(df)
        self.log_cols = [c for c in X.columns if c.startswith(SKEWED_PREFIXES)]
        X = self._delog(X)

        keep = self._drop_low_variance(X)
        X = X[keep]
        keep = self._drop_correlated(X)
        X = X[keep]

        self.columns = list(X.columns)
        if self.cfg.scaler == "standard":
            self.center = X.mean().values
            self.scale = X.std().replace(0, 1).values
        else:
            q1, q3 = X.quantile(0.25), X.quantile(0.75)
            iqr = (q3 - q1).replace(0, 1)
            self.center = X.median().values
            self.scale = iqr.values
        return self

    def transform(self, df):
        X = self._encode(df)
        X = self._delog(X)
        X = X.reindex(columns=self.columns, fill_value=0.0)
        out = (X.values - self.center) / self.scale
        return np.clip(out, -8, 8).astype(np.float32)

    def fit_transform(self, df):
        return self.fit(df).transform(df)

    # ---- internals -------------------------------------------------------
    def _encode(self, df):
        X = df.copy()
        if "bank" in X.columns:
            X = pd.get_dummies(X, columns=["bank"], prefix="bank", dtype=float)
        X = X.select_dtypes(include=[np.number])
        return X.replace([np.inf, -np.inf], np.nan).fillna(0.0)

    def _delog(self, X):
        X = X.copy()
        cols = [c for c in self.log_cols if c in X.columns]
        X[cols] = np.log1p(X[cols].clip(lower=0))
        return X

    def _drop_low_variance(self, X):
        v = X.var()
        drop = v[v <= self.cfg.variance_threshold].index.tolist()
        self.dropped["low_variance"] = drop
        return [c for c in X.columns if c not in drop]

    def _drop_correlated(self, X):
        if X.shape[1] < 2:
            return list(X.columns)
        corr = np.corrcoef(X.values, rowvar=False)
        corr = np.nan_to_num(corr)
        upper = np.triu(np.abs(corr), k=1)
        drop = set()
        cols = list(X.columns)
        for i, j in zip(*np.where(upper > self.cfg.corr_threshold)):
            # keep whichever of the pair has more spread, drop the other
            a, b = cols[i], cols[j]
            if a in drop or b in drop:
                continue
            drop.add(b if X[b].std() <= X[a].std() else a)
        self.dropped["correlated"] = sorted(drop)
        return [c for c in cols if c not in drop]


def split(index, y, cfg):
    """stratified three-way split, returns positional index arrays"""
    p = cfg.preprocess
    pos = np.arange(len(index))
    tr, te = train_test_split(pos, test_size=p.test_size, stratify=y, random_state=p.seed)
    rel = p.val_size / (1 - p.test_size)
    tr, va = train_test_split(tr, test_size=rel, stratify=y[tr], random_state=p.seed)
    return tr, va, te


def chronological_split(index, timestamps, y, cfg, ring_ids=None):
    """Chronological train/validation/test positional split.

    When ring ids are supplied, every member of a ring is kept in the same split.
    Unlabelled accounts are ignored only when assigning ring groups; y is retained
    solely for offline training/evaluation and is never used during prediction.
    """
    index = pd.Index(index)
    timestamps = np.asarray(timestamps, dtype=np.int64)
    y = np.asarray(y, dtype=int)
    if len(index) != len(timestamps) or len(index) != len(y):
        raise ValueError("index, timestamps, and y must have the same length")

    p = cfg.preprocess
    train_end = 1.0 - float(p.test_size) - float(p.val_size)
    train_end = float(np.clip(train_end, 0.1, 0.8))
    val_end = 1.0 - float(p.test_size)

    ordered = np.argsort(timestamps, kind="stable")
    rings = np.asarray(ring_ids) if ring_ids is not None else np.full(len(index), -1)
    if len(rings) != len(index):
        raise ValueError("ring_ids must have the same length as index")

    blocks = []
    assigned = set()
    for rid in pd.unique(rings[rings >= 0]):
        group = np.flatnonzero(rings == rid)
        blocks.append((float(np.median(timestamps[group])), set(group.tolist())))
        assigned.update(group.tolist())
    for position in ordered:
        position = int(position)
        if position not in assigned:
            blocks.append((float(timestamps[position]), {position}))

    blocks.sort(key=lambda item: (item[0], min(item[1])))
    train_target = int(len(index) * train_end)
    val_target = int(len(index) * val_end)
    tr_ids, va_ids, te_ids = set(), set(), set()
    account_count = 0
    for _, group in blocks:
        if account_count < train_target:
            destination = tr_ids
        elif account_count < val_target:
            destination = va_ids
        else:
            destination = te_ids
        destination.update(group)
        account_count += len(group)

    tr = np.array(sorted(tr_ids), dtype=np.int64)
    va = np.array(sorted(va_ids), dtype=np.int64)
    te = np.array(sorted(te_ids), dtype=np.int64)
    if tr.size == 0 or va.size == 0 or te.size == 0:
        raise ValueError("chronological split produced an empty partition")
    if np.intersect1d(tr, va).size or np.intersect1d(tr, te).size or np.intersect1d(va, te).size:
        raise RuntimeError("chronological split partitions overlap")
    return tr, va, te


def resample(X, y, cfg):
    """
    Standalone resampler, kept for notebook use.

    baselines.py does NOT call this -- it puts the sampler inside an imblearn
    Pipeline so it runs per CV fold. Calling this on a training set and then
    cross-validating over the result leaks synthetic positives across folds.
    """
    mode = cfg.preprocess.resample
    if mode == "none" or y.sum() == 0:
        return X, y
    if mode == "smote":
        from imblearn.over_sampling import SMOTE

        k = int(min(5, max(1, y.sum() - 1)))
        return SMOTE(random_state=cfg.preprocess.seed, k_neighbors=k).fit_resample(X, y)
    if mode == "undersample":
        from imblearn.under_sampling import RandomUnderSampler

        return RandomUnderSampler(random_state=cfg.preprocess.seed).fit_resample(X, y)
    raise ValueError(f"unknown resample mode {mode}")
