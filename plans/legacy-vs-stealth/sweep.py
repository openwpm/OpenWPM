"""At what size does compare.py stop noticing a planted loss?

    python sweep.py OLD NEW [--ref ARM...]      losses are planted in the extracted NEW
"""
import argparse, json
import numpy as np, pandas as pd
import compare, lib
from common import HERE
from lib import *

ap = argparse.ArgumentParser(); ap.add_argument("old"); ap.add_argument("new"); ap.add_argument("--ref", nargs="*", default=[]); ap.add_argument("--out", required=True); ap.add_argument("--small", action="store_true", help="the smaller sizes, for 10,000 sites"); a = ap.parse_args()
real = lib.arm
SITES = ok_sites(a.old, a.new)
STATE = {"plant": None}


def thin(d, share, mask, rng):
    """Lose every row independently with this probability."""
    left = np.where(mask, rng.binomial(d.n.to_numpy(), 1 - share), d.n.to_numpy())
    return d.assign(n=left)[left > 0].reset_index(drop=True)


def planted(name, t, states=False):
    d = real(name, t, states)
    if name != a.new or STATE["plant"] is None or STATE["plant"][0] != t:
        return d
    _, share, f = STATE["plant"]; rng = np.random.default_rng(5)
    return f(d, share, rng)


for m in (compare, lib):
    m.arm = planted

none = np.zeros
rows = lambda cond: lambda d, share, rng: thin(d, share, cond(d), rng)  # noqa: E731


def sites_lose(cond):
    """The whole group is gone on a share of the sites."""
    def f(d, share, rng):
        s = d.site.unique(); gone = s[rng.random(len(s)) < share]
        return d[~(cond(d) & d.site.isin(gone))].reset_index(drop=True)
    return f


def base():
    return compare.strata(a.old, a.new, SITES, a.ref), {r["measure"]: r for r in compare.loss(None, a.old, a.new, a.ref, None, {})}


b_strata, b_loss = base(); out = []
print("no plant:", {k: v["verdict"] for k, v in b_loss.items()}, "groups lost:", int((b_strata.lost & (b_strata.expected == "")).sum()), flush=True)
sym = lambda s, o: lambda d: ((d.sym == s) & (d.op == o)).to_numpy()  # noqa: E731
CASES = [
    ("every request, at random", "HTTP requests", "req", rows(lambda d: np.ones(len(d), bool)), [.05, .02, .01, .005], None),
    ("whole symbol toDataURL, on a share of sites", "JS symbols", "js", sites_lose(sym("HTMLCanvasElement.toDataURL", "call")), [1, .5, .25, .1, .05], ("js", "sym+op", "HTMLCanvasElement.toDataURL call")),
    ("whole symbol createDataChannel, on a share of sites", "JS symbols", "js", sites_lose(sym("RTCPeerConnection.createDataChannel", "call")), [1, .5, .25, .1], ("js", "sym+op", "RTCPeerConnection.createDataChannel call")),
    ("whole resource type font, on a share of sites", "HTTP requests", "req", sites_lose(lambda d: (d.rtype == "font").to_numpy()), [1, .5, .1, .05, .02], ("req", "rtype", "font")),
    ("whole resource type websocket, on a share of sites", "HTTP requests", "req", sites_lose(lambda d: (d.rtype == "websocket").to_numpy()), [1, .5, .25, .1], ("req", "rtype", "websocket")),
    ("JS rows of cross-site frames, on a share of sites", "JS symbols per script", "js", sites_lose(lambda d: (d.frame == "cross-site").to_numpy()), [1, .5, .25, .1, .05], ("js", "frame", "cross-site")),
    ("cookies set by HTTP, on a share of sites", "cookies", "cookie", sites_lose(lambda d: (d.setter == "HTTP").to_numpy()), [.2, .1, .05, .02, .01], None),
    ("every JS row, at random", "JS symbols", "js", rows(lambda d: np.ones(len(d), bool)), [.1, .05, .02, .01], None),
]
SMALL = {0: [.01, .005, .002], 1: [.25, .1, .05, .02], 2: [1, .5, .25, .1], 4: [.1, .05], 5: [.05, .02], 6: [.01, .005], 7: [.05, .02, .01]}
if a.small:
    CASES = [(*CASES[i][:4], z, CASES[i][5]) for i, z in SMALL.items()]
for label, measure, t, f, sizes, group in CASES:
    for share in sizes:
        STATE["plant"] = (t, share, f)
        s = compare.strata(a.old, a.new, SITES, a.ref)
        r = {x["measure"]: x for x in compare.loss(None, a.old, a.new, a.ref, None, {})}[measure]
        hit = s[s.lost]
        g = "" if group is None else bool(((hit.table == group[0]) & (hit.by == group[1]) & (hit.v == group[2])).any())
        new = hit[~hit.set_index(["table", "by", "v"]).index.isin(b_strata[b_strata.lost].set_index(["table", "by", "v"]).index)]
        out.append({"planted": label, "size": share, "verdict on " + "table": f"{measure}: {r['verdict']}", "net %": 100 * r["net"][0], "group reported": g, "groups newly reported": len(new)})
        print(out[-1], flush=True)
STATE["plant"] = None
o = HERE / "out" / a.out; o.mkdir(parents=True, exist_ok=True)
(o / "sweep.md").write_text(md(pd.DataFrame(out), 3))

# columns: NULL on a share of rows
real_cols = compare.columns; res = []
for t, c in (("js", "func_name"), ("req", "referrer"), ("cookie", "expiry")):
    for share in (.05, .02, .01, .005, .002, .001):
        def f(d, share, rng, c=c):
            if "c:" + c not in d:
                return d
            hit = rng.random(len(d)) < share
            v = d["c:" + c].astype(object).where(~hit, "NULL"); return d.assign(**{"c:" + c: v.astype("category")})
        STATE["plant"] = (t, share, f)
        keep = dict(compare.FINEST); compare.FINEST.clear(); compare.FINEST[t] = keep[t]
        r, x, w = compare.columns(a.old, a.new, SITES); compare.FINEST.clear(); compare.FINEST.update(keep)
        q = r[r.column == c].iloc[0]; res.append({"table": t, "column": c, "NULL planted on": share, "blank old %": q["blank OLD %"], "blank new %": q["blank NEW %"], "reported": bool(q["p holm"] < .05)})
        print(res[-1], flush=True)
with open(o / "sweep.md", "a") as h:
    h.write("\n" + md(pd.DataFrame(res), 3))
