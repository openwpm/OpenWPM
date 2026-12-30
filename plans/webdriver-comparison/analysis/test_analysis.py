"""End to end on synthetic databases.

    python -m pytest test_analysis.py        (OPENWPM_SCHEMA: path of schema.sql)
"""

import os
import sqlite3
from pathlib import Path

import numpy as np
import pytest

import analyze
from synth import make_round

HERE = Path(__file__).parent
SCHEMA = Path(os.environ.get("OPENWPM_SCHEMA", HERE.parents[3] / "openwpm/storage/schema.sql"))
PROPERTIES = HERE / "properties.tsv"


def run(tmp_path, monkeypatch, **effects):
    monkeypatch.setattr(analyze, "FLOOR_DIFFERENCE", 100)
    monkeypatch.setattr(analyze, "FLOOR_EQUIVALENCE", 150)
    sites = [(f"https://s{i}.invalid", i % 3 == 0, i % 4 == 1) for i in range(240)]
    strata = {
        url: ("nomatch" if i % 6 == 5 else "refused" if i % 12 == 4 else "detector", int(i % 10 == 0))
        for i, (url, _, _) in enumerate(sites)
    }
    dirs = [tmp_path / "r1", tmp_path / "r2"]
    for number, path in enumerate(dirs):
        make_round(path, sites, SCHEMA, PROPERTIES, number, **effects)
    return analyze.analyze(dirs, strata, PROPERTIES, draws=2000)


def test_no_effect(tmp_path, monkeypatch):
    r = run(tmp_path, monkeypatch)
    assert r["verdicts"] == {
        "hosts": "not shown",
        "responses": "mean count equivalent within 3 %",
        "overall": r["verdicts"]["overall"],
    }
    assert r["verdicts"]["overall"].startswith("no change found; host-set excess at most")
    assert r["checks"]["interference"]["status"] == "ruled out beyond the margin"
    assert r["primary responses"]["n"] == 180
    # four cells: the all-same groups of every cell must count
    assert r["all-hidden minus all-visible (secondary)"]["responses"]["n"] == 80
    assert r["exclusions"][0]["our_failures_by_variant"]
    part_b = r["part B, descriptive"].values()
    assert not any(x["invalid"] or "p" in x for x in part_b)
    assert sum(x["confounded with webdriver"] for x in part_b) == 4


def test_effect_on_both_primaries(tmp_path, monkeypatch):
    r = run(tmp_path, monkeypatch, effect=0.2, hosts=4)
    assert r["verdicts"]["responses"] == "different"
    assert r["verdicts"]["hosts"].startswith("host sets differ")
    assert r["primary responses"]["mean"] == pytest.approx(0.2, abs=0.03)
    assert r["part B, descriptive"]["R2 responses stealth-legacy"]["mean"] == pytest.approx(0.2, abs=0.05)
    assert abs(r["part B, descriptive"]["R1 responses stealth-wpmhide"]["mean"]) < 0.05


def test_resets_count(tmp_path, monkeypatch):
    r = run(tmp_path, monkeypatch, reset=0.05)
    assert r["primary responses"]["mean"] > 0.05
    assert r["verdicts"]["responses"].startswith("different")
    # without the failed visits nothing is left to see
    without = r["sensitivity"]["responses"]["without failed visits"]
    assert abs(without["mean"]) < 0.02
    assert r["checks"]["failures hidden minus visible"]["caveat"]
    assert r["family W"]["S2 refused or failed"]["mean"] < 0


def test_interference_voids_the_result(tmp_path, monkeypatch):
    r = run(tmp_path, monkeypatch, spoil=0.3)
    assert r["checks"]["interference"]["status"] == "shown"
    assert r["verdicts"]["overall"] == "unreliable"


def test_reset_that_spoils_the_address_is_seen(tmp_path, monkeypatch):
    r = run(tmp_path, monkeypatch, reset=0.1, spoil_reset=True)
    assert r["checks"]["interference"]["status"] == "shown"
    assert r["verdicts"]["overall"] == "unreliable"


def test_no_null_without_ruling_out_interference():
    a = {"p_holm": 0.5, "n": 1500, "ci95": [-0.001, 0.001]}
    b = {"p_holm": 0.5, "p": 0.5, "n": 1500, "ci90": [-0.01, 0.01]}
    for status, word in (
        ("ruled out beyond the margin", "no change found"),
        ("not ruled out", "no change shown, interference not ruled out"),
        ("shown", "unreliable"),
    ):
        assert analyze.verdicts(a, b, b, b, False, status)["overall"].startswith(word)


def test_one_vendor():
    assert analyze.one_vendor(0.1, [0.09, 0.04])
    assert analyze.one_vendor(-0.1, [-0.09, 0.01])
    assert not analyze.one_vendor(-0.1, [-0.09, -0.06, None])


def test_relabelling():
    same = frozenset("abcd")
    other = frozenset("abef")
    excess = analyze.split_excess([same, same, other, other])
    assert excess[0] > 0 and sum(excess) == pytest.approx(0)
    rng = np.random.default_rng(0)
    null = np.array([[excess[i] for i in rng.permutation(3)] for _ in range(300)])[:, None, :]
    assert analyze.relabel_test(null, 2000)["p"] > 0.01
    assert analyze.relabel_test(np.tile(excess, (30, 1, 1)), 2000)["p"] < 0.001


def test_holm_keeps_the_planned_family_size():
    family = analyze.holm({"a": {"p": 0.01}, "b": {"p": 0.04}, "c": {"n": 0}}, 3)
    assert [family[k]["p_holm"] for k in "ab"] == pytest.approx([0.03, 0.08])


def test_common_set():
    keys = analyze.member_keys(PROPERTIES)
    assert {len(set(m.values())) for m in keys.values()} == {230}


def test_discarded_window_and_rerun(tmp_path):
    sites = [(f"https://s{i}.invalid", False, False) for i in range(20)]
    strata = {url: ("detector", 0) for url, _, _ in sites}
    first, redo = tmp_path / "r1", tmp_path / "redo"
    make_round(first, sites, SCHEMA, PROPERTIES, 0)
    make_round(redo, sites[:10], SCHEMA, PROPERTIES, 1, start=1000)
    lost, counts = analyze.load([first], strata, [(0, 9)])
    assert lost.site.nunique() == 10 and counts[0]["groups_discarded"] > 0
    rows, counts = analyze.load([f"{first},{redo}"], strata, [(0, 9)])
    assert rows.site.nunique() == 20 and (rows.groupby("group").size() == 4).all()
    assert (rows[rows.site == "https://s3.invalid"].started >= 1000).all()
    assert sum(counts[0]["our_failures_by_variant_in_A"].values()) > 0


def test_hung_page_is_not_a_refusal(tmp_path):
    make_round(tmp_path / "r", [("https://s1.invalid", False, False)], SCHEMA, PROPERTIES, 0)
    with sqlite3.connect(tmp_path / "r" / "lockstep.sqlite") as db:
        db.execute("UPDATE lockstep_visits SET outcome = 'site', status = 'hang' WHERE slot % 4 = 0")
    rows, _ = analyze.load([tmp_path / "r"], {"https://s1.invalid": ("detector", 0)})
    assert rows.site_failed.sum() == 1 and rows.refused.sum() == 0
