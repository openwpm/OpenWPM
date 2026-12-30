"""Stops unless the arms hold the builds the analysis takes them for:  python arms.py ARM=release|next|migrated ...

migrated: the build next, with settings translated from the old default instead of its own default."""
import json, sqlite3, sys
from common import DATA, guard

COMMIT = {"release": "f5517be977f8", "next": "7c97e51053ee", "migrated": "7c97e51053ee"}

for a in sys.argv[1:]:
    name, want = a.split("="); run, k = name.rsplit("-", 1); guard(run)
    base = DATA / run / "runs" / run; launch = json.loads((base / "launch.json").read_text()); got = launch["arms"][k]
    bad = set()
    for p in sorted((base / k).glob("*/crawl.sqlite")):
        d = sqlite3.connect(f"file:{p}?mode=ro&immutable=1", uri=True); t = {r[0] for r in d.execute("SELECT name FROM sqlite_master")}
        if t and ("storage_changes" in t) != (want != "release"):
            bad.add(p.parent.name)
        for b, in d.execute("SELECT browser_params FROM crawl") if t and want != "release" else ():
            b = json.loads(b); own = b["stealth_js_instrument_settings"]
            hooks = {e["object"] for e in own or () if "HTMLCanvasElement" in e["logSettings"].get("receiverInterfaces", e.get("receiverInterfaces", ()))}
            if not (b["storage_instrument"] and b["stealth_js_instrument"]) or (not {"EventTarget", "Node", "Element", "HTMLElement"} <= hooks if want == "migrated" else own is not None):
                bad.add(p.parent.name + " settings")
    commit = launch["builds"][k]["commit"]
    print(name, got, launch["builds"][k]["commit"][:8], "schema or settings differ in " + str(sorted(bad)) if bad else "schema and settings as expected")
    if (not got.startswith("next") if want == "migrated" else got != want) or bad or not commit.startswith(COMMIT[want]):
        sys.exit(f"{name} is not {want}")
