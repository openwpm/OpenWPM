"""Pages overwriting instrumented properties:  python overwritten.py OLD NEW [CONTROL...] --out NAME

1. Records about the overwriting itself (exceptions.ACCEPTED). OpenWPM no longer makes them on purpose.
2. What it does to later calls, which is a loss: v0.39.0 also wrapped the page's replacement and recorded calls to it;
   now a call is recorded only if the replacement calls the original. Compared per site and method that OLD saw replaced.
   CONTROL: crawls with the old behaviour (L), for the change that time alone makes.
"""
import argparse
import pandas as pd
from common import HERE, guard
from lib import *

ap = argparse.ArgumentParser(); ap.add_argument("arms", nargs="+"); ap.add_argument("--out", required=True); a = ap.parse_args()
for z in a.arms:
    guard(z.rsplit("-", 1)[0])
s = ok_sites(*a.arms); D, rows = {}, []
for z in a.arms:
    d = arm(z, "js"); d = d[d.site.isin(s)]
    D[z] = pd.DataFrame({"site": d.site.to_numpy(), "sym": d.sym.astype(str).to_numpy(), "op": d.op.astype(str).to_numpy(), "n": d.n.to_numpy()}).groupby(["site", "sym", "op"]).n.sum().reset_index()
    reason = [exception(x, y) or "" for x, y in zip(D[z].sym, D[z].op)]
    D[z]["accepted"] = [r if r.startswith(ACCEPTED) else "" for r in reason]
    rows += [{"arm": z, "records about overwriting": k, "rows": int(g.n.sum()), "sites": g.site.nunique()} for k, g in D[z][D[z].accepted != ""].groupby("accepted")]
old = D[a.arms[0]]; hit = old[old.accepted.str.contains("E7")][["site", "sym"]].drop_duplicates()
calls = hit.copy()
for z in a.arms:
    c = D[z][D[z].op == "call"].set_index(["site", "sym"]).n
    calls[z] = c.reindex(pd.MultiIndex.from_frame(hit)).fillna(0).astype(int).to_numpy()
called = calls[calls[a.arms[0]] > 0]; out = []
for m, g in [("all", called), *called.groupby("sym")]:
    r = {"method": m, "site and method": len(g), "calls " + a.arms[0]: int(g[a.arms[0]].sum())}
    for z in a.arms[1:]:
        r |= {"calls " + z: int(g[z].sum()), "none in " + z: int((g[z] == 0).sum()), "their calls in OLD, " + z: int(g[a.arms[0]][g[z] == 0].sum())}
    out.append(r)
out = pd.DataFrame(out).sort_values("calls " + a.arms[0], ascending=False)
o = HERE / "out" / a.out; o.mkdir(parents=True, exist_ok=True); calls.to_csv(o / "replaced.csv", index=False)
text = (f"# Pages overwriting properties, {len(s)} sites\n\nAccepted, not counted in any verdict:\n\n" + md(pd.DataFrame(rows))
        + f"\nCalls of methods that {a.arms[0]} saw replaced: {len(hit)} pairs of site and method on {hit.site.nunique()} sites, {len(called)} of them called there\n\n" + md(out))
(o / "overwritten.md").write_text(text); print(text)
