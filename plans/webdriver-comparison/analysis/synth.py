"""Synthetic rounds with the real table definitions, for test_analysis.py"""

import json
import sqlite3
from pathlib import Path

import numpy as np

from analyze import HIDES, member_keys

TABLES = ("http_requests", "http_responses", "javascript")
LOCKSTEP = """
CREATE TABLE lockstep_groups(group_id TEXT, job TEXT, kind TEXT, attempt INTEGER, cell INTEGER,
  complete INTEGER, reason TEXT);
CREATE TABLE lockstep_visits(group_id TEXT, visit_id INTEGER, variant TEXT, slot INTEGER,
  dispatch_order INTEGER, saved INTEGER, outcome TEXT, status TEXT, error TEXT, nav_start REAL,
  synced INTEGER, load_ms INTEGER, load_timed_out INTEGER, left_together INTEGER, left REAL);
"""
KINDS = {
    "A": ["stealth", "stealth", "stealth-webdriver", "stealth-webdriver"],
    "aa:stealth": ["stealth"] * 4,
    "aa:stealth-webdriver": ["stealth-webdriver"] * 4,
    "B": ["legacy", "wpmhide", "stealth", "stealth-webdriver"],
}


def table_definitions(schema):
    """The CREATE statements of the needed tables, out of openwpm/storage/schema.sql"""
    db = sqlite3.connect(":memory:")
    db.executescript(Path(schema).read_text())
    rows = db.execute("SELECT name, sql FROM sqlite_master WHERE type='table'").fetchall()
    return [sql for name, sql in rows if name in TABLES]


def make_round(out, sites, schema, properties, seed, effect=0.0, hosts=0, reset=0.0, spoil=0.0, spoil_reset=False, cells=4, start=0):
    """sites: [(url, control, part_b)].
    effect: log2 shift of responses when webdriver is hidden
    hosts: hosts that only hidden browsers contact
    reset: share of sites that reset the connection of visible browsers
    spoil: log2 loss of a hidden browser that shares a group with a visible one
    spoil_reset: on resetting sites it is reset too, if it shares such a group"""
    rng = np.random.default_rng(seed)
    out = Path(out)
    out.mkdir(parents=True)
    crawl = sqlite3.connect(out / "crawl-data.sqlite")
    for sql in table_definitions(schema):
        crawl.execute(sql)
    lock = sqlite3.connect(out / "lockstep.sqlite")
    lock.executescript(LOCKSTEP)
    keys = member_keys(properties)
    # without webdriver: its reads and their values are written on their own
    members = {v: sorted(k for k in m if "webdriver" not in k[0]) for v, m in keys.items()}
    visit_id = 0
    for rank, (url, control, part_b) in enumerate(sites):
        base = rng.lognormal(3.3, 0.4)
        resets = rank < reset * len(sites)
        kinds = ["A"] + (["aa:stealth", "aa:stealth-webdriver"] if control else []) + (["B"] if part_b else [])
        for kind in kinds:
            variants = KINDS[kind]
            cell = rank % cells
            job = f"{rank},{url}"
            attempts = [(2, True)]
            if rank % 50 == 0:  # a failure of ours first: repeated, the first attempt is left out
                attempts = [(1, False), (2, True)]
            order = rng.permutation(4)
            for attempt, complete in attempts:
                group = f"{rank}-{kind}-{attempt}"
                lock.execute(
                    "INSERT INTO lockstep_groups VALUES (?,?,?,?,?,?,NULL)",
                    (group, job, kind, attempt, cell, complete),
                )
                for member, variant in zip(order, variants):
                    visit_id += 1
                    failed = resets and (not HIDES[variant] or (spoil_reset and kind == "A"))
                    outcome = "ours" if not complete and member == 0 else "site" if failed else "ok"
                    lock.execute(
                        "INSERT INTO lockstep_visits VALUES (?,?,?,?,0,1,?,?,?,?,1,100,0,1,0)",
                        (group, visit_id, variant, cell * 4 + int(member), outcome,
                         *(("neterror", "netReset") if outcome == "site" else ("ok", None)),
                         start + rank),
                    )
                    if failed:
                        continue
                    shift = effect if HIDES[variant] else 0.0
                    if kind == "A" and HIDES[variant]:
                        shift -= spoil
                    n = max(2, round(base * 2 ** (shift + rng.normal(0, 0.1))))
                    names = [f"h{i % 12}" for i in range(n)]
                    names += [f"extra{i}" for i in range(hosts if HIDES[variant] else 0)]
                    names += [f"noise{rng.integers(0, 1000)}"]
                    for i, name in enumerate(names[-n:] if len(names) > n else names):
                        link = f"https://{name}.invalid/{i}"
                        rtype = "main_frame" if i == 0 else "script"
                        crawl.execute(
                            "INSERT INTO http_requests(browser_id, visit_id, url, method, referrer, headers,"
                            " request_id, resource_type, time_stamp) VALUES (0,?,?,'GET','','[]',?,?,'')",
                            (visit_id, link, i, rtype),
                        )
                        headers = json.dumps([["Set-Cookie", f"c{i % 5}=1"]])
                        status = None if i == 1 and rank % 20 == 0 else 200
                        crawl.execute(
                            "INSERT INTO http_responses(browser_id, visit_id, url, method, response_status,"
                            " response_status_text, is_cached, headers, request_id, location, time_stamp)"
                            " VALUES (0,?,?,'GET',?,'',0,?,?,'','')",
                            (visit_id, link, status, headers, i),
                        )
                    crawl.execute(
                        "INSERT INTO javascript(browser_id, visit_id, symbol, operation, value, script_url,"
                        " time_stamp) VALUES (0,?,'window.navigator.webdriver','get',?,?,'')",
                        (visit_id, "false" if HIDES[variant] else "true", f"https://v{rank % 30}.invalid/d.js"),
                    )
                    if kind == "B":
                        column = "stealth" if variant == "stealth-webdriver" else variant
                        for i in rng.choice(len(members[column]), 20, replace=False):
                            symbol, operation = members[column][i]
                            crawl.execute(
                                "INSERT INTO javascript(browser_id, visit_id, symbol, operation, value,"
                                " time_stamp) VALUES (0,?,?,?,'','')",
                                (visit_id, symbol, operation),
                            )
    crawl.commit()
    lock.commit()
    crawl.close()
    lock.close()
