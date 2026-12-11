"""Bank-aware fusion of heterogeneous fraud-risk evidence."""

from __future__ import annotations

import numpy as np
import pandas as pd

DEFAULT_WEIGHTS = {
    "local_xgb": 0.50,
    "graph": 0.35,
    "propagated": 0.15,
}


def _as_score_series(values, name: str) -> pd.Series | None:
    if values is None:
        return None
    series = values.copy() if isinstance(values, pd.Series) else pd.Series(values)
    if not series.index.is_unique:
        raise ValueError(f"{name} must have unique account identifiers")
    series = pd.to_numeric(series, errors="raise").astype(float)
    finite = series.dropna().to_numpy()
    if not np.isfinite(finite).all():
        raise ValueError(f"{name} must contain only finite values or missing values")
    if ((finite < 0.0) | (finite > 1.0)).any():
        raise ValueError(f"{name} values must be between 0 and 1")
    return series


def _rank_within_bank(scores: pd.Series, banks: pd.Series | None) -> pd.Series:
    ranked = pd.Series(np.nan, index=scores.index, dtype=float)
    present = scores.notna()
    if banks is None:
        ranked.loc[present] = scores.loc[present].rank(pct=True, method="average")
        return ranked

    bank_labels = banks.reindex(scores.index).fillna("__UNKNOWN_BANK__")
    for bank in pd.unique(bank_labels[present]):
        mask = present & bank_labels.eq(bank)
        ranked.loc[mask] = scores.loc[mask].rank(pct=True, method="average")
    return ranked


def combine_risk(
    local_scores: pd.Series | None = None,
    graph_scores: pd.Series | None = None,
    propagated_scores: pd.Series | None = None,
    *,
    banks: pd.Series | None = None,
    weights: dict[str, float] | None = None,
) -> pd.DataFrame:
    """Combine local XGBoost, graph, and propagated scores without calibration claims.

    Each input is percentile-ranked within its bank before weighted averaging.
    Missing sources are excluded and the remaining weights are renormalized.
    Accounts with no positively weighted evidence are explicitly marked
    ``no_evidence`` and receive a missing risk value, not a success-shaped score.
    """
    sources = {
        "local_xgb": _as_score_series(local_scores, "local_scores"),
        "graph": _as_score_series(graph_scores, "graph_scores"),
        "propagated": _as_score_series(propagated_scores, "propagated_scores"),
    }
    available_sources = [series for series in sources.values() if series is not None]
    if not available_sources:
        raise ValueError("at least one evidence source must be provided")

    index = available_sources[0].index
    for series in available_sources[1:]:
        index = index.union(series.index, sort=False)
    if banks is not None and not banks.index.is_unique:
        raise ValueError("banks must have unique account identifiers")
    bank_labels = banks.reindex(index) if banks is not None else None

    if weights is None:
        selected_weights = DEFAULT_WEIGHTS.copy()
    else:
        unknown = set(weights) - set(DEFAULT_WEIGHTS)
        if unknown:
            raise ValueError(f"unknown evidence weights: {sorted(unknown)}")
        selected_weights = {name: 0.0 for name in DEFAULT_WEIGHTS}
        selected_weights.update(weights)
    weight_values = np.asarray(list(selected_weights.values()), dtype=float)
    if not np.isfinite(weight_values).all() or (weight_values < 0).any():
        raise ValueError("evidence weights must be finite and non-negative")
    if not (weight_values > 0).any():
        raise ValueError("at least one evidence weight must be positive")

    result = pd.DataFrame(index=index)
    for name in DEFAULT_WEIGHTS:
        series = sources[name]
        result[f"{name}_rank"] = (
            _rank_within_bank(series.reindex(index), bank_labels)
            if series is not None
            else np.nan
        )

    ranks = result[[f"{name}_rank" for name in DEFAULT_WEIGHTS]]
    rank_weights = pd.Series(
        {f"{name}_rank": selected_weights[name] for name in DEFAULT_WEIGHTS}
    )
    weighted = ranks.mul(rank_weights, axis="columns")
    active_weights = ranks.notna().mul(rank_weights, axis="columns")
    denominator = active_weights.sum(axis=1)
    result["risk"] = weighted.sum(axis=1).div(denominator.where(denominator > 0))
    result["evidence_count"] = active_weights.gt(0).sum(axis=1).astype(int)
    result["evidence_sources"] = [
        tuple(
            name for name in DEFAULT_WEIGHTS
            if selected_weights[name] > 0 and pd.notna(result.loc[account, f"{name}_rank"])
        )
        for account in result.index
    ]
    result["status"] = np.where(result["evidence_count"] > 0, "scored", "no_evidence")
    return result
