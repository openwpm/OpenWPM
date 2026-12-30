"""Symbols, resource types and other categories the release records on some site and no crawl of NEW ever does.

    python coverage.py --old ARM... --new ARM... --out NAME      only sites ok in all of them count
"""
import argparse
import pandas as pd
from common import HERE, guard
from compare import STRATA
from lib import *

ap = argparse.ArgumentParser(); ap.add_argument("--old", nargs="+", required=True); ap.add_argument("--new", nargs="+", required=True); ap.add_argument("--out", required=True); a = ap.parse_args()
for n in a.old + a.new:
    guard(n.rsplit("-", 1)[0])
s = ok_sites(*a.old, *a.new); rows = []
for t, attrs in STRATA.items():
    for by in attrs:
        if by in ("csp", "host", "dom"):
            continue
        def count(z):
            d = arm(z, t); d = d[d.site.isin(s)]; p = by.split("+")
            if t == "js" and by != "sym+op":
                d = d[~overwriting(d)]
            v = d[p[0]].astype(str) if len(p) == 1 else d[p[0]].astype(str) + " " + d[p[1]].astype(str)
            return pd.DataFrame({"v": v.to_numpy(), "site": d.site.to_numpy(), "n": d.n.to_numpy()}).groupby("v").agg(sites=("site", "nunique"), rows=("n", "sum"))
        o, n = [count(z) for z in a.old], [count(z) for z in a.new]
        seen = set().union(*(set(x.index) for x in n))
        for v in sorted(set().union(*(set(x.index) for x in o)) - seen):
            k = [int(x.sites.get(v, 0)) for x in o]
            rows.append({"table": t, "by": by, "v": v, "sites per old crawl": " ".join(map(str, k)), "min": min(k), "rows": sum(int(x.rows.get(v, 0)) for x in o),
                         "expected": (exception(*v.rsplit(" ", 1)) or "") if by == "sym+op" else ""})
r = pd.DataFrame(rows, columns=["table", "by", "v", "sites per old crawl", "min", "rows", "expected"]).sort_values(["min", "rows"], ascending=False)
o = HERE / "out" / a.out; o.mkdir(parents=True, exist_ok=True)
(o / "coverage.md").write_text(f"# In {' '.join(a.old)}, never in {' '.join(a.new)}; {len(s)} sites\n\n" + md(r))
print(len(s), "sites;", r.groupby("expected").size().to_dict()); print(md(r[r.expected == ""].head(60)))
