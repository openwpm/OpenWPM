"""Reduce one arm of a crawl, in the v0.39.0 schema, to keys, column states and visits.

    python extract.py NAME [NAME...]     NAME = RUN-ARM, e.g. RR-1k-A
    python extract.py NAME=DIRECTORY     shards from another directory

An arm that conv/NAME exists for (convert_run.py) is read from there. Writes ext/NAME/TABLE/SHARD.parquet.
Every ok visit contributes, one row per key: how many rows it stands for and, from its first
row, state, length and hash of every column. visits has all visits, whatever their outcome.
"""
import hashlib, json, os, re, sqlite3, sys, zlib
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np, pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent / "utils-a9d9233"))
from openwpm_utils.records import _domain  # offline suffix list
from common import DATA, HERE, guard

SKIP = {"id", "browser_id", "visit_id", "uuid", "request_id", "old_request_id", "new_request_id", "extension_session_uuid"}
PREFIX = 400
TEXT = {"main_url", "csp", "error", "status", "site_url", "host", "dom", "dtg", "samesite", "trans"}
TOKEN = re.compile(r"[0-9a-f]{8}-[0-9a-f-]{27}|[0-9a-f]{12,}|(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{20,}|\d+", re.I)
CONTENT = {"js": "javascript", "req": "http_requests", "resp": "http_responses", "redir": "http_redirects",
           "cookie": "javascript_cookies", "nav": "navigations", "dns": "dns_responses"}


@lru_cache(300_000)
def norm(url):
    """Scheme, host and path with every number and id replaced; no query."""
    if not isinstance(url, str) or not url:
        return "(none)"
    if url.startswith(("data:", "about:", "javascript:")):
        return url[:url.find(":") + 1] if url[0] != "a" else url[:40]
    if url.startswith("blob:"):
        return "blob:" + norm(url[5:]).rsplit("/", 1)[0]
    try:
        s = urlsplit(url)
        return f"{s.scheme}://{TOKEN.sub('#', s.hostname or '')}{TOKEN.sub('#', s.path or '/')}"[:300]
    except ValueError:
        return "(invalid)"


@lru_cache(300_000)
def dom(url):
    try:
        h = urlsplit(url).hostname if isinstance(url, str) else None
    except ValueError:
        h = None
    return _domain(h) if h else None


def scheme(url):
    return url.split(":", 1)[0] if isinstance(url, str) and ":" in url else "none"


