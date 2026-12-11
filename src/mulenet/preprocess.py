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
