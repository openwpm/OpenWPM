"""Outcomes, tests, checks and verdicts of the lockstep crawl (PLAN.md). Frozen with it.

    python -I analyze.py --strata strata.csv [--discard FROM TO] ROUND1_DIR [ROUND2_DIR] > results.json

A round directory holds crawl-data.sqlite and lockstep.sqlite. Read only.
strata.csv: "rank,url,stratum,earlier" lines; stratum "detector", "nomatch" or
"refused"; earlier 1 if the site was in the earlier 1,000-site comparison.
"""

import argparse
import csv
import json
import math
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np
import pandas as pd

HIDDEN, VISIBLE = "stealth", "stealth-webdriver"
HIDES = {"legacy": False, "wpmhide": True, HIDDEN: True, VISIBLE: False}
RECORDER_COLUMN = {"legacy": "legacy", "wpmhide": "wpmhide", "stealth": "ours"}
MARGIN = float(np.log2(1.03))
CLIP = 2.0  # log2 units: one group counts for at most a factor of 4
ALPHA = 0.05
FLOOR_DIFFERENCE = 750  # detector sites
FLOOR_EQUIVALENCE = 1200
WRONG_VALUE_LIMIT = 0.01
REFUSAL_TOLERANCE = 0.01  # share of visits
DRAWS = 20_000
SEED = 20261231
# which two of the four members of a 2+2 group are of one kind, first the true labels
SPLITS = [((0, 1), (2, 3)), ((0, 2), (1, 3)), ((0, 3), (1, 2))]


# ---- statistics ----------------------------------------------------------


def signflip_p(d, rng, draws):
    """Two-sided p for mean 0, flipping the sign of whole sites"""
    d = np.asarray(d, np.float32)
    observed = abs(float(d.sum()))
    at_least = 0
    for start in range(0, draws, 1000):
        size = min(1000, draws - start)
        signs = rng.integers(0, 2, (size, len(d)), dtype=np.int8) * 2 - 1
        sums = signs.astype(np.float32) @ d
        at_least += int((np.abs(sums) >= observed * (1 - 1e-6) - 1e-9).sum())
    return (at_least + 1) / (draws + 1)


def interval(d, rng, draws):
    """Percentile bootstrap over sites: the 95 % and the 90 % interval of the mean"""
    chunks = []
    for start in range(0, draws, 1000):
        size = min(1000, draws - start)
        chunks.append(d[rng.integers(0, len(d), (size, len(d)))].mean(axis=1))
    means = np.concatenate(chunks)
    return (
        [float(x) for x in np.quantile(means, [0.025, 0.975])],
        [float(x) for x in np.quantile(means, [0.05, 0.95])],
    )


def estimate(d, draws=DRAWS):
    """Mean and bootstrap intervals, no test. d: one number per site, NaN ignored"""
    d = np.asarray(d, float)
    d = d[~np.isnan(d)]
    if len(d) < 2:
        return {"n": len(d)}
    rng = np.random.default_rng(SEED)
    ci95, ci90 = interval(d, rng, draws)
    return {
        "n": len(d),
        "mean": float(d.mean()),
        "sd": float(d.std(ddof=1)),
        "ci95": ci95,
        "ci90": ci90,
    }


def test(d, draws=DRAWS):
    d = np.asarray(d, float)
    d = d[~np.isnan(d)]
    result = estimate(d, draws)
    if "mean" in result:
        result["p"] = signflip_p(d, np.random.default_rng(SEED), draws)
    return result


def site_means(x):
    """Mean over the rounds (axis 1) that exist"""
    filled = ~np.isnan(x)
    n = filled.sum(axis=1)
    with np.errstate(invalid="ignore"):
        return np.where(n > 0, np.where(filled, x, 0).sum(axis=1) / np.maximum(n, 1), np.nan)


