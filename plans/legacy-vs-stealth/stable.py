"""Keys found in every one of some crawls of a site and in none of others.

    python stable.py --present ARM... --absent ARM... --out NAME

For a script that calls something: was it requested in the crawls that lack the call? A call missing
although its script was requested is what a regression looks like; a missing script is a different page.
"""
import argparse
import numpy as np, pandas as pd
from common import HERE, guard
from lib import *

SHOW = {"JS symbols": ["sym", "op"], "JS symbols per script": ["host", "sym", "op"], "HTTP requests": ["rtype", "host"], "HTTP responses": ["st", "rtype", "host"],
        "HTTP redirects": ["st", "host"], "cookies": ["setter", "dom"], "cookie events": ["rec", "cause", "setter"], "navigations": ["frame", "u"], "DNS responses": ["dom"]}


def run(present, absent, out=None):
    s = ok_sites(*present, *absent); rows, detail = [], []
    seen = [arm(z, "req")[["site", "u"]] for z in absent]
    asked = [set(khash(d, ["site", "u"])) for d in seen]; del seen
    for name, (t, key) in MEASURES.items():
        n, first = None, None
        for z in present:
            d = arm(z, t); d = d[d.site.isin(s)]; d = d.assign(k=khash(d, ["site", *key]))
            u = d.drop_duplicates("k")
            if n is None:
                n, first = pd.Series(1, u.k), u; every = d
            else:
                n = n[n.index.isin(u.k)]
        every = every[every.k.isin(n.index)]; total = len(n)
        for z in absent:
            d = arm(z, t); n = n[~n.index.isin(khash(d[d.site.isin(s)], ["site", *key]))]
        f = first[first.k.isin(n.index)].copy()
        if t == "js":
            e = every[every.k.isin(n.index)]
            h = khash(e.assign(u=e.script), ["site", "u"])
            e = e.assign(asked=np.mean([np.isin(h, np.fromiter(q, "uint64")) for q in asked], axis=0) == 1)
            f["script requested"] = f.k.map(e.groupby("k").asked.any())
            f["reason"] = f.exc.astype(str)
        else:
            f["script requested"], f["reason"] = "", ""
        unexplained = f[(f.reason == "") & (f["script requested"].astype(str) != "False")]
        rows.append({"measure": name, "sites": len(s), "in all present": total, "in no absent": len(f), "%": 100 * len(f) / max(1, total), "sites with one": f.site.nunique(),
                     "expected by code": int((f.reason != "").sum()), "script not requested": int(((f.reason == "") & (f["script requested"].astype(str) == "False")).sum()), "left": len(unexplained), "left, sites": unexplained.site.nunique()})
        f.insert(0, "measure", name); detail.append(f)
    r = pd.DataFrame(rows)
    if out:
        o = HERE / "out" / out; o.mkdir(parents=True, exist_ok=True)
        text = [f"# In all of {', '.join(present)}; in none of {', '.join(absent)}\n", md(r)]
        for f in detail:
            if not len(f):
                continue
            name = f.measure.iloc[0]; c = SHOW[name]
            f.drop(columns=["k", "visit_id", "id"]).to_csv(o / f"{name.replace(' ', '_')}.csv", index=False)
            g = f.assign(**{x: f[x].astype(str) for x in c}, example=f.site.astype(str)).groupby([*c, "reason", "script requested"], observed=True).agg(keys=("k", "size"), sites=("site", "nunique"), rows=("n", "sum"), example=("example", "first")).reset_index()
            g = g[g["keys"] > 0].sort_values(["sites", "keys"], ascending=False)
            text += [f"\n## {name}: {len(f)} keys in {len(g)} groups\n", md(g.head(40))]
        (o / "stable.md").write_text("\n".join(text))
    return r


if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("--present", nargs="+", required=True); ap.add_argument("--absent", nargs="+", required=True); ap.add_argument("--out")
    a = ap.parse_args()
    for n in a.present + a.absent:
        guard(n.rsplit("-", 1)[0])
    print(run(a.present, a.absent, a.out).to_string())
