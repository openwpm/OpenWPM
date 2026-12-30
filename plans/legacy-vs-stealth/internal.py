"""What a recorder lost, seen from inside one crawl: rows that must have a partner and do not.

    python internal.py ARM... --out NAME

A page that behaves differently changes both partners; a recorder that drops a row breaks the pair.
Reads the crawl itself, not the conversion, and looks at the visit that was used per site.
"""
import argparse, collections, json, sqlite3
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
import numpy as np, pandas as pd
from common import DATA, HERE, guard
from lib import *

CHECKS = ["responses without a request", "requests without a response", "redirects without a request", "DNS answers without a request", "completed frame documents without a navigation",
          "http(s) navigations without a request", "scripts recorded calling something, never requested", "cookies set by script without a cookie row", "cookies set by header without a cookie row", "missing event ordinals"]


def cookie_name(line, now=""):
    """The name of a cookie that should be stored; None for a deletion (empty, or over within two minutes of the visit's start)."""
    pair, *rest = line.split(";"); name, eq, value = pair.partition("=")
    if not eq or not value.strip():
        return None
    for k, _, x in (r.partition("=") for r in rest):
        k, x = k.strip().lower(), x.strip()
        try:
            if k == "max-age" and float(x) < 120:
                return None
            if k == "expires" and parsedate_to_datetime(x.replace("-", " ")).strftime("%Y-%m-%d %H:%M:%S") < now:
                return None
        except (ValueError, TypeError, IndexError):
            pass
    return name.strip()


def shard(job):
    path, visits = job
    c = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True); out = []
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    new = "storage_changes" in tables
    ordinals = collections.defaultdict(set); span = {}
    c.execute("CREATE TEMP TABLE used(visit_id INTEGER PRIMARY KEY, site INTEGER)"); c.executemany("INSERT INTO used VALUES (?,?)", [x[:2] for x in visits])
    q = lambda s: collections.defaultdict(list, {k: list(g) for k, g in group(c.execute(s))})  # noqa: E731
    def group(rows):
        d = collections.defaultdict(list)
        for v, *r in rows:
            d[v].append(r)
        return d.items()
    req = q("SELECT visit_id, request_id, url, resource_type FROM http_requests JOIN used USING(visit_id)")
    rsp = q("SELECT visit_id, request_id, headers, response_status, frame_id FROM http_responses JOIN used USING(visit_id)")
    red = q("SELECT visit_id, old_request_id, headers, response_status FROM http_redirects JOIN used USING(visit_id)")
    dns = q("SELECT visit_id, request_id FROM dns_responses JOIN used USING(visit_id)")
    nav = q("SELECT visit_id, url, frame_id FROM navigations JOIN used USING(visit_id)")
    js = q("SELECT DISTINCT visit_id, script_url FROM javascript JOIN used USING(visit_id)")
    jc = q("SELECT DISTINCT visit_id, value FROM javascript JOIN used USING(visit_id) WHERE symbol='window.document.cookie' AND operation='set'")
    ck = q("SELECT DISTINCT visit_id, key FROM storage_changes JOIN used USING(visit_id) WHERE storage_type='cookie'" if new else "SELECT DISTINCT visit_id, name FROM javascript_cookies JOIN used USING(visit_id)")
    ords = collections.defaultdict(list)
    src = [("http_requests", "event_ordinal"), ("http_responses", "event_ordinal"), ("http_redirects", "event_ordinal"), ("javascript", "event_ordinal"), ("navigations", "before_navigate_event_ordinal"), ("navigations", "committed_event_ordinal")]
    src += [("storage_changes" if new else "javascript_cookies", "event_ordinal")]
    for t, col in src:
        for v, o in c.execute(f"SELECT visit_id, {col} FROM {t} JOIN used USING(visit_id) WHERE {col} IS NOT NULL"):
            ords[v].append(o)
    for v, site, start in visits:
        now = str(datetime.fromisoformat(start) + timedelta(minutes=2))
        ids = {str(r[0]) for r in req[v]}; types = {str(r[0]): r[2] for r in req[v]}; urls = {r[1].split("#")[0] for r in req[v]}
        got = {str(r[0]) for r in rsp[v]} | {str(r[0]) for r in red[v]}
        names = {str(r[0]) for r in ck[v]}; navs = {r[1] for r in nav[v]}
        header = set()
        for r in rsp[v] + red[v]:
            try:
                header |= {cookie_name(l, now) for k, x in json.loads(r[1]) if k.lower() == "set-cookie" for l in x.split("\n")}
            except (ValueError, TypeError):
                pass
        frames = [r for r in rsp[v] if types.get(str(r[0])) in ("sub_frame", "main_frame") and r[2] == 200]
        script = {s[0].split("#")[0] for s in js[v] if s[0] and s[0].startswith("http") and " line " not in s[0]}
        docs = {r[0].split("#")[0] for r in nav[v] if r[0]}
        sets = {cookie_name(r[0], now) for r in jc[v] if r[0]} - {None}; header -= {None}
        webs = [r for r in nav[v] if (r[0] or "").startswith("http")]
        o = np.unique(np.array(ords[v], "int64"))
        pairs = [([r for r in rsp[v] if str(r[0]) not in ids], rsp[v]), (ids - got, ids), ([r for r in red[v] if str(r[0]) not in ids], red[v]), ([r for r in dns[v] if str(r[0]) not in ids], dns[v]),
                 ([r for r in frames if r[3] not in navs], frames), ([r for r in webs if r[0].split("#")[0] not in urls], webs), (script - urls - docs, script), (sets - names, sets), (header - names, header)]
        n = [(len(a), len(b)) for a, b in pairs] + [(int(o[-1] - o[0] + 1 - len(o)) if len(o) else 0, int(o[-1] - o[0] + 1) if len(o) else 0)]
        out += [(site, k, a, b) for k, (a, b) in zip(CHECKS, n)]
    return out


