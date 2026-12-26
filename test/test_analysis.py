"""Run the scripts on crawls in OpenWPM's own schema.

openwpm-utils tests its results; this fails if a column it reads is gone or renamed.
"""

import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from openwpm_utils import load, read_table

from analysis import common, compare, noise_floor, quality
from openwpm.storage.parquet_schema import PQ_SCHEMAS
from openwpm.storage.sql_provider import SCHEMA_FILE

pytestmark = pytest.mark.pyonly

Records = dict[str, list[dict[str, Any]]]
Write = Callable[[Path, Records], Path]


def crawl(first_id: int, **sites: tuple[str, int, str]) -> Records:
    """Per site the status of its commands, its number of requests and its symbols."""
    records: Records = {
        "site_visits": [],
        "crawl_history": [],
        "http_requests": [],
        "javascript": [],
    }
    for visit_id, (site, (status, requests, symbols)) in enumerate(
        sites.items(), first_id
    ):
        ids = {"visit_id": visit_id}
        records["site_visits"].append({**ids, "site_url": site})
        records["crawl_history"] += [
            {**ids, "command": command, "command_status": status}
            for command in ("GetCommand", "FinalizeCommand")
        ]
        records["http_requests"] += [{**ids, "request_id": i} for i in range(requests)]
        records["javascript"] += [
            {**ids, "symbol": f"AudioNode.{s}", "operation": "get", "receiver": "Gain"}
            for s in symbols
        ]
    return records


def fill(table: str, row: dict[str, Any]) -> dict[str, Any]:
    """Add the columns that the schema requires and the analysis does not use."""
    assert row.keys() <= set(PQ_SCHEMAS[table].names)
    empty = {pa.string(): "", pa.bool_(): False}
    required = {
        f.name: empty.get(f.type, 0)
        for f in PQ_SCHEMAS[table]
        # SQLite requires a browser_id where Parquet does not.
        if not f.nullable or f.name == "browser_id"
    }
    return {**required, **row}


def write_sqlite(path: Path, records: Records) -> Path:
    with sqlite3.connect(path) as db:
        db.executescript(Path(SCHEMA_FILE).read_text())
        for table, rows in records.items():
            for row in rows:
                values = fill(table, row)
                del values["instance_id"]
                db.execute(
                    f"INSERT INTO {table} ({', '.join(values)})"
                    f" VALUES ({', '.join('?' * len(values))})",
                    list(values.values()),
                )
    db.close()
    return path


def write_parquet(path: Path, records: Records) -> Path:
    for table, rows in records.items():
        filled = [fill(table, row) for row in rows]
        pq.write_to_dataset(
            pa.Table.from_pylist(filled, schema=PQ_SCHEMAS[table]), path / table
        )
    return path


@pytest.mark.parametrize("write", [write_sqlite, write_parquet])
def test_schema(write: Write, tmp_path: Path) -> None:
    records = crawl(1, a=("ok", 2, "xxy"), b=("ok", 0, ""))
    page, image = records["http_requests"]
    page |= {"url": "https://a.com", "resource_type": "main_frame"}
    image |= {"url": "https://b.com", "top_level_url": "https://a.com"}
    ids = {"visit_id": 1}
    cookie = {**ids, "storage_type": "cookie", "host": "a.com", "key": "k", "path": "/"}
    records |= {
        "http_responses": [
            {**ids, "request_id": 0, "response_status": 403, "event_ordinal": 1}
        ],
        "http_redirects": [
            {**ids, "response_status": 301, "response_status_text": "", "headers": ""}
            | {"time_stamp": ""}
        ],
        "dns_responses": [ids, {"visit_id": -1}],
        "navigations": [ids],
        "storage_changes": [cookie, cookie],
        "incomplete_visits": [{"visit_id": 2}],
    }
    loaded = load(write(tmp_path / "crawl", records))
    visits = loaded.visits.sort_index()
    assert visits.outcome.to_list() == ["ok", "incomplete"]
    recorded = visits.loc[1].drop(["outcome", "retry_number", "dtg", "only_listed"])
    assert recorded.to_dict() == {
        "site_url": "a",
        "http_status": 403,
        "http_requests": 2,
        "http_responses": 1,
        "http_redirects": 1,
        "dns_responses": 1,
        "navigations": 1,
        "javascript": 3,
        "storage_changes": 2,
        "third-party requests": 1,
        "third-party domains": 1,
        "cookies": 1,
        "JS pairs": 2,
    }
    assert loaded.outside_visits["dns_responses"] == 1
    assert len(read_table(loaded, "http_requests", ["url"])) == 2


