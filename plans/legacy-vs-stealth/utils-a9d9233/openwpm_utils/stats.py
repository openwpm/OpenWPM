"""Statistics over sites."""

from typing import NamedTuple, TypeVar

import numpy as np
import pandas as pd

SeriesOrFrame = TypeVar("SeriesOrFrame", pd.Series, pd.DataFrame)
MIN_SITES = 20


class Estimate(NamedTuple):
    mean: float
    low: float
    high: float


def log2_ratio(a: SeriesOrFrame, b: SeriesOrFrame) -> SeriesOrFrame:
    """log2((b + 1) / (a + 1)): 1 means doubled, -1 halved. The 1 admits zeros."""
    return (b + 1).apply(np.log2) - (a + 1).apply(np.log2)


def site_mean(values: pd.Series, weights: pd.Series | None = None) -> Estimate:
    """Mean over sites, or sum(values) / sum(weights), with its 95 % interval.

    ``values`` has one entry per site. The bootstrap draws whole sites: the rows of
    one page depend on each other, so resampling rows would treat a page with 10,000
    calls as 10,000 observations and give an interval that is far too narrow.

    The interval is too narrow with few sites, or if a few sites hold most of the total,
    even with hundreds of sites. Below MIN_SITES it is NaN.
    """
    if values.isna().any():
        raise ValueError(f"{values.isna().sum()} of {len(values)} sites have no value")
    x = values.to_numpy(float)
    w = np.ones_like(x) if weights is None else weights.to_numpy(float)
    mean = float(x.sum() / w.sum()) if w.any() else np.nan
    if np.count_nonzero(w) < MIN_SITES:
        return Estimate(mean, np.nan, np.nan)
    rng = np.random.default_rng(0)
    draws = (rng.integers(0, len(x), len(x)) for _ in range(2000))
    low, high = np.quantile([x[i].sum() / w[i].sum() for i in draws], [0.025, 0.975])
    return Estimate(mean, float(low), float(high))


def column_means(sites: pd.DataFrame, name: str) -> pd.DataFrame:
    """site_mean() of each column, as columns ``name``, ``name low``, ``name high``."""
    means = {column: site_mean(sites[column]) for column in sites}
    return pd.DataFrame.from_dict(
        means, orient="index", columns=[name, f"{name} low", f"{name} high"]
    )
