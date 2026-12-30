"""The export on a synthetic round: right counts, and nothing that names a machine.

    python -m pytest test_export.py          (OPENWPM_SCHEMA: path of schema.sql)
"""

import csv
import io
import sqlite3
import subprocess
import sys
from pathlib import Path

import export
from synth import make_round
from test_analysis import HERE, PROPERTIES, SCHEMA

SECRETS = ["build-host-7", "/home/someone", "10.11.12.13", "Traceback"]


def test_export(tmp_path):
    sites = [(f"https://s{i}.invalid", i % 3 == 0, i % 3 == 1) for i in range(12)]
    make_round(tmp_path / "r1", sites, SCHEMA, PROPERTIES, 0, reset=0.25)
    db = sqlite3.connect(tmp_path / "r1" / "lockstep.sqlite")
    with db:
        db.execute("CREATE TABLE lockstep_run(host TEXT)")
        db.execute("INSERT INTO lockstep_run VALUES ('build-host-7')")
        db.execute(
            "UPDATE lockstep_visits SET error = 'Traceback: /home/someone 10.11.12.13',"
            " status = 'error' WHERE outcome = 'ours'"
        )
        db.execute("UPDATE lockstep_visits SET error = 'netReset' WHERE outcome = 'site'")
    n_visits = db.execute("SELECT COUNT(*) FROM lockstep_visits").fetchone()[0]
    db.close()
    (tmp_path / "strata.csv").write_text(
        "".join(f"{i},{url},detector,0\n" for i, (url, _, _) in enumerate(sites))
    )
    # as registered, in isolated mode
    text = subprocess.check_output(
        [sys.executable, "-I", str(HERE / "export.py"), "--strata", str(tmp_path / "strata.csv"),
         str(tmp_path / "r1")],
        encoding="utf-8",
    )
    rows = list(csv.DictReader(io.StringIO(text)))
    assert len(rows) == n_visits
    assert list(rows[0]) == export.COLUMNS
    for secret in [*SECRETS, str(tmp_path), str(Path.home())]:
        assert secret not in text
    assert {r["neterror"] for r in rows if r["outcome"] == "site"} == {"netReset"}
    assert {r["neterror"] for r in rows if r["outcome"] != "site"} == {""}

    crawl = sqlite3.connect(tmp_path / "r1" / "crawl-data.sqlite")
    visit_ids = sqlite3.connect(tmp_path / "r1" / "lockstep.sqlite").execute(
        "SELECT visit_id FROM lockstep_visits"
    ).fetchall()
    total = sum(
        crawl.execute("SELECT COUNT(*) FROM http_responses WHERE visit_id = ?", v).fetchone()[0]
        for v in visit_ids
    )
    crawl.close()
    assert sum(int(r["responses"]) for r in rows) == total > 0
    assert any(int(r["common_members"] or 0) > 0 for r in rows if r["kind"] == "B")