def test_markdown() -> None:
    table = pd.DataFrame(
        {"n": [1200], "x": [0.5], "x low": [float("nan")], "x high": [1.0]}
    )
    row = common.markdown(table, index=False).splitlines()[-1]
    assert [cell.strip() for cell in row.split("|")[1:-1]] == [
        "1,200",
        "+0.500 [nan, +1.000]",
    ]
    assert r"[A\|B].x" in common.markdown(pd.DataFrame({"symbol": ["[A|B].x"]}))


@pytest.fixture
def run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Callable[..., list[str]]:
    """Run a script on these crawls; its output with single spaces, line by line."""
    x, failed = ("ok", 1, "x"), ("timeout", 3, "x")
    crawls = {
        "a": crawl(1, big=("ok", 3, "xyw"), small=x, flaky=x, a_only=x, no_floor=x),
        "a2": crawl(11, big=("ok", 1, "x"), small=x, flaky=failed),
        "b": crawl(
            21, big=("ok", 15, "xzw"), small=x, flaky=x, a_only=failed, no_floor=x
        ),
        "b2": crawl(31, big=("ok", 15, "xzw"), small=x, flaky=x),
    }
    for name, records in crawls.items():
        write_sqlite(tmp_path / name, records)
    monkeypatch.chdir(tmp_path)

    def run_script(script: Any, *args: str) -> list[str]:
        monkeypatch.setattr(sys, "argv", ["", *args, "--jobs", "1"])
        script.main()
        lines = capsys.readouterr().out.splitlines()
        return [" ".join(line.replace("|", " ").split()) for line in lines]

    return run_script


def test_quality(run: Callable[..., list[str]]) -> None:
    out = run(quality, "a2")
    assert "timeout 1 1 0.333" in out
    assert "http_requests 2 2 1.000 1.000 0" in out


def test_compare(run: Callable[..., list[str]]) -> None:
    out = run(compare, "a", "b")
    assert "ok in both: 4, only in A: 1, only in B: 0" in out
    assert "ok 4 0 1 0 0 0" in out
    # log2(16 / 4) on one of 4 sites, and log2(1 / 2) on the one that failed.
    assert "http_requests 6 18 3.000 +0.500 [nan, nan] 0 3 1" in out
    assert "http_requests 7 18 2.571 +0.200 [nan, nan] 1 3 1" in out
    assert any(line.startswith("all 5 = 71.4% [") for line in out)
    assert "AudioNode.y get 0 1 0 -1" in out
    assert "AudioNode.z get 0 0 1 1" in out

    assert "Gain.y get 0 1 0 -1" in run(compare, "a", "b", "--as-legacy")


def test_noise_floor(run: Callable[..., list[str]]) -> None:
    out = run(noise_floor, "a", "b", "--floor", "a", "a2", "--floor", "b", "b2")
    assert not any("WARNING" in line for line in out)
    assert "## Outcomes, as shares of 3 sites visited in every crawl" in out
    assert "timeout 0.000 0.333 0.000 -0.167 [nan, nan]" in out
    assert "## Sites ok in every crawl: 2" in out
    # On one of 2 sites A-B is log2(16 / 4) and the floor of A log2(2 / 4).
    assert "http_requests 1.000 0.500 0.000 +0.750 [nan, nan]" in out
    assert "http_requests +1.000 [nan, nan] -0.500 [nan, nan] +0.000 [nan, nan]" in out
    # Only x was recorded in every crawl; w was in A and in B.
    assert "JS pair set 0.000 0.000 0.000 +0.000 [nan, nan]" in out

    assert any("WARNING" in s for s in run(noise_floor, "a", "b", "--floor", "a", "a2"))
    with pytest.raises(ValueError, match="not the same one twice"):
        run(noise_floor, "a", "b", "--floor", "a", "./a")