def one(name):
    run, k = name.rsplit("-", 1); guard(run); f = final(name)
    base = HERE / "conv" / name if name.startswith("planted") else DATA / run / "runs" / run / k
    jobs = [(str(base / s / "crawl.sqlite"), [(int(v), int(i), str(t)[:19]) for v, i, t in zip(g.visit_id, g.index, g.dtg)]) for s, g in f.groupby(f["shard"].astype(str))]
    with ProcessPoolExecutor(6) as ex:
        return pd.DataFrame([r for x in ex.map(shard, jobs) for r in x], columns=["site", "check", "broken", "all"])


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("arms", nargs="+"); ap.add_argument("--out", required=True); a = ap.parse_args()
    D = {n: one(n) for n in a.arms}; rows = []
    old = a.arms[0]; o = HERE / "out" / a.out; o.mkdir(parents=True, exist_ok=True)
    for n in a.arms:
        m = D[old].merge(D[n], on=["site", "check"], suffixes=("_o", "_n"))
        for k, g in m.groupby("check", sort=False):
            b = Boot(g.site.to_numpy())
            so, sn = g.broken_o / g.all_o.clip(lower=1), g.broken_n / g.all_n.clip(lower=1)
            d = b.mean((sn - so).to_numpy())
            rows.append({"check": k, "arm": n, "sites": len(g), "rows": int(g.all_n.sum()), "broken": int(g.broken_n.sum()), "broken %": 100 * g.broken_n.sum() / max(1, g.all_n.sum()),
                         f"points above {old}, per site": f"{100*d[0]:+.3f} [{100*d[1]:+.3f}, {100*d[2]:+.3f}]", "p": pvalue((sn - so).to_numpy())})
    r = pd.DataFrame(rows).sort_values(["check", "arm"], key=lambda c: c.map({k: i for i, k in enumerate(CHECKS)}) if c.name == "check" else c.map({k: i for i, k in enumerate(a.arms)}))
    r["p holm"] = r.groupby("arm").p.transform(holm); r = r.drop(columns="p")
    (o / "internal.md").write_text(f"# Broken pairs inside a crawl, sites ok in {old} and the arm\n\n" + md(r, 3)); print(md(r, 3))
    pd.concat([d.assign(arm=n) for n, d in D.items()]).query("broken > 0").to_csv(o / "internal.csv", index=False)


if __name__ == "__main__":
    main()