def relabel_test(excess, draws=DRAWS):
    """excess [sites, rounds, 3]: the host-set excess under each split of a group,
    the true labels first. One-sided: the true labels against relabelling inside
    every group, independently."""
    keep = ~np.isnan(excess[:, :, 0]).all(axis=1)
    excess = excess[keep]
    if len(excess) < 2:
        return {"n": len(excess)}
    values = site_means(excess[:, :, 0])
    rng = np.random.default_rng(SEED)
    ci95, ci90 = interval(values, rng, draws)
    present = ~np.isnan(excess[:, :, 0])
    weight = present / present.sum(axis=1, keepdims=True) / len(excess)
    groups = excess[present]  # [groups, 3]
    weight = weight[present]
    observed = float((groups[:, 0] * weight).sum())
    at_least = 0
    for start in range(0, draws, 500):
        size = min(500, draws - start)
        pick = rng.integers(0, 3, (size, len(groups)))
        drawn = groups[np.arange(len(groups)), pick] @ weight
        at_least += int((drawn >= observed - 1e-12).sum())
    return {
        "n": len(values),
        "mean": float(values.mean()),
        "ci95": ci95,
        "ci90": ci90,
        "p": (at_least + 1) / (draws + 1),
    }


def holm(results, size):
    """Adds p_holm; `size` is the planned size of the family, also if an outcome is missing"""
    ranked = sorted((r for r in results.values() if "p" in r), key=lambda r: r["p"])
    running = 0.0
    for i, r in enumerate(ranked):
        running = max(running, min(1.0, r["p"] * (size - i)))
        r["p_holm"] = running
    return results


