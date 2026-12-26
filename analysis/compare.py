"""Compare two crawls of the same sites, paired by site_url.

    python -m analysis.compare datadir/a.sqlite datadir/b.sqlite

Prints which sites changed their outcome, then the differences in what was recorded,
in two views:
  ok in both   the sites that worked in A and in B
  all sites    every site visited in both; a site that failed counts as 0
The first view compares pages, but leaves out what a configuration loses by failing
more often. Only the second shows that.

"B/A" compares the totals, which a few heavy sites can dominate. "log2 B/A" is the
mean over sites of log2((B + 1) / (A + 1)), 1 being twice as much, with a 95 %
interval from a bootstrap over sites; nan below 20 sites, too few for an interval.

No two visits of a page are alike, so two crawls always differ. Whether a difference
means anything is for analysis.noise_floor to say.
"""

import pandas as pd
from openwpm_utils import Comparison, Crawl, load, site_mean

from analysis.common import comparing_parser, interval, markdown


def print_symbols(comparison: Comparison, top: int) -> None:
    table = comparison.symbols()
    in_a = table["both"] + table["A only"] > 0
    in_b = table["both"] + table["B only"] > 0
    print(
        f"(symbol, operation) pairs: {(in_a & in_b).sum():,} recorded in both crawls, "
        f"{(~in_b).sum():,} only in A, {(~in_a).sum():,} only in B\n"
    )
    print(
        "(site, symbol, operation) triples; the intervals of the shares resample sites:\n"
    )
    triples = comparison.triples
    shared = triples.merge(table.index[in_a & in_b].to_frame(index=False))
    rows = {}
    for name, part in {"all": triples, "pairs both crawls recorded": shared}.items():
        sites = part.groupby("site_url")[["both", "A only", "B only"]].sum()
        rows[name] = {
            column: f"{sites[column].sum():,} = "
            + interval(site_mean(sites[column], sites.sum(axis=1)), ".1%")
            for column in sites
        }
    print(markdown(pd.DataFrame(rows).T))
    print(f"Pairs with the largest net difference in sites, at most {top}:\n")
    print(markdown(table.head(top).reset_index(), index=False))


def report(a: Crawl, b: Crawl, top: int) -> None:
    everywhere = Comparison(a, b)
    sites, changes = everywhere.sites, everywhere.outcome_changes()
    only_a, only_b = (c.visits.site_url.nunique() - len(sites) for c in (a, b))
    ok = len(everywhere.ok)
    print(
        f"Sites visited in both: {len(sites):,}, only in A: {only_a:,}, "
        f"only in B: {only_b:,}\n\n"
        f"ok in both: {ok:,}, only in A: {changes.loc['ok'].sum() - ok:,}, "
        f"only in B: {changes['ok'].sum() - ok:,}\n\n## Outcomes\n"
    )
    print(markdown(changes))
    views = {
        "Sites ok in both": everywhere.ok,
        "All sites, failures counted as 0": sites,
    }
    for title, view in views.items():
        print(f"## {title}: {len(view):,}\n")
        if view.empty:
            continue
        comparison = Comparison(a, b, sites=view)
        print(markdown(comparison.measures()))
        print_symbols(comparison, top)


def main() -> None:
    p = comparing_parser(__doc__)
    p.add_argument("--top", type=int, default=20, help="symbols to list (default: 20)")
    args = p.parse_args()
    a, b = (load(path, args.rename, args.jobs) for path in (args.a, args.b))
    print(f"# A = {args.a}, B = {args.b}\n")
    report(a, b, args.top)


if __name__ == "__main__":
    main()
