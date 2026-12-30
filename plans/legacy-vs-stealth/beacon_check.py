"""How well do requests replace recorded sendBeacon calls? Judged on release crawls, which have both."""
import glob, json, sqlite3, sys, collections
from urllib.parse import urljoin, urlsplit
from common import DATA, guard
from convert import derive_beacons
import datetime as dt

def norm(u):
    s = urlsplit(u); return (s.hostname, s.path or "/", s.query)
ts = lambda x: dt.datetime.fromisoformat(x.replace("Z", "+00:00")).timestamp()
for run, arm in [a.split(":") for a in sys.argv[1:]]:
    guard(run); C = collections.Counter(); lag = []; why = collections.Counter()
    for p in sorted(glob.glob(str(DATA / run / "runs" / run / arm / "*/crawl.sqlite"))):
        d = sqlite3.connect(f"file:{p}?mode=ro&immutable=1", uri=True)
        ok = {r[0] for r in d.execute("SELECT visit_id FROM crawl_history WHERE command='GetCommand' AND command_status='ok'")}
        calls = collections.defaultdict(list)
        for v, a, t, doc, frame in d.execute("SELECT visit_id, arguments, time_stamp, document_url, frame_id FROM javascript WHERE symbol='window.navigator.sendBeacon' AND operation='call'"):
            if v in ok:
                a = json.loads(a) if a else [""]
                try: k = norm(urljoin(doc or "", str(a[0])))
                except ValueError: k = ("bad", str(a[0]), "")
                calls[v, k].append((ts(t), a[1:], frame))
        req = collections.defaultdict(list)
        for r in derive_beacons(d, "main"):
            if r[3] in ok:
                a = json.loads(r[14]); req[r[3], norm(a[0])].append((ts(r[15]), a[1:], r[8]))
        for k in calls.keys() | req.keys():
            c, q = sorted(calls.get(k, []), key=lambda x: x[0]), sorted(req.get(k, []), key=lambda x: x[0]); n = min(len(c), len(q))
            C["calls"] += len(c); C["requests"] += len(q); C["matched"] += n
            for x, y in zip(c, q):
                lag.append(y[0] - x[0]); C["frame differs"] += x[2] != y[2]
                if x[1] and isinstance(x[1][0], str) and x[1][0] not in ("{}", "null") : C["string body"] += 1; C["string body equal"] += y[1] == x[1]
                else: C["opaque body in legacy"] += 1; C["opaque, body now readable"] += bool(y[1])
        sc = lambda s: {(v) for v, _ in s}
        C["sites with calls"] += len(sc(calls)); C["sites with calls, no request"] += len(sc(calls) - sc(req)); C["sites with requests only"] += len(sc(req) - sc(calls))
    lag.sort(); print(run, arm, dict(C)); print("  recall %.3f precision %.3f request-call s: 5%% %.2f 50%% %.2f 95%% %.2f" % (C["matched"]/C["calls"], C["matched"]/C["requests"], *(lag[int(len(lag)*q)] for q in (.05,.5,.95))))
