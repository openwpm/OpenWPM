"""Does arm NEW lose what arm OLD records?

    python compare.py OLD NEW --out NAME [--ref ARM...] [--floor ARM ARM] [--sites N]

--ref: release crawls made at another time. Their keys are the yardstick: how many of them does OLD
       find again, how many does NEW? Both arms are equally far from it in time.
--floor: two crawls of the release at one time.
"""
import argparse, json
import numpy as np, pandas as pd
from common import HERE, guard
import lib
from lib import *

MARGIN = json.loads((HERE / "margins.json").read_text())
SURFACE = json.loads((HERE / "surface.json").read_text())
# JavaScript differences drift over a crawl: 15-minute blocks vary up to 2.46 times as much as sites (RL-10k).
JS_WIDER = 2.5
PAIRS = {tuple(p) for p in SURFACE["pairs"]}


def surface_hashes(expected):
    """(symbol, operation) hashes v0.39.0 records, without the expected losses unless wanted."""
    p = pd.DataFrame([q for q in sorted(PAIRS) if expected or not exception(*q)], columns=["sym", "op"])
    return khash(p, ["sym", "op"])


def recorded(d):
    """Without sendBeacon calls: in N they are derived from requests, a third of them without a call."""
    return ~((d.sym.astype(str) == "window.navigator.sendBeacon") & (d.op.astype(str) == "call")).to_numpy()


def sel(name, t):
    return arm(name, t)


def loss(a, old, new, ref, floor, boot_cache):
    rows = []
    def boot(sites):
        k = (len(sites), int(sites.sum()) if len(sites) else 0)
        return boot_cache.setdefault(k, Boot(sites, blocks=final(old).start.loc[sites].dt.floor("15min")))
    left_out = len(PAIRS) - len(surface_hashes(False))
    for name, (t, key) in MEASURES.items():
        least, wider = (JS_WIDER, 1.0) if t == "js" else (None, None)
        variants = [(name, surface_hashes(False))] + ([(f"{name}, with the {left_out} left-out pairs", surface_hashes(True))] if name == "JS symbols" else []) if t == "js" else [(name, None)]
        for label, sf in variants:
            r = {"measure": label}
            s = ok_sites(old, new); b = boot(s)
            o, n = keys(sel(old, t), key, s, sf), keys(sel(new, t), key, s, sf)
            only_o, only_n = o[~o.k.isin(n.k)], n[~n.k.isin(o.k)]
            co, cl, cg = per_site(s, o.site), per_site(s, only_o.site), per_site(s, only_n.site)
            r |= {"sites": len(s), "keys OLD": len(o), "missing in NEW": len(only_o), "only in NEW": len(only_n)}
            cn = co - cl + cg
            r["net"] = b.mean((cl - cg) / np.maximum(np.maximum(co, cn), 1), least)
            r["net pooled"] = b.ratio(cl - cg, co)
            do, dn = (d[np.isin(khash(d, ["sym", "op"]), sf)] if sf is not None else d for d in (sel(old, t), sel(new, t)))
            ro, rn = (per_site(s, d.site[d.site.isin(s)], d.n[d.site.isin(s)]) for d in (do, dn))
            r["rows log2"] = b.mean(np.log2(rn + 1) - np.log2(ro + 1), wider)
            r["rows OLD"], r["rows NEW"] = int(ro.sum()), int(rn.sum())
            fine = [*key, "frame"] if t == "js" else key
            go, gn = (pd.Series(d.n.to_numpy(), khash(d, ["site", *fine])).groupby(level=0).sum() for d in (do[do.site.isin(s)], dn[dn.site.isin(s)]))
            so = do[do.site.isin(s)]; at = pd.Series(so.site.to_numpy(), khash(so, ["site", *fine])); at = at[~at.index.duplicated()]
            i = go.index.intersection(gn.index); site = at[i].to_numpy()
            r["matched log2"] = b.mean(np.log2((per_site(s, site, gn[i].to_numpy()) + 1) / (per_site(s, site, go[i].to_numpy()) + 1)), wider)
            if ref:
                s2 = ok_sites(old, new, *ref); b2 = boot(s2)
                num, den, back = (np.zeros(len(s2)) for _ in range(3))
                for q in ref:
                    k = keys(sel(q, t), key, s2, sf)
                    in_o, in_n = k.k.isin(o.k), k.k.isin(n.k)
                    num += per_site(s2, k.site, in_o.astype(float) - in_n); den += per_site(s2, k.site); back += per_site(s2, k.site, (in_n & ~in_o).astype(float))
                r["ref sites"], r["ref keys"] = len(s2), int(den.sum())
                r["anchored"] = b2.mean(num / np.maximum(den, 1), least); r["ref only NEW"] = (back / np.maximum(den, 1)).mean(); r["ref only OLD"] = r["anchored"][0] + r["ref only NEW"]; r["anchored pooled"] = b2.ratio(num, den)
            if floor:
                s3 = ok_sites(old, new, *floor); b3 = boot(s3)
                def missing(p, q):
                    p, q = keys(sel(p, t), key, s3, sf), keys(sel(q, t), key, s3, sf)
                    return per_site(s3, p.site, ~p.k.isin(q.k)) / np.maximum(per_site(s3, p.site), 1)
                m0 = missing(old, new); pairs = [q for x, y in zip(floor[::2], floor[1::2]) for q in ((x, y), (y, x))]
                m1 = sum(missing(x, y) for x, y in pairs) / len(pairs)
                r["floor sites"] = len(s3); r["missing share"], r["floor share"] = m0.mean(), m1.mean()
                r["over floor"] = b3.mean(m0 - m1)
            r["verdict"], r["smallest loss excluded"] = verdict(label, r)
            narrow = {k: (v[0], *(v[0] + (x - v[0]) / v[5] for x in v[1:5])) for k, v in r.items() if k in ("net", "anchored", "rows log2", "matched log2")}
            if verdict(label, narrow)[0] == "LOSS above margin" != r["verdict"]:
                r["verdict"] += " (LOSS before widening)"
            if not ref and MARGIN["keys"].get(label):
                r["verdict"] += " (net only)"  # gains may hide a loss
            rows.append(r)
    return rows


