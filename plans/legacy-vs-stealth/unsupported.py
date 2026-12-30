"""Records the release failed to store, from its logs:  python unsupported.py ARM..."""
import re, sqlite3, sys
from collections import Counter
from datetime import datetime
from common import DATA, guard

TS = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3})"); when = lambda s: datetime.strptime(s, "%Y-%m-%d %H:%M:%S,%f")  # noqa: E731
END = re.compile(r"restart initiated|Terminating handler for Browser|Killing browser manager|got interrupted")
for name in sys.argv[1:]:
    run, k = name.rsplit("-", 1); guard(run); tables, why, host, browser, gap, kind = (Counter() for _ in range(6)); n = 0; bursts = Counter()
    for f in sorted((DATA / run / "runs" / run / k).glob("*/openwpm.log")):
        lines = f.read_text(errors="replace").splitlines(); ends = [when(TS.match(l).group(1)) for l in lines if END.search(l) and TS.match(l)]
        import bisect
        for i, l in enumerate(lines):
            if "Unsupported record" not in l:
                continue
            n += 1; t = when(TS.match(l).group(1)); body = lines[i:i + 8]
            sql = next((x for x in body if x.startswith("INSERT INTO")), "INSERT INTO ? "); tab = sql.split()[2]; tables[tab] += 1
            why[body[2][:70]] += 1; vals = next((x for x in body if x.startswith("[")), "")
            u = re.search(r"(?:https?|wss?)://([^/'\"?]+)", vals); host[u.group(1) if u else "-"] += 1; browser[f.parent.name] += 1
            j = bisect.bisect_left(ends, t); a = (ends[j] - t).total_seconds() if j < len(ends) else 1e9
            gap["<=2 s before the visit's browser is closed" if a <= 2 else "<=10 s" if a <= 10 else "later"] += 1
            bursts[f.parent.name, t.strftime("%H:%M")] += 1
    seen = Counter(); minus = Counter()
    for f in sorted((DATA / run / "runs" / run / k).glob("*/crawl.sqlite")):
        c = sqlite3.connect(f"file:{f}?mode=ro&immutable=1", uri=True)
        for t in ("http_requests", "http_responses", "http_redirects", "dns_responses", "javascript", "navigations", "storage_changes", "javascript_cookies"):
            try:
                a, b = c.execute(f"SELECT count(*), sum(visit_id = -1) FROM {t}").fetchone()
            except sqlite3.OperationalError:
                continue
            seen[t] += a; minus[t] += b or 0
    print(f"\n== {name}: {n} records not stored, in {len(browser)} workers and {len(bursts)} worker-minutes; largest bursts {bursts.most_common(4)}")
    print(" tables", {t: f"{c} ({100*c/(c+seen[t]):.3f} %)" for t, c in tables.most_common()}); print(" why", dict(why)); print(" before the browser closed", dict(gap)); print(" hosts", host.most_common(6)); print(" stored with visit_id -1", {t: v for t, v in minus.items() if v})
