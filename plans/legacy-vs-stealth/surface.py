"""What v0.39.0 records at all: (symbol, operation) in RL-10k-A or RR-1k. Frozen in surface.json."""
import json
from common import HERE
from load import table
pairs = set()
for n in ("RL-10k-A", "RR-1k-A", "RR-1k-B"):
    d = table(n, "js", ["sym", "op"]).drop_duplicates(); pairs |= set(zip(d.sym, d.op))
json.dump({"pairs": sorted(pairs), "methods": sorted({s for s, o in pairs if o == "call"})}, open(HERE / "surface.json", "w"), indent=0)
print(len(pairs))
