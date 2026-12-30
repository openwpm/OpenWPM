"""Draws the sites and writes the job lists. Seeded; run once before registration.

    python -I sample.py INDEX.pkl DETECTOR_CSV EARLIER_DIR OUT_DIR --tier full

INDEX.pkl: per recorder of the earlier crawl "ok" (sites with a completed visit) and
"answered" (sites whose main document came with a status below 400).
EARLIER_DIR: queue files of the earlier 1,000-site comparison.
Writes strata.csv and one jobs file per round ("rank,url<TAB>kind"). Tiers take
prefixes of the same random orders, so a smaller tier is a subset.
"""

import argparse
import csv
import pickle
import random
from pathlib import Path

# detector, nomatch, refused, control sites, part B sites, rounds
TIERS = {
    "full": (1500, 300, 200, 400, 500, 2),
    "reduced": (1500, 0, 200, 300, 300, 2),
    "minimum": (1500, 0, 200, 400, 300, 1),
}
CONTROLS = ["aa:stealth", "aa:stealth-webdriver"]
GAP = 20  # no site twice among this many neighbouring jobs, so never two at once

parser = argparse.ArgumentParser()
parser.add_argument("index", type=Path)
parser.add_argument("detectors", type=Path)
parser.add_argument("earlier", type=Path)
parser.add_argument("out", type=Path)
parser.add_argument("--tier", choices=TIERS, required=True)
args = parser.parse_args()
n_detector, n_nomatch, n_refused, n_control, n_b, rounds = TIERS[args.tier]

with args.index.open("rb") as f:
    index = pickle.load(f)
ok = index["legacy"]["ok"] | index["stealth"]["ok"]
answered = index["legacy"]["answered"] | index["stealth"]["answered"]
rank = {url: r for v in ("legacy", "stealth") for url, r in index[v]["sites"].items()}
detector = {row[1] for row in csv.reader(args.detectors.open())}
earlier = {row[1] for path in args.earlier.glob("queue_*.txt") for row in csv.reader(path.open())}
pools = {
    "detector": sorted(ok & answered & detector),
    "nomatch": sorted((ok & answered) - detector),
    "refused": sorted(ok - answered),  # every main document was an error status
}
rng = random.Random(20261231)
order = {name: rng.sample(pool, len(pool)) for name, pool in pools.items()}
chosen = {
    "detector": order["detector"][:n_detector],
    "nomatch": order["nomatch"][:n_nomatch],
    "refused": order["refused"][:n_refused],
}
sites = [(url, name) for name, urls in chosen.items() for url in urls]
extra = [(url, kind) for url in chosen["detector"][:n_control] for kind in CONTROLS]
# no site is in two of control, recorder part and refused stratum
once = [(url, "B") for url in chosen["detector"][n_control : n_control + n_b]]

first = [(url, "A") for url, _ in sites] + extra + once
random.Random(1).shuffle(first)


def too_close(jobs):
    """Position of a job whose site is also among the GAP - 1 jobs before it, in
    round 1 or in the later rounds, which leave out the part B jobs"""
    for view in (range(len(jobs)), [i for i, (_, k) in enumerate(jobs) if k != "B"]):
        last = {}
        for place, i in enumerate(view):
            url = jobs[i][0]
            if url in last and place - last[url] < GAP:
                return i
            last[url] = place
    return None


mover = random.Random(2)
while (i := too_close(first)) is not None:
    j = mover.randrange(len(first))
    first[i], first[j] = first[j], first[i]
args.out.mkdir(parents=True, exist_ok=True)
(args.out / "strata.csv").write_text(
    "".join(f"{int(rank[u])},{u},{s},{int(u in earlier)}\n" for u, s in sites)
)
for number in range(rounds):
    # the same order in every round keeps the time between two visits of a site even
    jobs = [(u, k) for u, k in first if number == 0 or k == "A" or k in CONTROLS]
    (args.out / f"jobs-round{number + 1}.tsv").write_text(
        "".join(f"{int(rank[u])},{u}\t{k}\n" for u, k in jobs)
    )
    print(f"round {number + 1}: {len(jobs)} groups")
print({name: (len(pool), len(chosen[name])) for name, pool in pools.items()})
jobs_per_site = {}
for url, kind in first:
    times = 1 if kind == "B" else rounds
    jobs_per_site[url] = jobs_per_site.get(url, 0) + times
print("most visits to one site, repeats aside:", 4 * max(jobs_per_site.values()))
print({name: sum(u in earlier for u in urls) for name, urls in chosen.items()}, "in the earlier comparison")