def verdict(label, r):
    """PLAN.md, rule 1. Losses are positive; an estimate is (value, low, high, very low): the last is
    the lower end of a 99.5 % interval, for the claim that there is a loss."""
    m = MARGIN["keys"].get(label)
    if m is None:
        return "report only", np.nan
    est = {k: r[k] for k in ("anchored", "net") if k in r}
    volume, rm = [r["rows log2"], r["matched log2"]], MARGIN["rows log2"]
    worst = np.max([e[2] for e in est.values()])  # NaN if one is unknown: undecided
    small = any(e[3] > 0 for e in est.values()) or any(v[4] < 0 for v in volume)
    if any(e[3] > m for e in est.values()) or any(v[4] < -rm for v in volume):
        return "LOSS above margin", worst
    if worst < m and all(v[1] > -rm for v in volume):
        return "no loss above margin" + (", but a small loss" if small else ""), worst
    return "UNDECIDED" + (", some loss" if small else ""), worst


STRATA = {
    "js": ["sym+op", "op", "frame", "scheme", "party", "at", "evaled", "host", "csp"],
    "req": ["rtype", "meth", "frame", "scheme", "party", "status", "redirected", "body", "host", "rtype+frame", "csp"],
    "resp": ["st", "rtype", "frame", "party", "cached", "host", "csp"],
    "redir": ["st", "rtype", "party", "host"],
    "cookie": ["rec", "cause", "party", "httponly", "session", "samesite", "dom", "csp"],
    "nav": ["frame", "scheme", "trans", "csp"],
    "dns": ["addr", "rtype", "dom", "csp"],
}
FINEST = {"js": ["sym", "op", "script", "frame"], "req": ["u", "rtype", "meth"], "resp": ["u", "meth", "st"], "redir": ["u", "to", "st"],
          "cookie": ["h", "name_n", "rec", "cause"], "nav": ["u", "frame"], "dns": ["h"]}