def phi(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def achieved_power(result):
    """From the observed spread: for a difference of the size of the margin
    (alpha 0.025, the stricter Holm step) and for equivalence at a true 0"""
    if "sd" not in result or result["sd"] == 0:
        return None
    ratio = MARGIN * math.sqrt(result["n"]) / result["sd"]
    return {
        "difference_at_margin": phi(ratio - 2.2414),
        "equivalence_at_zero": max(0.0, 2 * phi(ratio - 1.6449) - 1),
    }


# ---- the parts of the decision that work on arrays ------------------------
# y: log2(1 + responses), [sites, rounds, 4], NaN where there is no group.
# In a 2+2 group the columns are hidden, hidden, visible, visible.


def difference(y, clip=CLIP):
    """Hidden minus visible within each group, per site"""
    d = y[:, :, :2].mean(axis=2) - y[:, :, 2:].mean(axis=2)
    if clip:
        d = np.clip(d, -clip, clip)
    return site_means(d)


def shown(result, tolerance):
    return "p" in result and (result["ci95"][0] > 0 or result["ci95"][1] < 0) and abs(result["mean"]) > tolerance


def interference(mixed, all_hidden, all_visible, draws, refused=None):
    """Does it matter for a browser which others visit with it? Compares group
    means of one site and round; positive: more in the mixed group."""
    pairs = {
        "hidden, mixed minus all-hidden": mixed[:, :, :2].mean(axis=2) - all_hidden.mean(axis=2),
        "visible, mixed minus all-visible": mixed[:, :, 2:].mean(axis=2) - all_visible.mean(axis=2),
    }
    first, second = pairs.values()
    pairs["mixed difference minus all-same difference"] = first - second
    results = {name: test(site_means(np.clip(x, -CLIP, CLIP)), draws) for name, x in pairs.items()}
    tolerance = dict.fromkeys(results, MARGIN)
    if refused:
        # a few sites that block the address move this share more than the mean above
        m, h, v = refused
        for name, x in (
            ("refused: hidden, mixed minus all-hidden", m[:, :, :2].mean(axis=2) - h.mean(axis=2)),
            ("refused: visible, mixed minus all-visible", m[:, :, 2:].mean(axis=2) - v.mean(axis=2)),
        ):
            results[name] = test(site_means(x), draws)
            tolerance[name] = REFUSAL_TOLERANCE
    if any("p" not in r for r in results.values()):
        status = "not measured"
    elif any(shown(r, tolerance[name]) for name, r in results.items()):
        status = "shown"
    elif all(-tolerance[n] < r["ci90"][0] and r["ci90"][1] < tolerance[n] for n, r in results.items()):
        status = "ruled out beyond the margin"
    else:
        status = "not ruled out"
    return {"status": status, "contrasts": results}


def all_same(all_hidden, all_visible, draws, clip=CLIP):
    """All-hidden minus all-visible groups of a site and round. No visit shares a
    group with the other variant, but the two are not simultaneous."""
    d = all_hidden.mean(axis=2) - all_visible.mean(axis=2)
    if clip:
        d = np.clip(d, -clip, clip)
    return test(site_means(d), draws)


def primaries(y, excess, draws):
    a = relabel_test(excess, draws)
    b = test(difference(y), draws)
    holm({"a": a, "b": b}, 2)
    return a, b


def verdicts(a, b, b_without_failed, b_unclipped, invalid, interference_status):
    """The two headline statements and the joint one"""
    out = {}
    unreliable = interference_status in ("shown", "not measured")
    if invalid or unreliable:
        word = "invalid" if invalid else "unreliable"
        return {"hosts": word, "responses": word, "overall": word}
    enough_for_difference = b["n"] >= FLOOR_DIFFERENCE
    if a["p_holm"] < ALPHA:
        out["hosts"] = "host sets differ more between than within variants"
    else:
        out["hosts"] = "not shown" if enough_for_difference else "not shown (underpowered)"
    inside = all(
        "ci90" in r and -MARGIN < r["ci90"][0] and r["ci90"][1] < MARGIN
        for r in (b, b_without_failed)
    )
    equivalent = inside and b["n"] >= FLOOR_EQUIVALENCE
    if b["p_holm"] < ALPHA:
        out["responses"] = "different, below the margin" if equivalent else "different"
    elif equivalent:
        out["responses"] = "mean count equivalent within 3 %"
    elif not enough_for_difference:
        out["responses"] = "inconclusive (underpowered)"
    elif inside:
        out["responses"] = "inconclusive (too few sites for equivalence)"
    else:
        out["responses"] = "inconclusive"
    if (b["p"] < ALPHA) != (b_unclipped["p"] < ALPHA):
        out["responses"] += "; depends on the cut at a factor of 4"
    null = a["p_holm"] >= ALPHA and out["responses"] == "mean count equivalent within 3 %"
    if not null:
        out["overall"] = "see the two statements"
    elif interference_status == "ruled out beyond the margin":
        out["overall"] = f"no change found; host-set excess at most {a['ci95'][1]:.3f}"
    else:
        out["overall"] = "no change shown, interference not ruled out"
    return out


def one_vendor(full, without):
    """True if the mean without the sites of one host is under half the full mean,
    or has the other sign"""
    return any(x is not None and x / full < 0.5 for x in without)


# ---- reading the databases -------------------------------------------------


def host(url):
    try:
        return (urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return ""


def cookie_names(headers):
    for name, value in json.loads(headers or "[]"):
        if name.lower() == "set-cookie":
            for cookie in value.split("\n"):
                key = cookie.split("=", 1)[0].strip()
                if key:
                    yield key


def member_keys(path):
    """For each recorder: (symbol, operation) -> member of the common set.
    Members are named by our symbol, the coarsest naming of the three."""
    rows = list(csv.DictReader(Path(path).open(), delimiter="\t"))
    common = [
        r for r in rows
        if r["operation"] != "set" and "-" not in (r[c] for c in RECORDER_COLUMN.values())
    ]
    return {
        variant: {(r[col], r["operation"]): f"{r['ours']} {r['operation']}" for r in common}
        for variant, col in RECORDER_COLUMN.items()
    }


def empty_visit():
    return {"responses": 0, "hosts": set(), "cookies": set(), "status": {}, "main": [],
            "types": {}, "symbols": set(), "reads": set(), "readers": set(), "records": False}


def visit_measures(run_dir):
    db = sqlite3.connect(f"file:{Path(run_dir) / 'crawl-data.sqlite'}?mode=ro", uri=True)
    visits = {}

    def visit(vid):
        if vid not in visits:
            visits[vid] = empty_visit()
        return visits[vid]

    for vid, rid, url, kind in db.execute(
        "SELECT visit_id, request_id, url, resource_type FROM http_requests ORDER BY id"
    ):
        v = visit(vid)
        v["hosts"].add(host(url))
        v["types"][kind] = v["types"].get(kind, 0) + 1
        if kind == "main_frame":
            v["main"].append(rid)
    for vid, rid, url, status, headers in db.execute(
        "SELECT visit_id, request_id, url, response_status, headers FROM http_responses ORDER BY id"
    ):
        v = visit(vid)
        v["responses"] += 1
        v["status"][rid] = status
        v["cookies"].update((host(url), name) for name in cookie_names(headers))
    for vid, symbol, operation in db.execute(
        "SELECT DISTINCT visit_id, symbol, operation FROM javascript"
    ):
        v = visit(vid)
        v["records"] = True
        v["symbols"].add((symbol, operation))
    for vid, value, script in db.execute(
        "SELECT visit_id, value, script_url FROM javascript "
        "WHERE operation = 'get' AND lower(symbol) LIKE '%navigator.webdriver'"
    ):
        v = visit(vid)
        v["reads"].add(str(value).lower())
        v["readers"].add(host(script))
    db.close()
    return visits


def status_class(v):
    if not v["main"]:
        return "none"
    status = v["status"].get(v["main"][-1])
    return "none" if status is None else f"{status // 100}xx"


def read_round(directories, discard=()):
    """Groups, members and measures of one round, which is one data directory and
    those in which discarded jobs were run again ("dir,redo_dir"). A group is
    discarded if it started in one of the windows (from, to; epoch seconds)."""
    groups, members, measures = [], [], {}
    for i, directory in enumerate(str(directories).split(",")):
        db = sqlite3.connect(f"file:{Path(directory) / 'lockstep.sqlite'}?mode=ro", uri=True)
        g = pd.read_sql_query("SELECT * FROM lockstep_groups", db)
        m = pd.read_sql_query("SELECT * FROM lockstep_visits", db)
        db.close()
        for frame in (g, m):
            frame["group_id"] = f"{i}/" + frame.group_id.astype(str)
        groups.append(g)
        members.append(m.assign(source=i))
        measures.update({(i, visit): v for visit, v in visit_measures(directory).items()})
    groups = pd.concat(groups, ignore_index=True)
    members = pd.concat(members, ignore_index=True)
    started = members.groupby("group_id").nav_start.min()
    start = groups.group_id.map(started)
    groups["discarded"] = False
    for first, last in discard:
        groups["discarded"] |= start.between(first, last)
    return groups, members, measures


def load(run_dirs, strata, discard=()):
    """The members of the first attempt, per round, job and kind, that has no
    failure of ours. One row per visit; and counts for the exclusion table."""
    rows, counts = [], []
    for number, run_dir in enumerate(run_dirs):
        groups, members, measures = read_round(run_dir, discard)
        members["bad"] = (
            (members.outcome == "ours") | (members.synced != 1) | (members.left_together != 1)
        )
        bad = set(members[members.bad].group_id)
        good = groups[(groups.complete == 1) & ~groups.group_id.isin(bad) & ~groups.discarded]
        started = members.groupby("group_id").nav_start.min().rename("started")
        good = good.join(started, on="group_id").sort_values(["attempt", "started"])
        good = good.drop_duplicates(["job", "kind"])
        tried = groups.drop_duplicates(["job", "kind"])
        ours = members[members.outcome == "ours"]
        in_a = ours.group_id.isin(groups[groups.kind == "A"].group_id)
        counts.append({
            "round": number,
            "groups_tried": tried.kind.value_counts().to_dict(),
            "groups_usable": good.kind.value_counts().to_dict(),
            "attempts": int((groups.reason != "interrupted").sum()),
            "groups_discarded": int(groups.discarded.sum()),
            "visits_by_variant": members.variant.value_counts().to_dict(),
            "our_failures_by_variant": ours.variant.value_counts().to_dict(),
            "our_failures_by_variant_in_A": ours[in_a].variant.value_counts().to_dict(),
            "site_failures_by_variant": members[members.outcome == "site"].variant.value_counts().to_dict(),
        })
        usable = members.merge(good[["group_id", "job", "kind", "started"]], on="group_id")
        for m in usable.sort_values(["group_id", "slot"]).itertuples():
            url = m.job.split(",", 1)[1]
            v = measures.get((m.source, m.visit_id)) or empty_visit()
            # "site" is also a page that hung or closed its window after loading
            site_failed = m.outcome == "site"
            no_connection = site_failed and m.status == "neterror"
            status = "failed" if no_connection else status_class(v)
            stratum, earlier = strata[url]
            rows.append({
                "round": number, "site": url, "stratum": stratum, "earlier": earlier,
                "kind": m.kind, "variant": m.variant, "slot": m.slot % 4, "group": f"{number}:{m.group_id}",
                "order": m.dispatch_order, "started": m.started,
                "responses": np.log2(1 + v["responses"]),
                "hosts": np.log2(1 + len(v["hosts"])),
                "cookies": np.log2(1 + len(v["cookies"])),
                "refused": float(status in ("failed", "none", "4xx", "5xx")),
                "status": status, "site_failed": site_failed,
                "timed_out": bool(m.load_timed_out == 1),
                "host_set": frozenset(v["hosts"]), "symbols": v["symbols"],
                "reads": v["reads"], "readers": v["readers"] - {host(url), ""},
                "records": v["records"], "types": v["types"],
            })
    return pd.DataFrame(rows), counts


# ---- from rows to arrays ---------------------------------------------------


def jaccard_distance(a, b):
    return 1 - len(a & b) / len(a | b) if a | b else 0.0


def split_excess(sets):
    """For the three 2+2 splits of four host sets: mean distance across the two
    halves minus mean distance within them"""
    dist = {(i, j): jaccard_distance(sets[i], sets[j]) for i in range(4) for j in range(i + 1, 4)}
    total = sum(dist.values())
    out = []
    for first, second in SPLITS:
        within = dist[first] + dist[second]
        out.append((total - within) / 4 - within / 2)
    return out


def arrays(visits, kind, sites, rounds, column="responses"):
    """y [sites, rounds, 4] and, for 2+2 groups, excess [sites, rounds, 3]. A group
    in which all four visits failed is kept: an all-same group of the same site may
    not have failed, which is what interference looks like."""
    y = np.full((len(sites), rounds, 4), np.nan)
    excess = np.full((len(sites), rounds, 3), np.nan)
    index = {s: i for i, s in enumerate(sites)}
    chosen = visits[(visits.kind == kind) & visits.site.isin(index)]
    for _, g in chosen.groupby("group"):
        if len(g) != 4:
            continue
        if kind == "A":  # hidden first; members of one variant keep their order
            g = g.assign(rank=(g.variant == VISIBLE)).sort_values(["rank", "slot"])
            assert list(g.variant) == [HIDDEN, HIDDEN, VISIBLE, VISIBLE]
        else:
            g = g.sort_values("slot")
        s, r = index[g.site.iloc[0]], g["round"].iloc[0]
        y[s, r] = g[column]
        if kind == "A":
            excess[s, r] = split_excess(list(g.host_set))
    return y, excess


def paired(visits, kind, a, b, column, sites, clip=CLIP):
    """Per site: mean over its groups of (mean of a) - (mean of b)"""
    v = visits[(visits.kind == kind) & visits.site.isin(sites) & visits.variant.isin([a, b])]
    if v.empty:
        return pd.Series(dtype=float)
    wide = v.pivot_table(index=["site", "group"], columns="variant", values=column, aggfunc="mean")
    if a not in wide or b not in wide:
        return pd.Series(dtype=float)
    d = (wide[a] - wide[b]).dropna()
    if clip:
        d = d.clip(-clip, clip)
    return d.groupby("site").mean()


def members_difference(visits, a, b, keys, sites):
    v = visits[(visits.kind == "B") & visits.variant.isin([a, b])].copy()
    v["n"] = [
        np.log2(1 + len({keys[var][s] for s in symbols if s in keys[var]}))
        for symbols, var in zip(v.symbols, v.variant)
    ]
    return paired(v, "B", a, b, "n", sites)


def manipulation_check(visits):
    """Share of the visits with a read of navigator.webdriver that saw a wrong value"""
    out = {}
    for variant, hides in HIDES.items():
        v = visits[visits.variant == variant]
        reading = [r for r in v.reads if r]
        wrong = sum(r != {"false" if hides else "true"} for r in reading)
        share = wrong / len(reading) if reading else None
        out[variant] = {
            "visits_with_read": len(reading),
            "share_wrong": share,
            "valid": share is not None and share <= WRONG_VALUE_LIMIT,
        }
    return out


def failure_asymmetry(visits, sites, draws):
    """Do the two variants fail or get refused differently? Planned caveat if the
    failures differ (p < 0.05) or by more than 1 point."""
    v = visits.assign(failed=visits.site_failed.astype(float))
    r = test(paired(v, "A", HIDDEN, VISIBLE, "failed", sites, None).to_numpy(), draws)
    r["caveat"] = bool("p" in r and (r["p"] < ALPHA or abs(r["mean"]) > 0.01))
    return r


def analyze(run_dirs, strata, properties, draws=DRAWS, discard=()):
    visits, counts = load(run_dirs, strata, discard)
    rounds = len(run_dirs)
    keys = member_keys(properties)
    stratum_sites = {
        s: sorted(visits[(visits.stratum == s) & (visits.kind == "A")].site.unique())
        for s in ("detector", "nomatch", "refused")
    }
    detector = stratum_sites["detector"]
    y, excess = arrays(visits, "A", detector, rounds)
    all_hidden = arrays(visits, f"aa:{HIDDEN}", detector, rounds)[0]
    all_visible = arrays(visits, f"aa:{VISIBLE}", detector, rounds)[0]

    a, b = primaries(y, excess, draws)
    if "p" not in a or "p" not in b:
        return {"error": "no usable detector groups", "exclusions": counts}

    keep = visits[~visits.groupby("group").site_failed.transform("any")]
    b_without_failed = test(difference(arrays(keep, "A", detector, rounds)[0]), draws)
    b_unclipped = test(difference(y, None), draws)

    checks = {
        "manipulation": manipulation_check(visits),
        "interference": interference(
            y, all_hidden, all_visible, draws,
            [arrays(visits, kind, detector, rounds, "refused")[0]
             for kind in ("A", f"aa:{HIDDEN}", f"aa:{VISIBLE}")],
        ),
        "failures hidden minus visible": failure_asymmetry(visits, detector, draws),
        "noise sd, hidden against hidden in one group": float(
            np.nanstd(np.clip(y[:, :, 0] - y[:, :, 1], -CLIP, CLIP))
        ),
    }
    # secondary; the estimate to discuss if interference is shown
    refusals = [arrays(visits, f"aa:{v}", detector, rounds, "refused")[0] for v in (HIDDEN, VISIBLE)]
    all_same_report = {
        "responses": all_same(all_hidden, all_visible, draws),
        "refused or failed": all_same(*refusals, draws, clip=None),
    }
    # Part B runs no all-visible or all-hidden recorder, so only A's variants decide
    invalid = not all(checks["manipulation"][v]["valid"] for v in (HIDDEN, VISIBLE))

    def on(kind, first, second, column, sites, clip=CLIP):
        return test(paired(visits, kind, first, second, column, sites, clip).to_numpy(), draws)

    reading = [
        s for s, g in visits[visits.kind == "A"].groupby("site")
        if s in detector and any(g.reads)
    ]
    family_w = holm({
        "S1 cookie names": on("A", HIDDEN, VISIBLE, "cookies", detector),
        "S2 refused or failed": on("A", HIDDEN, VISIBLE, "refused", detector, None),
        "S3 responses, sites with a recorded read": on("A", HIDDEN, VISIBLE, "responses", reading),
        "S4 responses, no text match": on("A", HIDDEN, VISIBLE, "responses", stratum_sites["nomatch"]),
    }, 4)

    # part B is descriptive: intervals, no tests
    pairs = [("stealth", "wpmhide"), ("stealth", "legacy"), ("wpmhide", "legacy")]
    with_records = visits[~((visits.kind == "B") & ~visits.records)]
    part_b, members_recording_only = {}, {}
    valid = {v: checks["manipulation"][v]["valid"] for v in HIDES}
    for i, (first, second) in enumerate(pairs):
        flags = {
            "confounded with webdriver": "legacy" in (first, second),
            "invalid": not (valid[first] and valid[second]),
        }
        d = paired(visits, "B", first, second, "responses", detector)
        part_b[f"R{i + 1} responses {first}-{second}"] = estimate(d.to_numpy(), draws) | flags
        name = f"R{i + 4} members {first}-{second}"
        d = members_difference(visits, first, second, keys, detector)
        part_b[name] = estimate(d.to_numpy(), draws) | flags
        d = members_difference(with_records, first, second, keys, detector)
        members_recording_only[name] = estimate(d.to_numpy(), draws)
    for r in family_w.values():
        r["statement"] = "shown" if r.get("p_holm", 1) < ALPHA else "not shown"

    refused = stratum_sites["refused"]
    ry, rexcess = arrays(visits, "A", refused, rounds)
    refused_report = {
        "hosts": relabel_test(rexcess, draws),
        "responses": test(difference(ry), draws),
        "refused or failed": on("A", HIDDEN, VISIBLE, "refused", refused, None),
    }

    def responses(subset_sites=detector, rows=visits):
        return test(difference(arrays(rows, "A", subset_sites, rounds)[0]), draws)

    def hosts(subset_sites=detector, rows=visits):
        return relabel_test(arrays(rows, "A", subset_sites, rounds)[1], draws)

    a_visits = visits[visits.kind == "A"]
    earlier = set(a_visits[a_visits.earlier == 1].site)
    new_sites = [s for s in detector if s not in earlier]
    readers = {}
    for s, g in a_visits[a_visits.site.isin(detector)].groupby("site"):
        for h in set().union(*g.readers):
            readers.setdefault(h, set()).add(s)
    top = sorted(readers, key=lambda h: (-len(readers[h]), h))[:10]
    sensitivity = {
        "responses": {
            "without failed visits": b_without_failed,
            "no cut": b_unclipped,
            "without sites of the earlier comparison": responses(new_sites),
            "median": float(np.nanmedian(difference(y))),
            "share of sites up": float((difference(y) > 0).mean()),
            "share of sites down": float((difference(y) < 0).mean()),
            "by round": [test(difference(y[:, [r]]), draws) for r in range(rounds)],
            # vendors are numbered, not named: results are published
            "without the sites of each of the ten most common readers": [
                responses([s for s in detector if s not in readers[h]]) for h in top
            ],
        },
        "hosts": {
            "without failed visits": hosts(rows=keep),
            "without sites of the earlier comparison": hosts(new_sites),
            "without the sites of each of the ten most common readers": [
                hosts([s for s in detector if s not in readers[h]]) for h in top
            ],
        },
        "members, visits that recorded something": members_recording_only,
    }
    descriptive = {
        column: visits[visits.kind == "A"].groupby("variant")[column].value_counts().unstack(fill_value=0).to_dict("index")
        for column in ("status",)
    }
    descriptive["resource types"] = {
        variant: pd.DataFrame(list(g.types)).sum().to_dict()
        for variant, g in visits[visits.kind == "A"].groupby("variant")
    }
    b["clipped_geometric_mean_ratio"] = float(2 ** b["mean"])
    status = checks["interference"]["status"]
    statements = verdicts(a, b, b_without_failed, b_unclipped, invalid, status)
    without = sensitivity["responses"]["without the sites of each of the ten most common readers"]
    if statements["responses"].startswith("different"):
        if one_vendor(b["mean"], [r.get("mean") for r in without]):
            statements["responses"] += "; carried largely by the sites of one vendor"
    without = sensitivity["hosts"]["without the sites of each of the ten most common readers"]
    if statements["hosts"].startswith("host sets differ"):
        if one_vendor(a["mean"], [r.get("mean") for r in without]):
            statements["hosts"] += "; carried largely by the sites of one vendor"
        if sensitivity["hosts"]["without failed visits"].get("p", 1) >= ALPHA:
            statements["hosts"] += "; not shown without failed visits"
    if status == "not ruled out":
        statements["note"] = "interference between visits not ruled out beyond the margin"
    if status == "shown":
        statements["note"] = "discuss all-hidden minus all-visible (secondary)"
    if checks["failures hidden minus visible"]["caveat"]:
        statements["caveat"] = "failed visits differ between the two variants"
    return {
        "verdicts": statements,
        "primary hosts": a,
        "primary responses": b,
        "power": {"responses": achieved_power(b), "sites": b["n"],
                  "floor_difference": FLOOR_DIFFERENCE, "floor_equivalence": FLOOR_EQUIVALENCE},
        "family W": family_w,
        "all-hidden minus all-visible (secondary)": all_same_report,
        "part B, descriptive": part_b,
        "refused stratum": refused_report,
        "checks": checks,
        "sensitivity": sensitivity,
        "descriptive": descriptive,
        "exclusions": counts,
    }


def read_strata(path):
    return {url: (stratum, int(earlier)) for _, url, stratum, earlier in csv.reader(Path(path).open())}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("runs", nargs="+", help="round 1 first; reruns of a round: DIR,REDO_DIR")
    parser.add_argument("--discard", nargs=2, type=float, action="append", default=[],
                        metavar=("FROM", "TO"), help="health-check failure window, epoch seconds")
    parser.add_argument("--strata", required=True, type=Path)
    parser.add_argument("--properties", type=Path, default=Path(__file__).with_name("properties.tsv"))
    args = parser.parse_args()
    result = analyze(args.runs, read_strata(args.strata), args.properties, discard=args.discard)
    json.dump(result, sys.stdout, indent=1, default=str)


if __name__ == "__main__":
    main()
