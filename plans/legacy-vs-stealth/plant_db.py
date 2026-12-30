"""Copy an arm's databases with four planted regressions, to test the whole pipeline.

    python plant_db.py RUN ARM OUTDIR
"""
import sqlite3, sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from common import DATA, HERE, guard

PLANTS = ["DELETE FROM javascript WHERE symbol='HTMLCanvasElement.toDataURL' AND operation='call'",
          "DELETE FROM http_requests WHERE resource_type='font'",
          "UPDATE javascript SET func_name=NULL WHERE abs(random()) % 20 = 0",
          "UPDATE http_responses SET response_status_text='' WHERE abs(random()) % 50 = 0",
          "DELETE FROM javascript_cookies WHERE is_http_only=1 AND abs(random()) % 10 = 0",
          "DELETE FROM http_requests WHERE abs(random()) % 100 = 0"]


def one(job):
    s, o = job
    o.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{s}?mode=ro&immutable=1", uri=True)
    if o.exists():
        return 0
    dst = sqlite3.connect(o); src.backup(dst)
    if not dst.execute("SELECT 1 FROM sqlite_master WHERE name='javascript'").fetchone():
        return 0
    n = [dst.execute(p).rowcount for p in PLANTS]; dst.commit(); dst.close()
    return n


if __name__ == "__main__":
    run, arm, out = sys.argv[1:4]; guard(run)
    jobs = [(p, HERE / "conv" / out / p.parent.name / "crawl.sqlite") for p in sorted((DATA / run / "runs" / run / arm).glob("*/crawl.sqlite"))]
    with ProcessPoolExecutor(4) as ex:
        r = [x for x in ex.map(one, jobs) if x]
    for p, *n in zip(PLANTS, *r):
        print(sum(n), p)