def strata(old, new, sites, ref=()):
    """Per table, attribute and value: distinct keys in OLD minus NEW, tested by site, Holm over all tests.

    With a reference crawl also: of the sites where it has the group, OLD has it and NEW does not, minus the
    reverse. Gains on sites where it does not have the group cannot hide a loss there; gains where it does can."""
    out = []
    csp = final(old).csp.astype(object).fillna("no main document")
    for t, attrs in STRATA.items():
        D = {}
        for z in (old, new, *ref[:1]):
            d = sel(z, t); d = d[d.site.isin(sites)]
            if t == "js":
                d = d[np.isin(khash(d, ["sym", "op"]), surface_hashes(True)) & recorded(d)]
            D[z] = d.assign(csp=pd.Categorical(d.site.map(csp)))
        for a in attrs:
            part = {}
            for z in (old, new, *ref[:1]):
                d = D[z]; p = a.split("+")
                if t == "js" and a != "sym+op":  # there they are named
                    d = d[~overwriting(d)]
                lab = d[p[0]].astype(str).str.cat(d[p[1]].astype(str), sep=" ") if len(p) > 1 else d[a].astype(str)
                lab = lab.astype("category")
                k = pd.DataFrame({"site": d.site.to_numpy(), "v": lab.to_numpy(), "n": d.n.to_numpy(), "k": khash(d, ["site", *FINEST[t]])}).drop_duplicates(["v", "k"])
                part[z] = k.groupby(["v", "site"], observed=True).agg(keys=("k", "size"), rows=("n", "sum")).reset_index()
            m = part[old].merge(part[new], on=["v", "site"], how="outer", suffixes=("_o", "_n")).fillna({"keys_o": 0, "keys_n": 0, "rows_o": 0, "rows_n": 0})
            m["d"] = m.keys_o - m.keys_n; m["s"] = (m.keys_o > 0) & (m.keys_n == 0); m["g"] = (m.keys_o == 0) & (m.keys_n > 0)
            m["d2"] = m.d ** 2
            g = m.groupby("v", observed=True).agg(old=("keys_o", "sum"), new=("keys_n", "sum"), rows_old=("rows_o", "sum"), rows_new=("rows_n", "sum"), net=("d", "sum"), v2=("d2", "sum"), sites=("site", "nunique"), differing=("d", np.count_nonzero), sites_old_only=("s", "sum"), sites_new_only=("g", "sum")).reset_index()
            g = g[(g.sites >= 10)]
            if ref:
                have = [set(zip(q.v.astype(str), q.site)) for q in (part[old], part[new], part[ref[0]])]
                e = pd.DataFrame([(v, i, ((v, i) in have[0]) - ((v, i) in have[1])) for v, i in have[2]], columns=["v", "site", "e"])
                e = e.groupby("v").agg(ref_sites=("e", "size"), lost_sites=("e", "sum"), differing=("e", np.count_nonzero))
                e["p_ref"] = [1.0 if m == 0 else pvalue(np.repeat([1, -1], [(m + n) // 2, (m - n) // 2])) for m, n in zip(e.differing, e.lost_sites)]
                g = g.merge(e.drop(columns="differing"), left_on=g.v.astype(str), right_index=True, how="left").drop(columns="key_0").fillna({"ref_sites": 0, "lost_sites": 0, "p_ref": 1.0})
            by = dict(tuple(m.groupby("v", observed=True)))
            g["p"] = [pvalue(by[v].d.to_numpy()) for v, n, q in zip(g.v, g.net, g.v2)]
            g.insert(0, "table", t); g.insert(1, "by", a); out.append(g)
    x = pd.concat(out, ignore_index=True)
    x["expected"] = [(exception(*v.rsplit(" ", 1)) or "") if (t, b) == ("js", "sym+op") else "" for t, b, v in zip(x.table, x.by, x.v)]
    x["share"] = x.net / x.old.clip(lower=1)
    x["p holm"] = holm(x.p)
    if ref:  # two looks at each group: Holm over both
        h = holm(np.r_[x.p, x.p_ref]); a, b = h[:len(x)], h[len(x):]
        lost, back = (b < .05) & (x.lost_sites > 0).to_numpy(), (a < .05) & (x.net > 0).to_numpy()
        x["p holm"], x["found by"] = np.where(lost, np.minimum(a, b), a), np.select([lost & back, lost, back], ["both", "reference", "net"], "")
        x = x.drop(columns="p_ref")
    x["lost"] = (x["p holm"] < .05) & ((x.net > 0) | ((x["found by"] != "") if ref else False))
    x["smallest loss excluded"] = ((x.net + 1.96 * np.sqrt(x.v2)) / x.old.clip(lower=1)).where(x.differing >= FEW)
    return x.drop(columns=["v2", "differing"]).sort_values("net", ascending=False)


FILLED_AS = {"NULL": "blank", "empty": "blank", "undefined": "blank", "undefined TRUNCATED": "blank"}


def columns(old, new, sites, floor=None):
    """Columns of rows matched by site and finest key."""
    res, trans = [], []
    def matched(x, y, t, s):
        a, b = (arm(z, t, True) for z in (x, y))
        a, b = (d[d.site.isin(s)] for d in (a, b))
        if t == "js":
            a, b = a[recorded(a)], b[recorded(b)]
        a, b = (d.assign(k=khash(d, ["site", *FINEST[t]])).drop_duplicates("k").set_index("k") for d in (a, b))
        i = a.index.intersection(b.index)
        return a.loc[i], b.loc[i]
    for t in FINEST:
        a, b = matched(old, new, t, sites)
        f = matched(*floor[:2], t, ok_sites(*floor[:2])) if floor else None
        cols = [c[2:] for c in a.columns if c.startswith("c:") and "#" not in c]
        for c in cols:
            if c in ("time_stamp",) and False:
                continue
            sa, sb = a["c:" + c].astype(str).to_numpy(), b["c:" + c].astype(str).to_numpy()
            blank = [np.isin(s, list(FILLED_AS)) for s in (sa, sb)]
            d = per_site(sites, a.site.to_numpy(), blank[1].astype(float) - blank[0])
            same = (a["c:" + c + "#h"].to_numpy() == b["c:" + c + "#h"].to_numpy())
            fsame = np.nan
            if f:
                fsame = (f[0]["c:" + c + "#h"].to_numpy() == f[1]["c:" + c + "#h"].to_numpy()).mean() if len(f[0]) else np.nan
            la, lb = a["c:" + c + "#n"].to_numpy(), b["c:" + c + "#n"].to_numpy()
            both = (la > 0) & (lb > 0)
            res.append({"table": t, "column": c, "matched": len(a), "blank OLD %": 100 * blank[0].mean(), "blank NEW %": 100 * blank[1].mean(),
                        "p": pvalue(d), "same type %": 100 * (sa == sb).mean(), "same value %": 100 * same.mean(), "same value, floor %": 100 * fsame,
                        "log2 length": np.log2(lb[both] / la[both]).mean() if both.any() else np.nan})
            diff = sa != sb
            if diff.any():
                sym = (a.sym.astype(str) + " " + a.op.astype(str)).to_numpy() if t == "js" and c in ("value", "arguments") else np.full(len(a), "")
                x = pd.DataFrame({"site": a.site.to_numpy()[diff], "sym": sym[diff], "f": sa[diff], "t": sb[diff]})
                fwd = x.groupby(["sym", "f", "t", "site"]).size()
                key = {}
                for (sy, p, q, st), n in fwd.items():
                    k, sg = ((sy, p, q), 1) if p < q else ((sy, q, p), -1)
                    key.setdefault(k, {}); key[k][st] = key[k].get(st, 0) + sg * n
                for (sy, p, q), per in key.items():
                    v = np.array(list(per.values()), float); n = v.sum()
                    if len(per) >= 10 or abs(n) >= 50:
                        trans.append({"table": t, "column": c, "symbol": sy, "OLD": p if n > 0 else q, "NEW": q if n > 0 else p, "net rows": abs(n), "sites": len(per), "p": pvalue(v)})
    r, x = pd.DataFrame(res), pd.DataFrame(trans, columns=["table", "column", "symbol", "OLD", "NEW", "net rows", "sites", "p"])
    r["p holm"], x["p holm"] = holm(r.p), holm(x.p)
    # all rows, not only matched ones
    na, nb = (table(z, "null").set_index(["table", "column", "site"]) for z in (old, new))
    m = na.add_suffix("_o").join(nb.add_suffix("_n"), how="inner").reset_index(); m = m[m.site.isin(sites)]
    m["d"] = (m.null_n + m.empty_n) / m.rows_n - (m.null_o + m.empty_o) / m.rows_o
    allrows = []
    for (t, c), g in m.groupby(["table", "column"], observed=True):
        allrows.append({"table": t, "column": c, "sites": len(g), "blank OLD %": 100 * (g.null_o + g.empty_o).sum() / g.rows_o.sum(), "blank NEW %": 100 * (g.null_n + g.empty_n).sum() / g.rows_n.sum(),
                        "NULL OLD %": 100 * g.null_o.sum() / g.rows_o.sum(), "NULL NEW %": 100 * g.null_n.sum() / g.rows_n.sum(),
                        "site mean, points": 100 * g.d.mean(), "p": pvalue(g.d.to_numpy())})
    w = pd.DataFrame(allrows); w["p holm"] = holm(w.p)
    return r, x.sort_values("net rows", ascending=False), w


def pct(e, scale=100, digits=2):
    return "" if not isinstance(e, tuple) else f"{scale*e[0]:+.{digits}f} [{scale*e[1]:+.{digits}f}, {scale*e[2]:+.{digits}f}]"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("old"); ap.add_argument("new"); ap.add_argument("--out", required=True)
    ap.add_argument("--ref", nargs="*", default=[]); ap.add_argument("--floor", nargs="*", default=[], help="pairs of crawls of one build: OLD OLD2 NEW NEW2"); ap.add_argument("--only", choices=["loss"])
    ap.add_argument("--answered", action="store_true", help="only sites whose main document is below 400 in every crawl compared")
    a = ap.parse_args(); lib.ANSWERED = a.answered
    everything = [a.old, a.new, *a.ref]
    if len(set(everything)) < len(everything) or len(a.floor) % 2 or any(x == y for x, y in zip(a.floor[::2], a.floor[1::2])):
        ap.error("a crawl cannot be compared with itself, be its own floor or its own reference")
    if len(a.floor) == 2:
        print("One floor only: 'over floor' also contains the difference in noise between the builds.")
    for n in (*everything, *a.floor):
        guard(n.rsplit("-", 1)[0])
    out = HERE / "out" / a.out; out.mkdir(parents=True, exist_ok=True)
    rows = loss(a, a.old, a.new, a.ref, a.floor, {})
    json.dump(rows, open(out / "loss.json", "w"), indent=1, default=lambda x: x.item() if hasattr(x, "item") else str(x))
    show = pd.DataFrame([{"measure": r["measure"], "verdict": r["verdict"], "sites": r["sites"], "keys OLD": r["keys OLD"], "missing": r["missing in NEW"], "only NEW": r["only in NEW"],
                          "net loss, points": pct(r["net"]), "anchored loss, points": pct(r.get("anchored")), "of the reference's keys only OLD / only NEW, %": f"{100*r['ref only OLD']:.2f} / {100*r['ref only NEW']:.2f}" if "ref only OLD" in r else "", "net, pooled %": pct(r["net pooled"], digits=1), "ref sites": r.get("ref sites", ""), "over floor, points": pct(r.get("over floor")),
                          "missing / floor %": f"{100*r['missing share']:.1f} / {100*r['floor share']:.1f}" if "floor share" in r else "", "rows, log2 NEW/OLD": pct(r["rows log2"], 1, 3), "rows of keys in both, log2": pct(r["matched log2"], 1, 3), "loss excluded from %": 100 * r["smallest loss excluded"], "widened by / blocks vary by: net, anchored, rows, matched": " ".join(f"{r[k][5]:.1f}/{r[k][6]:.1f}" for k in ("net", "anchored", "rows log2", "matched log2") if k in r)} for r in rows])
    text = [f"# {a.old} (old) against {a.new} (new)\n", "Positive = lost in the new arm. 95 % intervals, sites resampled; those of JavaScript are widened by the factor in the last column (PLAN.md, Intervals).\n", md(show)]
    if not a.only:
        s = ok_sites(a.old, a.new)
        x = strata(a.old, a.new, s, a.ref); x.to_csv(out / "strata.csv", index=False)
        c = [k for k in x.columns if k not in ("p", "lost")]
        hit = x[x.lost]
        text += [f"\n## Systematic losses: {len(hit)} of {len(x)} groups (Holm, 5 %)\n", "Expected, by reason:\n",
                 md(hit[hit.expected != ""].groupby("expected").agg(groups=("v", "size"), keys=("net", "sum"), rows=("rows_old", "sum"), most_sites=("sites_old_only", "max")).reset_index()),
                 "Not expected:\n", md(hit[hit.expected == ""].sort_values("lost_sites" if a.ref else "net", ascending=False)[c].drop(columns="expected")),
                 f"\nGroups with significantly more in the new arm: {int(((x['p holm'] < .05) & (x.net < 0)).sum())}; the largest:\n", md(x[(x["p holm"] < .05) & (x.net < 0)][c].tail(25).iloc[::-1])]
        r, t, w = columns(a.old, a.new, s, a.floor)
        r.to_csv(out / "columns.csv", index=False); t.to_csv(out / "transitions.csv", index=False); w.to_csv(out / "blank.csv", index=False)
        text += ["\n## Columns of matched rows\n", md(r.drop(columns="p")), "\n## Blank share over all rows, significant changes\n", md(w[w["p holm"] < .05].drop(columns="p")),
                 "\n## Changes of type or format, significant\n", md(t[t["p holm"] < .05].drop(columns="p").head(60))]
    (out / "report.md").write_text("\n".join(text))
    print(show.to_string())


if __name__ == "__main__":
    main()
