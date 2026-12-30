"""Convert every shard of one arm:  python convert_run.py RUN ARM"""
import sys, sqlite3
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from common import DATA, HERE, guard
from convert import convert


def one(job):
    s, o = job
    d = sqlite3.connect(f"file:{s}?mode=ro&immutable=1", uri=True)
    if not d.execute("SELECT 1 FROM sqlite_master WHERE name='dns_responses'").fetchone():
        return s, None
    if o.exists():
        return s, "exists"
    o.parent.mkdir(parents=True, exist_ok=True)
    return s, convert(s, o)


if __name__ == "__main__":
    run, arm = sys.argv[1:3]
    guard(run)
    shards = sorted((DATA / run / "runs" / run / arm).glob("*/crawl.sqlite"))
    assert shards
    with ProcessPoolExecutor(6) as ex:
        for s, r in ex.map(one, [(s, HERE / "conv" / f"{run}-{arm}" / s.parent.name / "crawl.sqlite") for s in shards]):
            print(s.parent.name, r, flush=True)