FORMATS = [("undefined", r"undefined$"), ("null", r'"?null"?$'), ("bool", r"(true|false)$"), ("int", r"-?\d+$"), ("float", r"-?\d*\.\d+(e-?\d+)?$"),
           ("datetime", r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d"), ("SERIALIZATION ERROR", r"SERIALIZATION ERROR"), ("FUNCTION", r"FUNCTION$"),
           ("url", r"(https?|wss?|blob|data|about|moz-extension|resource|chrome|file|javascript):"), ("array", r"\["), ("object", r"\{")]
FORMATS = [(n, re.compile(p)) for n, p in FORMATS]


@lru_cache(400_000)
def fmt(v):
    if v == "":
        return "empty"
    m = re.match(r"\[object (\w+)\]$", v)
    if m:
        return v
    for n, p in FORMATS:
        if p.match(v):
            return n
    return "text"


@lru_cache(200_000)
def shape(v):
    """Types of the serialised arguments."""
    try:
        a = json.loads(v)
    except ValueError:
        return "long array" if len(v) >= PREFIX else "invalid JSON"
    return "(" + ",".join(fmt(x) if isinstance(x, str) else type(x).__name__ for x in a[:4]) + (",..." if len(a) > 4 else "") + ")"


def states(df, columns):
    """Replace every column by state, length and hash."""
    out = {}
    for c in columns:
        v, n, cut = df[c].tolist(), df[c + "#n"], df[c + "#cut"]
        args = c == "arguments"
        s = ["NULL" if x is None else type(x).__name__ if not isinstance(x, str) else shape(x) if args else fmt(x) for x in v]
        s = [a + " TRUNCATED" if t else a for a, t in zip(s, cut)]
        out[c] = pd.Categorical(s)
        out[c + "#n"] = n.fillna(-1).astype("int32").to_numpy()
        out[c + "#h"] = np.array([0 if x is None else zlib.crc32(str(x).encode("utf-8", "replace")) for x in v], "uint32")
    return pd.DataFrame(out, index=df.index)


class Shard:
    def __init__(self, path):
        self.db = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
        self.db.text_factory = lambda b: b.decode("utf-8", "replace")

    def q(self, sql):
        cur = self.db.execute(sql)
        names = [d[0] for d in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=names, dtype=object)

    def columns(self, t):
        return [r[1] for r in self.db.execute(f"PRAGMA table_info({t})") if r[1] not in SKIP and r[1] != "receiver"]

    def rows(self, t):
        cols = self.columns(t)
        sel = ", ".join(f'CASE WHEN typeof("{c}")=\'text\' THEN substr("{c}",1,{PREFIX}) ELSE "{c}" END "{c}", octet_length("{c}") "{c}#n", '
                        f'coalesce(instr(substr("{c}",-12),\'TRUNCATED\')>0,0) "{c}#cut"' for c in cols)
        extra = ", request_id" if t in ("http_requests", "http_responses", "dns_responses") else ", old_request_id" if t == "http_redirects" else ""
        order = "rowid"
        return cols, self.q(f"SELECT visit_id, abs(id) id{extra}, {sel} FROM {t} WHERE visit_id IN (SELECT v FROM ok) ORDER BY {order}") if t != "navigations" else \
            self.q(f"SELECT visit_id, rowid id, {sel} FROM {t} WHERE visit_id IN (SELECT v FROM ok) ORDER BY {order}")


def csp_class(headers):
    pol = [v for k, v in headers if k.lower() == "content-security-policy"]
    if not pol:
        return "no CSP"
    inline = ev = False
    for p in (x for v in pol for x in v.split(",")):
        d = {}
        for part in p.split(";"):
            w = part.strip().split()
            if w:
                d.setdefault(w[0].lower(), [x.lower() for x in w[1:]])
        e = d.get("script-src", d.get("default-src"))
        el = d.get("script-src-elem", e)
        strict = lambda s: any(x.startswith(("'nonce-", "'sha", "'strict-dynamic")) for x in s)  # noqa: E731
        inline |= el is not None and ("'unsafe-inline'" not in el or strict(el))
        ev |= e is not None and "'unsafe-eval'" not in e
    return "CSP blocks " + " and ".join(["inline"] * inline + ["eval"] * ev) if inline or ev else "CSP permits both"


def visits(s, path):
    v = s.q("""SELECT s.visit_id, s.site_rank site, s.site_url, h.command_status status, coalesce(h.error,'') error, h.retry_number retry, h.duration, h.dtg,
        EXISTS (SELECT 1 FROM crawl_history f WHERE f.visit_id=s.visit_id AND f.command='FinalizeCommand' AND f.command_status='ok') finalized,
        EXISTS (SELECT 1 FROM incomplete_visits i WHERE i.visit_id=s.visit_id) incomplete
        FROM site_visits s LEFT JOIN crawl_history h ON h.visit_id=s.visit_id AND h.command='GetCommand' GROUP BY s.visit_id""")
    for t in CONTENT.values():
        v = v.merge(s.q(f"SELECT visit_id, count(*) {t} FROM {t} GROUP BY 1"), how="left", on="visit_id")
    v = v.merge(s.q("SELECT visit_id, count(*) js_top FROM javascript WHERE frame_id=0 GROUP BY 1"), how="left", on="visit_id")
    m = s.q("""SELECT r.visit_id, r.response_status main_status, r.headers, r.url main_url FROM http_responses r JOIN http_requests q
        ON q.visit_id=r.visit_id AND q.request_id=r.request_id WHERE q.resource_type='main_frame' ORDER BY r.id""").drop_duplicates("visit_id", keep="last")
    m["csp"] = [csp_class(json.loads(h)) for h in m.headers]
    v = v.merge(m.drop(columns="headers"), how="left", on="visit_id")
    n = [*CONTENT.values(), "js_top"]
    v[n] = v[n].fillna(0).astype(int)
    v["ok"] = (v.status == "ok") & v.finalized.astype(bool)
    v["shard"] = path.parent.name
    return v


def set_cookie_names(s):
    out = set()
    for t in ("http_responses", "http_redirects"):
        for vid, h in s.db.execute(f"SELECT visit_id, headers FROM {t} WHERE headers LIKE '%set-cookie%'"):
            for k, val in json.loads(h):
                if k.lower() == "set-cookie":
                    out |= {(vid, line.split("=", 1)[0].strip()) for line in val.split("\n")}
    return out


def reduce(df, key, attrs, cols):
    n = df.groupby(["site", *key], sort=False, observed=True).size().rename("n").reset_index()
    first = df.drop_duplicates(["site", *key])
    st = states(first, cols)
    st.columns = ["c:" + c for c in st.columns]
    first = pd.concat([first[["site", "visit_id", *key, *attrs, "id"]], st], axis=1)
    return first.merge(n, on=["site", *key])


def shard(job):
    name, path = job
    out = HERE / "ext" / name
    s = Shard(path)
    if not s.db.execute("SELECT 1 FROM sqlite_master WHERE name='dns_responses'").fetchone():
        return name, path.parent.name, 0
    v = visits(s, path)
    s.db.execute("CREATE TEMP TABLE ok(v INTEGER PRIMARY KEY)")
    s.db.executemany("INSERT INTO ok VALUES (?)", [(int(x),) for x in v.visit_id[v.ok]])
    site, url = dict(zip(v.visit_id, v.site)), dict(zip(v.visit_id, v.main_url))
    res, null = {"visits": v}, []

    def load(t):
        cols, d = s.rows(t)
        d.insert(0, "site", d.visit_id.map(site).astype("int32"))
        g = d.groupby("site")
        for c in cols:
            x = pd.DataFrame({"site": d.site, "null": d[c].isna(), "empty": d[c].map(lambda z: z == "")})
            x = x.groupby("site")[["null", "empty"]].sum().astype("int32")
            x["rows"], x["table"], x["column"] = g.size(), t, c
            null.append(x.reset_index())
        return cols, d

    def frame(top, frame_id, doc):
        """Where a record comes from, relative to the top document."""
        r = []
        for t, f, u in zip(top, frame_id, doc):
            r.append("unknown" if f is None else "blank/srcdoc" if scheme(u) == "about" else "no tab" if f < 0 else "top" if f == 0 else
                     "blob/data" if scheme(u) in ("blob", "data") else "same-site" if dom(u) == dom(t) else "cross-site")
        return pd.Categorical(r)

    # javascript
    cols, d = load("javascript")
    top = [t if scheme(t).startswith("http") else url.get(x) for t, x in zip(d.top_level_url, d.visit_id)]
    d["frame"] = frame(top, d.frame_id, d.document_url)
    d["script"] = d.script_url.map(norm)
    d["scheme"] = d.document_url.map(scheme)
    d["party"] = np.where([dom(a) == dom(b) for a, b in zip(d.script_url, top)], "first", "third")
    d["host"] = d.script_url.map(dom)
    d["at"] = d.script_url.map(lambda u: "@" in (u or ""))
    d["blob"] = d.script_loc_eval.map(bool)
    js_set = {(a, (b or "").split("=", 1)[0].strip()) for a, b, sy, o in zip(d.visit_id, d.value, d.symbol, d.operation) if sy == "window.document.cookie" and o == "set"}
    d = d.rename(columns={"blob": "evaled"})
    d["sym"], d["op"] = d.symbol, d.operation
    res["js"] = reduce(d, ["sym", "op", "script", "frame"], ["scheme", "party", "host", "at", "evaled"], cols)
    # requests
    cols, d = load("http_requests")
    d["frame"] = np.where(d.resource_type == "main_frame", "top", frame(d.top_level_url, d.frame_id, d.loading_href))
    d["u"], d["rtype"], d["meth"] = d.url.map(norm), d.resource_type, d.method
    d["party"] = np.where([dom(a) == dom(b) for a, b in zip(d.url, d.top_level_url)], "first", "third")
    d["host"], d["scheme"] = d.url.map(dom), d.url.map(scheme)
    r = s.q("SELECT visit_id, request_id, max(response_status) st FROM http_responses GROUP BY 1,2")
    h = s.q("SELECT visit_id, old_request_id rid, count(*) hops FROM http_redirects GROUP BY 1,2")
    st = dict(zip(zip(r.visit_id, r.request_id), r.st)); hops = {(a, int(b)) for a, b in zip(h.visit_id, h.rid)}
    ids = list(zip(d.visit_id, d.request_id))
    d["status"] = [f"{st[i] // 100}xx" if st.get(i) else "no response" for i in ids]
    d["redirected"] = [i in hops for i in ids]
    d["body"] = ["raw" if a else "parsed" if b else "none" for a, b in zip(d.post_body_raw, d.post_body)]
    res["req"] = reduce(d, ["u", "rtype", "meth"], ["frame", "party", "host", "scheme", "status", "redirected", "body"], cols)
    rtype = dict(zip(ids, d.resource_type)); party = dict(zip(ids, d.party)); fr = dict(zip(ids, d.frame))
    # responses
    cols, d = load("http_responses")
    ids = list(zip(d.visit_id, d.request_id))
    d["u"], d["meth"], d["st"] = d.url.map(norm), d.method, d.response_status.astype(str)
    d["rtype"], d["party"], d["frame"] = ([m.get(i, "no request") for i in ids] for m in (rtype, party, fr))
    d["host"], d["cached"] = d.url.map(dom), d.is_cached.map(str)
    res["resp"] = reduce(d, ["u", "meth", "st"], ["rtype", "party", "frame", "host", "cached"], cols)
    # redirects
    cols, d = load("http_redirects")
    d["u"], d["to"], d["st"], d["host"] = d.old_request_url.map(norm), d.new_request_url.map(norm), d.response_status.astype(str), d.old_request_url.map(dom)
    ids = [(a, int(b)) for a, b in zip(d.visit_id, d.old_request_id)]
    d["rtype"], d["party"] = ([m.get(i, "no request") for i in ids] for m in (rtype, party))
    res["redir"] = reduce(d, ["u", "to", "st"], ["rtype", "party", "host"], cols)
    # cookies
    cols, d = load("javascript_cookies")
    http = set_cookie_names(s)
    d["h"], d["name_n"] = d.host.map(lambda x: TOKEN.sub("#", x)), d.name.map(lambda x: TOKEN.sub("#", x or ""))
    d["rec"], d["cause"] = d.record_type, d.change_cause
    d["setter"] = [{(0, 0): "neither seen", (1, 0): "HTTP", (0, 1): "JavaScript", (1, 1): "both"}[(v, n) in http, (v, n) in js_set] for v, n in zip(d.visit_id, d.name)]
    d["party"] = np.where([dom("http://" + (a or "x").lstrip(".")) == dom(url.get(b)) for a, b in zip(d.host, d.visit_id)], "first", "third")
    d["httponly"], d["session"], d["samesite"] = d.is_http_only.map(str), d.is_session.map(str), d.same_site
    d["host_"] = d.host.map(lambda x: dom("http://" + (x or "x").lstrip(".")))
    res["cookie"] = reduce(d.rename(columns={"host_": "dom"}), ["h", "name_n", "rec", "cause"], ["setter", "party", "httponly", "session", "samesite", "dom"], cols)
    # navigations
    cols, d = load("navigations")
    d["u"], d["scheme"] = d.url.map(norm), d.url.map(scheme)
    d["frame"] = np.where(d.frame_id == 0, "top", np.where(d.scheme == "about", "blank/srcdoc", np.where([dom(a) == dom(url.get(b)) for a, b in zip(d.url, d.visit_id)], "same-site", "cross-site")))
    d["trans"] = d.transition_type
    res["nav"] = reduce(d, ["u", "frame"], ["scheme", "trans"], cols)
    # DNS
    cols, d = load("dns_responses")
    d["h"], d["dom"] = d.hostname.map(lambda x: TOKEN.sub("#", x or "(none)")), d.hostname.map(lambda x: dom("http://" + (x or "x")))
    d["addr"] = np.where(d.used_address.isna(), "no address", "address")
    ids = list(zip(d.visit_id, d.request_id)); d["rtype"] = [rtype.get(i, "no request") for i in ids]
    res["dns"] = reduce(d, ["h"], ["dom", "addr", "rtype"], cols)
    res["null"] = pd.concat(null, ignore_index=True)
    for t, x in res.items():
        (out / t).mkdir(parents=True, exist_ok=True)
        for c in x.columns:
            if isinstance(x[c].dtype, pd.CategoricalDtype):
                x[c] = x[c].astype(object)  # shards must agree on the type
            if x[c].dtype == object:
                known = x[c][x[c].notna()]
                x[c] = x[c].astype("str").where(x[c].notna(), None) if c in TEXT or len(known) and known.map(type).eq(str).all() else pd.to_numeric(x[c]).astype("float64")
        x["visit_id" if "visit_id" in x else "site"] = x["visit_id" if "visit_id" in x else "site"].astype("int64")
        # "null" comes last and marks the shard as done, so no file may be there half written.
        x.to_parquet(out / t / f"{path.parent.name}.partial", index=False)
        os.replace(out / t / f"{path.parent.name}.partial", out / t / f"{path.parent.name}.parquet")
    return name, path.parent.name, len(v)


def source(name):
    if "=" in name:
        return name.split("=", 1)[0], Path(name.split("=", 1)[1])
    run, arm = name.rsplit("-", 1)
    guard(run)
    conv = HERE / "conv" / name
    return name, conv if conv.is_dir() else DATA / run / "runs" / run / arm


if __name__ == "__main__":
    jobs = []
    for a in sys.argv[1:]:
        name, d = source(a)
        db = sorted(d.glob("*/crawl.sqlite"))
        assert db, d
        new = sqlite3.connect(f"file:{db[-1]}?mode=ro&immutable=1", uri=True).execute("SELECT 1 FROM pragma_table_info('javascript') WHERE name='receiver'").fetchone()
        assert not new or name.split("-")[0] in ("RL", "SL", "LL"), f"{name} records receivers: run convert_run.py first"
        jobs += [(name, p) for p in db if not (HERE / "ext" / name / "null" / f"{p.parent.name}.parquet").exists()]
    with ProcessPoolExecutor(6) as ex:
        done = {}
        for name, _, n in ex.map(shard, jobs):
            done[name] = done.get(name, 0) + n
    print(done)
