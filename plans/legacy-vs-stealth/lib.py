import numpy as np, pandas as pd
from functools import lru_cache
from math import comb, exp, lgamma, log, log1p
from statistics import NormalDist
from exceptions import ACCEPTED, exception
from load import final, table

MEASURES = {  # name: table, key next to the site
    "JS symbols": ("js", ["sym", "op"]),
    "JS symbols per script": ("js", ["sym", "op", "script"]),
    "HTTP requests": ("req", ["u", "rtype"]),
    "HTTP responses": ("resp", ["u", "st"]),
    "HTTP redirects": ("redir", ["u", "st"]),
    "cookies": ("cookie", ["h", "name_n"]),
    "cookie events": ("cookie", ["h", "name_n", "rec", "cause"]),
    "navigations": ("nav", ["u", "frame"]),
    "DNS responses": ("dns", ["h"]),
}
B = 2000
FEW = 20
ANSWERED = False  # compare.py --answered
MIX = np.uint64(0x9E3779B97F4A7C15)


def _codes(s):
    if isinstance(s.dtype, pd.CategoricalDtype):
        h = pd.util.hash_array(np.asarray(s.cat.categories.astype(str), dtype=object)); h = np.append(h, np.uint64(7))
        return h[s.cat.codes.to_numpy()]
    return pd.util.hash_array(s.astype(str).to_numpy(dtype=object)) if s.dtype.kind not in "iu" else pd.util.hash_array(s.to_numpy("int64"))


def khash(df, cols):
    h = np.zeros(len(df), "uint64")
    with np.errstate(over="ignore"):
        for c in cols:
            h = (h ^ _codes(df[c])) * MIX
            h ^= h >> np.uint64(29)
    return h


@lru_cache(4)
def arm(name, t, states=False):
    """One table of an arm: only the visit used per site, with the name of the expected loss."""
    import pyarrow.parquet as pq
    from load import EXT
    cols = [c for c in pq.read_schema(next((EXT / name / t).glob("*.parquet"))).names if states or not c.startswith("c:")]
    d = table(name, t, cols)
    f = final(name)
    d = d[d.visit_id.isin(f.visit_id)].reset_index(drop=True)
    if t == "js":
        u = d[["sym", "op"]].drop_duplicates()
        m = {(a, b): exception(a, b) or "" for a, b in zip(u.sym, u.op)}
        d["exc"] = pd.Categorical([m[k] for k in zip(d.sym, d.op)])
    return d


def ok_sites(*names):
    use = lambda f: set(f.index[f.main_status < 400] if ANSWERED else f.index)  # noqa: E731
    s = use(final(names[0]))
    for n in names[1:]:
        s &= use(final(n))
    return np.array(sorted(s))


class Boot:
    """Resamples sites; every statistic is a function of sums over sites."""
    def __init__(self, sites, seed=1, blocks=None):
        self.sites, self.n = np.asarray(sites), len(sites)
        self.blocks = None if blocks is None or len(set(blocks)) < 10 else pd.factorize(np.asarray(blocks))[0]
        rng = np.random.default_rng(seed)
        self.w = rng.multinomial(self.n, np.full(self.n, 1 / self.n), B).astype("float32") if self.n else np.zeros((B, 0), "float32")

    def mean(self, x, least=None):
        """Mean over sites; after the intervals, the factor they were widened by and the factor by which blocks
        of time (if given) vary more than independent sites would. Widened only with `least`, by the larger one.
        A mean over sites: A site counts as one, however many keys it has: one page that loads or does
        not load its 200 advertising redirects would otherwise decide the result (seen in RR-1k)."""
        m, *q = self.ratio(x, np.ones(self.n))
        c = np.asarray(x, "float64") - m
        drift = np.sqrt((np.bincount(self.blocks, c) ** 2).sum() / (c ** 2).sum()) if self.blocks is not None and c.any() else np.nan
        wide = 1.0 if least is None else np.nanmax([least, drift])
        return (m, *(m + wide * (v - m) for v in q), wide, drift)

    def ratio(self, num, den):
        """sum(num)/sum(den): value, 95 % interval, 99.5 % interval."""
        num, den = np.asarray(num, "float64"), np.asarray(den, "float64")
        if not den.sum():
            return (np.nan,) * 5
        if np.count_nonzero(num) < FEW:  # too few differing sites for a bootstrap interval: use pvalue()
            return (num.sum() / den.sum(), *[np.nan] * 4)
        with np.errstate(invalid="ignore", divide="ignore"):
            b = (self.w @ num) / (self.w @ den)
        return (num.sum() / den.sum(), *np.nanquantile(b, [.025, .975, .0025, .9975]))


def overwriting(d):
    """Records about a page overwriting a property: no longer made, on purpose."""
    return d.exc.astype(str).str.startswith(ACCEPTED).to_numpy()


def per_site(sites, s, weight=None):
    """Counts (or sums) per site, aligned to sites."""
    i = np.searchsorted(sites, s)
    return np.bincount(i, weight, len(sites)).astype("float64")


def keys(d, key, sites, surface=None):
    """Distinct keys on these sites: site, hash."""
    d = d[d.site.isin(sites)]
    if surface is not None:
        d = d[np.isin(khash(d, ["sym", "op"]), surface)]
    x = pd.DataFrame({"site": d.site.to_numpy(), "k": khash(d, ["site", *key])})
    return x.drop_duplicates("k")


def pvalue(d):
    """Two-sided, by site: clustered z, and below 30 differing sites the exact sign test if that is larger.
    One heavy site cannot make z large (alone it gives 1). The sign test never decides where there are many
    sites: it asks for the direction on most sites and would hide a loss confined to a few percent of them."""
    d = d[d != 0]
    if not len(d):
        return 1.0
    p = 2 * NormalDist().cdf(-abs(d.sum()) / np.sqrt((d ** 2).sum()))
    n, k = len(d), max((d > 0).sum(), (d < 0).sum())
    if n >= 30:
        return min(1.0, p)
    return min(1.0, max(p, 2 * sum(comb(n, i) for i in range(k, n + 1)) / 2 ** n))


def upper(k, n):
    """Exact 97.5 % upper bound of a share: k of n sites."""
    lo, hi = k / n, 1.0
    for _ in range(50):
        m = (lo + hi) / 2; p = sum(exp(lgamma(n + 1) - lgamma(i + 1) - lgamma(n - i + 1) + i * log(m) + (n - i) * log1p(-m)) for i in range(k + 1)) if m < 1 else 0
        lo, hi = (m, hi) if p > .025 else (lo, m)
    return hi


def holm(p):
    p = np.asarray(p, float); o = np.argsort(p); m = len(p)
    adj = np.empty(m); adj[o] = np.minimum(1, np.maximum.accumulate(p[o] * (m - np.arange(m))))
    return adj


def md(df, digits=2):
    return df.to_markdown(index=False, floatfmt=f".{digits}f") + "\n"
