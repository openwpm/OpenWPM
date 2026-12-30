"""Per-visit derived counts for release: one row per visit of every attempt.

    python -I export.py --strata strata.csv [--discard FROM TO] ROUND1_DIR [ROUND2_DIR] > visits.csv

Read only. Only the columns below leave the databases: no URL but the site's, no
host names, paths, addresses, headers, free error text or run information.
"""

import argparse
import csv
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import analyze  # noqa: E402

COLUMNS = [
    "round", "rank", "site", "stratum", "group", "kind", "attempt", "complete",
    "discarded", "variant", "member", "dispatch_order", "outcome", "status", "neterror",
    "seconds_into_round", "synced", "left_together", "load_ms", "load_timed_out",
    "responses", "requests", "hosts", "cookie_names", "main_status",
    "webdriver_read", "common_members",
]
CODE = re.compile(r"[A-Za-z][A-Za-z0-9_ ]{0,39}\Z")


def code(value):
    """A status or error code; anything that could be free text is left out"""
    return value if value and CODE.match(value) else ""


def rows(run_dirs, strata, keys, discard):
    for number, run_dir in enumerate(run_dirs, 1):
        jobs, members, measures = analyze.read_round(run_dir, discard)
        visits = members.merge(
            jobs[["group_id", "job", "kind", "attempt", "complete", "discarded"]], on="group_id"
        ).sort_values(["nav_start", "group_id", "slot"])
        # plain Python values, None for missing
        visits = visits.astype(object).where(visits.notna(), None).to_dict("records")
        first = min((v["nav_start"] for v in visits if v["nav_start"]), default=0)
        groups = {}
        for v in visits:
            rank, url = v["job"].split(",", 1)
            m = measures.get((v["source"], v["visit_id"])) or analyze.empty_visit()
            # both of our variants name members alike
            naming = keys.get("stealth" if v["variant"] == analyze.VISIBLE else v["variant"])
            yield {
                "round": number, "rank": int(rank), "site": url, "stratum": strata[url][0],
                "group": f"{number}-{groups.setdefault(v['group_id'], len(groups))}",
                "kind": v["kind"], "attempt": v["attempt"], "complete": v["complete"],
                "discarded": int(v["discarded"]),
                "variant": v["variant"], "member": v["slot"] % 4,
                "dispatch_order": v["dispatch_order"], "outcome": code(v["outcome"]),
                "status": code(v["status"]),
                "neterror": code(v["error"]) if v["status"] == "neterror" else "",
                "seconds_into_round": round(v["nav_start"] - first, 1) if v["nav_start"] else "",
                "synced": v["synced"], "left_together": v["left_together"],
                "load_ms": v["load_ms"], "load_timed_out": v["load_timed_out"],
                "responses": m["responses"], "requests": sum(m["types"].values()),
                "hosts": len(m["hosts"]), "cookie_names": len(m["cookies"]),
                "main_status": analyze.status_class(m),
                "webdriver_read": "+".join(sorted(m["reads"] & {"true", "false"})),
                "common_members": len({naming[s] for s in m["symbols"] if s in naming})
                if naming else "",
            }


def export(run_dirs, strata, properties, out, discard=()):
    writer = csv.DictWriter(out, COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows(run_dirs, strata, analyze.member_keys(properties), discard))


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("runs", nargs="+", help="round 1 first; reruns of a round: DIR,REDO_DIR")
    parser.add_argument("--discard", nargs=2, type=float, action="append", default=[],
                        metavar=("FROM", "TO"), help="health-check failure window, epoch seconds")
    parser.add_argument("--strata", required=True, type=Path)
    parser.add_argument("--properties", type=Path, default=Path(__file__).with_name("properties.tsv"))
    args = parser.parse_args()
    export(args.runs, analyze.read_strata(args.strata), args.properties, sys.stdout, args.discard)


if __name__ == "__main__":
    main()
