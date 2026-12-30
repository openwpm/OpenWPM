"""Sites that yield data in one arm only, judged by the data; and what a visit costs.

    python outcomes.py OLD NEW --out NAME
"""
import argparse, json, re
from collections import Counter
import numpy as np, pandas as pd
from common import DATA, HERE, guard
from lib import *

# Best over all attempts of a site. None of them reads the command status, except the last two.
USABLE = {
    "main document answered below 400": lambda v: v.main_status < 400,
    "... and something else was requested": lambda v: (v.main_status < 400) & (v.http_requests > 1),
    "... and JavaScript rows": lambda v: (v.main_status < 400) & (v.javascript > 0),
    "... and JavaScript rows of the top document": lambda v: (v.main_status < 400) & (v.js_top > 0),
    "... and cookies": lambda v: (v.main_status < 400) & (v.javascript_cookies > 0),
    "at least 10 responses": lambda v: v.http_responses >= 10,
    "reported ok": lambda v: v.ok,
    "reported ok, below 400, JavaScript rows": lambda v: v.ok & (v.main_status < 400) & (v.javascript > 0),
}


def why(v):
    r = np.where(v.ok, "ok", v.status.astype(object).fillna("no GetCommand"))
    e = v.error.astype(object).fillna("").astype(str)
    r = np.where(e.str.contains("JS instrumentation"), "instrument failed", r)
    r = np.where((r == "neterror"), "neterror", r)
    r = np.where((v.status.astype(object) == "ok") & ~v.ok, "not finalized", r)
    return pd.Series(np.where((r == "ok") & (v.main_status >= 400).to_numpy(), "ok, status " + v.main_status.fillna(0).astype(int).astype(str), r), index=v.index)


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("old"); ap.add_argument("new"); ap.add_argument("--out", required=True); a = ap.parse_args()
    for n in (a.old, a.new):
        guard(n.rsplit("-", 1)[0])
    o = HERE / "out" / a.out; o.mkdir(parents=True, exist_ok=True)
    V = {n: table(n, "visits").sort_values("dtg", key=lambda c: c.astype(str)) for n in (a.old, a.new)}
    sites = np.array(sorted(set(V[a.old].site) & set(V[a.new].site))); b = Boot(sites); rows, lists = [], []
    last = {n: v.assign(why=why(v)).pipe(lambda v: pd.concat([v[v.ok], v[~v.site.isin(v.site[v.ok])].iloc[::-1]])).drop_duplicates("site").set_index("site").rename_axis(None) for n, v in V.items()}
    for name, f in USABLE.items():
        x, y = (v.assign(u=f(v).fillna(False).astype(bool)).groupby("site").u.any().reindex(sites) for v in V.values())
        lost, won = x & ~y, y & ~x
        d = lost.astype(float) - won
        rows.append({"usable": name, "sites": len(sites), a.old: int(x.sum()), a.new: int(y.sum()), "only old": int(lost.sum()), "only new": int(won.sum()), "only old, % of sites, at most": 100 * upper(int(lost.sum()), len(sites)), "net loss, % of sites": pct(b.mean(d.to_numpy())), "p": pvalue(d.to_numpy())})
        lists.append(pd.DataFrame({"usable": name, "site": sites[lost.to_numpy()]}))
    L = pd.concat(lists).merge(last[a.old][["site_url", "why", "main_status", "csp", "javascript", "http_requests"]], left_on="site", right_index=True).merge(last[a.new][["why", "main_status", "javascript", "http_requests"]], left_on="site", right_index=True, suffixes=("_old", "_new"))
    L.to_csv(o / "usable_only_in_old.csv", index=False)
    cost = []
    for n, v in V.items():
        run, k = n.rsplit("-", 1); base = DATA / run / "runs" / run; raw = sorted((base / k).glob("*/crawl.sqlite"))
        log = Counter()
        for p in sorted((base / k).glob("*/openwpm.log")):
            for line in open(p, errors="replace"):
                for name, pat in LOG.items():
                    log[name] += bool(pat.search(line))
        run_log = (base / "launch.log").read_text() if (base / "launch.log").exists() else ""
        t = pd.to_numeric(v.duration) / 1000; ok = v.ok
        cost.append({"arm": n, "visits": len(v), "visits per site": len(v) / v.site.nunique(), "ok visits": int(ok.sum()), "timeouts": int((v.status == "timeout").sum()), "s per ok visit, median": t[ok].median(), "s per ok visit, 95 %": t[ok].quantile(.95), "browser hours": t.sum() / 3600,
                     "browser s per ok site": t.sum() / max(1, ok.sum()), "worker restarts": len(re.findall(rf"(?:EXIT|HANG) {k}-", run_log)), "database MB per 1000 visits": sum(p.stat().st_size for p in raw) / 1e3 / max(1, len(v)), "on disk (compressed) MB per 1000 visits": sum(p.stat().st_blocks * 512 for p in raw) / 1e3 / max(1, len(v)),
                     **{k2: log[k2] for k2 in LOG}})
    x, y = (final(n).duration.astype(float) / 1000 for n in V); i = x.index.intersection(y.index)
    d = (y[i] - x[i]); bt = Boot(i.to_numpy())
    host = []
    for run in dict.fromkeys(n.rsplit("-", 1)[0] for n in V):
        r = DATA / run / "runs" / run / "resources.csv"
        if r.exists():
            r = pd.read_csv(r); full = r[r.workers >= r.workers.max() * .95]
            host.append({"run (both arms)": run, "cpu %": full.cpu_pct.mean(), "load": full.load1.mean(), "firefox processes": full.firefox_procs.mean(), "memory used, GB below idle": r.mem_avail_gb.iloc[:3].mean() - full.mem_avail_gb.mean(), "minutes at full size": len(full) / 6})
    xt = pd.crosstab(last[a.old].why.reindex(sites).map(lambda w: w[:10] + "4xx/5xx" if str(w).startswith("ok, status") else w), last[a.new].why.reindex(sites).map(lambda w: w[:10] + "4xx/5xx" if str(w).startswith("ok, status") else w))
    text = [f"# Outcomes: {a.old} (old), {a.new} (new)\n", md(pd.DataFrame(rows), 4), "\nLast outcome per site, old (rows) by new (columns):\n", xt.to_markdown() + "\n",
            f"\nSites with JavaScript rows of an answered main document only in the old arm, by outcome (all in usable_only_in_old.csv):\n",
            md(L[L.usable == "... and JavaScript rows"].groupby(["why_old", "why_new"]).agg(sites=("site", "size"), examples=("site_url", lambda q: ", ".join(q.astype(str).head(4)))).reset_index().sort_values("sites", ascending=False).head(25)),
            "\n## Cost\n", pd.DataFrame(cost).set_index("arm").T.to_markdown(floatfmt=".2f") + "\n", f"\nSeconds per ok visit, new minus old, same site: mean {pct(bt.mean(d.to_numpy()), 1)}, median {d.median():+.2f} (n = {len(d)})\n",
            "\nCPU and memory are of the whole host with both arms; only runs with the same build in both arms tell builds apart.\n", md(pd.DataFrame(host))]
    (o / "outcomes.md").write_text("\n".join(text)); print("\n".join(text[1:4]))


LOG = {k: re.compile(p) for k, p in {
    "log: browser launches": r"Launching browser", "log: timeouts": r"Timeout while executing command", "log: critical child exceptions": r"CRITICAL",
    "log: errors": r" ERROR ", "log: lost records": r"Lost a record|Unsupported record|unsupported record", "log: crash": r"crash"}.items()}


def pct(e, scale=100):
    return f"{scale*e[0]:+.2f} [{scale*e[1]:+.2f}, {scale*e[2]:+.2f}]"


if __name__ == "__main__":
    main()
