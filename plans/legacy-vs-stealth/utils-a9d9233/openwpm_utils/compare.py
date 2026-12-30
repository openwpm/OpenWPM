"""Compare two crawls site by site, and tell a difference from chance.

A crawl is reduced to one visit per site by final_visits(); ``a`` and ``b`` are
paired by site_url.
"""

import pandas as pd

from openwpm_utils.crawl import OUTCOMES, RECORDED, Crawl, final_visits
from openwpm_utils.records import SYMBOL
from openwpm_utils.stats import column_means, log2_ratio


def measures(final: pd.DataFrame, sites: pd.Index) -> pd.DataFrame:
    """What was recorded on each site; a visit that is not ok counts as 0."""
    recorded = final[[name for name in RECORDED if name in final]]
    return recorded.mul(final.outcome == "ok", axis=0).reindex(sites)


def site_symbols(crawl: Crawl, final: pd.DataFrame, sites: pd.Index) -> pd.DataFrame:
    """Calls per (site_url, symbol, operation) in the ok visits of these sites."""
    ok = final[(final.outcome == "ok") & final.index.isin(sites)]
    return crawl.symbols.merge(ok.reset_index()[["visit_id", "site_url"]])


def match_symbols(a: pd.DataFrame, b: pd.DataFrame) -> pd.DataFrame:
    """Join two site_symbols(); found_in is "both", "A only" or "B only"."""
    joined = a.drop(columns="visit_id").merge(
        b.drop(columns="visit_id"),
        on=["site_url", *SYMBOL],
        how="outer",
        suffixes=("_a", "_b"),
        indicator="found_in",
    )
    joined["found_in"] = joined.found_in.cat.rename_categories(
        {"left_only": "A only", "right_only": "B only"}
    )
    return joined.fillna({"calls_a": 0, "calls_b": 0})


def count_found_in(matched: pd.DataFrame, by: list[str]) -> pd.DataFrame:
    """Rows of match_symbols() per ``by`` and found_in."""
    rows = matched.astype({"found_in": "str"})
    counts = rows.groupby([*by, "found_in"], dropna=False).size()
    return counts.unstack("found_in", fill_value=0).reindex(
        columns=["both", "A only", "B only"], fill_value=0
    )


def outcome_changes(a: pd.DataFrame, b: pd.DataFrame) -> pd.DataFrame:
    """Sites per outcome in A (rows) and in B (columns)."""
    both = pd.DataFrame({"a": a.outcome, "b": b.outcome}).dropna()
    table = pd.crosstab(both.a, both.b)
    table = table.reindex(index=OUTCOMES, columns=OUTCOMES, fill_value=0)
    return table.rename_axis(index="A \\ B", columns=None)


def compare_measures(a: pd.DataFrame, b: pd.DataFrame) -> pd.DataFrame:
    """Totals and paired differences of two measures() over the same sites."""
    a, b = a.align(b, join="inner", axis=1)
    return pd.DataFrame(
        {
            "A": a.sum(),
            "B": b.sum(),
            "B/A": b.sum() / a.sum(),
            **column_means(log2_ratio(a, b), "log2 B/A"),
            "sites A more": (a > b).sum(),
            "equal": (a == b).sum(),
            "sites B more": (a < b).sum(),
        }
    ).loc[a.columns]


def symbol_table(matched: pd.DataFrame) -> pd.DataFrame:
    """Sites per (symbol, operation) that recorded it in both, only in A, only in B."""
    table = count_found_in(matched, SYMBOL)
    return table.assign(net=table["B only"] - table["A only"]).sort_values(
        "net", key=abs, ascending=False
    )


def outcome_differences(a: Crawl, b: Crawl, sites: pd.Index) -> pd.DataFrame:
    """Per site and outcome 1 if only B had it, -1 if only A had it, else 0."""
    a_flags, b_flags = (
        pd.DataFrame({o: final.outcome.reindex(sites) == o for o in OUTCOMES})
        for final in (final_visits(a), final_visits(b))
    )
    return b_flags.astype(int) - a_flags.astype(int)


def _symbol_differences(
    a: pd.DataFrame, b: pd.DataFrame, sites: pd.Index
) -> pd.DataFrame:
    """Per site, the distance of the symbol sets and the change in symbols and calls."""
    matched = match_symbols(a, b)
    counts = count_found_in(matched, ["site_url"])
    calls = matched.groupby("site_url")[["calls_a", "calls_b"]].sum()
    return pd.DataFrame(
        {
            # Two empty sets are equal, so sites without any symbol get a 0.
            "JS symbol set": 1 - counts["both"] / counts.sum(axis=1),
            "shared JS symbols": log2_ratio(
                counts["both"] + counts["A only"], counts["both"] + counts["B only"]
            ),
            "JS calls": log2_ratio(calls.calls_a, calls.calls_b),
        }
    ).reindex(sites, fill_value=0)


def differences(
    a: Crawl, b: Crawl, sites: pd.Index, pairs: pd.DataFrame
) -> pd.DataFrame:
    """Signed differences per site (rows) and measure (columns).

    log2_ratio() for counts, 1 - Jaccard index for the symbol sets. Symbols are
    limited to the given (symbol, operation) pairs, those that all crawls recorded.
    """
    final_a, final_b = final_visits(a), final_visits(b)
    counts_a, counts_b = measures(final_a, sites), measures(final_b, sites)
    counts = log2_ratio(*counts_a.align(counts_b, join="inner", axis=1))
    symbols_a = site_symbols(a, final_a, sites).merge(pairs, on=SYMBOL)
    symbols_b = site_symbols(b, final_b, sites).merge(pairs, on=SYMBOL)
    return counts.drop(columns=["javascript", "JS symbols"]).join(
        _symbol_differences(symbols_a, symbols_b, sites)
    )


def distance_table(ab: pd.DataFrame, floors: list[pd.DataFrame]) -> pd.DataFrame:
    """Mean distance per measure, and how far A-B exceeds the mean of the floors.

    ``ab`` and ``floors`` are what differences() or outcome_differences() returned,
    each floor for two crawls of the same configuration.
    """
    for i, floor in enumerate(floors, 1):
        if missing := [name for name in ab if name not in floor]:
            raise ValueError(f"floor {i} lacks {missing}, which A and B both have")
    distances = {f"floor {i}": floor.abs() for i, floor in enumerate(floors, 1)}
    excess = (ab.abs() - sum(distances.values()) / len(floors))[ab.columns]
    return pd.DataFrame(
        {
            "A-B": ab.abs().mean(),
            **{name: distance.mean() for name, distance in distances.items()},
            **column_means(excess, "excess"),
        }
    ).loc[ab.columns]


def shift_table(ab: pd.DataFrame, floors: list[pd.DataFrame]) -> pd.DataFrame:
    """Mean signed difference per measure, of A-B and of each floor."""
    pairs = {"A-B": ab, **{f"floor {i}": f for i, f in enumerate(floors, 1)}}
    shifts = [column_means(signed, name) for name, signed in pairs.items()]
    table = pd.concat(shifts, axis=1).loc[ab.columns]
    return table.drop(index="JS symbol set", errors="ignore")
