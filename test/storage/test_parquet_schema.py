"""Guard the generated schema files and compare what both outputs record."""

import logging
import sqlite3
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Dict, Iterator, Set

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from openwpm.config import BrowserParams, ManagerParams
from openwpm.storage.local_storage import LocalArrowProvider
from openwpm.storage.parquet_schema import PQ_SCHEMAS
from openwpm.storage.schema import (
    DOCS,
    TEXT,
    Column,
    Table,
    to_sql,
    update_docs,
)
from openwpm.storage.sql_provider import SCHEMA_FILE, SQLiteStorageProvider
from openwpm.storage.storage_providers import StructuredStorageProvider, TableName
from openwpm.task_manager import TaskManager
from openwpm.types import VisitId
from test.utilities import ServerUrls


@pytest.mark.pyonly
def test_schema_sql_is_current() -> None:
    assert (
        Path(SCHEMA_FILE).read_text() == to_sql()
    ), "Run `python -m openwpm.storage.schema`"


@pytest.mark.pyonly
def test_schema_docs_are_current() -> None:
    docs = DOCS.read_text()
    assert docs == update_docs(docs), "Run `python -m openwpm.storage.schema`"


@pytest.mark.pyonly
@pytest.mark.parametrize("description", ["a | b", "a\nb", "a\n"])
def test_description_that_would_break_the_docs(description: str) -> None:
    column = Column("url", TEXT)
    Table("t", (column,)).markdown()
    with pytest.raises(ValueError, match="t.url"):
        Table("t", (replace(column, description=description),)).markdown()


@pytest.mark.pyonly
@pytest.mark.parametrize(
    "marker, replacement",
    [
        ("<!-- end crawl -->", ""),
        ("<!-- begin crawl:", "<!-- start crawl:"),
        ("<!-- end crawl -->", "<!-- end crawl -->\n<!-- end gone -->"),
    ],
)
def test_bad_docs_marker_names_the_table(marker: str, replacement: str) -> None:
    docs = DOCS.read_text().replace(marker, replacement)
    with pytest.raises(ValueError, match="gone" if "gone" in replacement else "crawl"):
        update_docs(docs)


# How the two outputs may differ. Don't add to this without a reason.
# SQLite's INTEGER holds 64 bits, so every narrower Parquet type is listed.
KNOWN_DIFFERENCES = {
    *(
        f"{table}.browser_id: uint32 in Parquet"
        for table in (
            "callstacks",
            "crawl",
            "crawl_history",
            "dns_responses",
            "http_redirects",
            "http_requests",
            "http_responses",
            "javascript",
            "navigations",
            "site_visits",
            "storage_changes",
            "visit_events",
        )
    ),
    *(
        f"{table}.incognito: int32 in Parquet"
        for table in (
            "http_redirects",
            "http_requests",
            "http_responses",
            "javascript",
            "navigations",
        )
    ),
    *(
        f"{column}: bool in Parquet"
        for column in (
            "dns_responses.is_TRR",
            "http_requests.is_XHR",
            "http_requests.is_third_party_channel",
            "http_requests.is_third_party_to_top_window",
            "http_responses.is_cached",
            "storage_changes.is_host_only",
            "storage_changes.is_http_only",
            "storage_changes.is_secure",
            "storage_changes.is_session",
        )
    ),
    "crawl_history.retry_number: int8 in Parquet",
    "site_visits.site_rank: uint32 in Parquet",
    # Filled by ArrowProvider
    "task.start_time: DEFAULT CURRENT_TIMESTAMP only in SQLite",
    "crawl.start_time: DEFAULT CURRENT_TIMESTAMP only in SQLite",
    "crawl_history.dtg: DEFAULT CURRENT_TIMESTAMP only in SQLite",
    *(
        f"{table}.id: only in SQLite"
        for table in (
            "callstacks",
            "dns_responses",
            "http_redirects",
            "http_requests",
            "http_responses",
            "javascript",
            "navigations",
            "storage_changes",
        )
    ),
    *(
        f"{table}.{column}: NOT NULL only in SQLite"
        for table in (
            "http_redirects",
            "http_requests",
            "http_responses",
            "javascript",
            "navigations",
            "storage_changes",
        )
        for column in ("browser_id", "visit_id")
    ),
    "http_redirects.headers: NOT NULL only in SQLite",
    "http_redirects.response_status: NOT NULL only in SQLite",
    "crawl_history.browser_id: NOT NULL only in Parquet",
    "crawl_history.visit_id: NOT NULL only in Parquet",
    "callstacks: Parquet orders visit_id, request_id, browser_id, call_stack",
}

SAME_TYPES = {
    ("TEXT", "string"),
    ("VARCHAR(500)", "string"),
    ("DATETIME", "string"),
    ("INTEGER", "int64"),
}


def schema_differences() -> Set[str]:
    with sqlite3.connect(":memory:") as db:
        db.executescript(Path(SCHEMA_FILE).read_text())
        query = (
            "SELECT name FROM sqlite_master"
            " WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
        sql = {
            table: {
                # A primary key is NOT NULL without saying so
                name: (type_, bool(notnull or pk), default)
                for _, name, type_, notnull, default, pk in db.execute(
                    f"PRAGMA table_info({table})"
                )
            }
            for (table,) in db.execute(query)
        }
    found = {f"{table}: only in one output" for table in sql.keys() ^ PQ_SCHEMAS}
    for table in sql.keys() & PQ_SCHEMAS:
        columns, fields = sql[table], {f.name: f for f in PQ_SCHEMAS[table]}
        found |= {f"{table}.{c}: only in SQLite" for c in columns.keys() - fields}
        found |= {f"{table}.{c}: only in Parquet" for c in fields.keys() - columns}
        for name in columns.keys() & fields:
            (type_, not_null, default), field = columns[name], fields[name]
            if (type_, str(field.type)) not in SAME_TYPES:
                found.add(f"{table}.{name}: {field.type} in Parquet")
            if default is not None:
                found.add(f"{table}.{name}: DEFAULT {default} only in SQLite")
            if not_null == field.nullable:
                only = "SQLite" if not_null else "Parquet"
                found.add(f"{table}.{name}: NOT NULL only in {only}")
        order = [c for c in fields if c in columns]
        if order != [c for c in columns if c in fields]:
            found.add(f"{table}: Parquet orders {', '.join(order)}")
    return found


@pytest.mark.pyonly
def test_parquet_and_sqlite_differ_only_as_known() -> None:
    assert schema_differences() == KNOWN_DIFFERENCES


@pytest.fixture
def local_time_is_not_utc(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # CI runs in UTC, where local time would pass too
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_parquet_rows_get_the_time_sqlite_would_give(
    tmp_path: Path, local_time_is_not_utc: None
) -> None:
    sqlite = SQLiteStorageProvider(tmp_path / "crawl-data.sqlite")
    arrow = LocalArrowProvider(tmp_path)
    await sqlite.init()
    await arrow.init()
    columns = {"task": "start_time", "crawl": "start_time", "crawl_history": "dtg"}
    for table in columns:
        record: Dict[str, Any] = {
            f.name: "" if f.type == pa.string() else 1
            for f in PQ_SCHEMAS[table]
            if not f.nullable
        }
        for provider in (sqlite, arrow):
            # A copy, as the Arrow provider adds to the record
            await provider.store_record(TableName(table), VisitId(1), dict(record))
    token = await arrow.finalize_visit_id(VisitId(1))
    await arrow.flush_cache()
    await token
    await sqlite.shutdown()

    with sqlite3.connect(tmp_path / "crawl-data.sqlite") as db:
        for table, column in columns.items():
            [(from_sqlite,)] = db.execute(f"SELECT {column} FROM {table}")
            [from_parquet] = pq.read_table(tmp_path / table)[column].to_pylist()
            written = [
                datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
                for value in (from_sqlite, from_parquet)
            ]
            apart = written[0] - written[1]
            assert abs(apart.total_seconds()) < 60, table


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_arrow_provider_warns_of_unknown_fields(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    provider = LocalArrowProvider(tmp_path)
    await provider.init()
    for _ in range(2):
        record = {"visit_id": 1, "browser_id": 1, "site_url": "a", "unknown": 1}
        await provider.store_record(TableName("site_visits"), VisitId(1), record)
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "site_visits has no column unknown" in warnings[0]


PAGES = (
    "/http_test_page.html",  # http_*, dns_responses, iframe navigations
    "/js_cookie.html",  # javascript_cookies
    "/canvas_fingerprinting.html",  # javascript calls with arguments
    "/js_call_stack.html",  # javascript call stacks
)


def crawl(
    data_dir: Path, provider: StructuredStorageProvider, server: ServerUrls
) -> str:
    data_dir.mkdir()
    manager_params = ManagerParams(num_browsers=1)
    manager_params.data_directory = data_dir
    manager_params.log_path = data_dir / "openwpm.log"
    manager_params.testing = True
    browser_params = BrowserParams(display_mode="headless")
    browser_params.http_instrument = True
    browser_params.storage_instrument = True
    browser_params.navigation_instrument = True
    browser_params.dns_instrument = True
    browser_params.js_instrument = True
    browser_params.js_instrument_settings = ["collection_fingerprinting"]
    with TaskManager(manager_params, [browser_params], provider, None) as manager:
        for page in PAGES:
            manager.get(server.base + page)
    return manager_params.log_path.read_text()


def test_parquet_crawl_matches_sqlite_crawl(
    tmp_path: Path, server: ServerUrls, xpi: None
) -> None:
    sqlite_db = tmp_path / "sqlite" / "crawl-data.sqlite"
    crawl(tmp_path / "sqlite", SQLiteStorageProvider(sqlite_db), server)
    log = crawl(tmp_path / "parquet", LocalArrowProvider(tmp_path / "parquet"), server)

    dropped = [line for line in log.splitlines() if "has no column" in line]

    missing = []
    with sqlite3.connect(sqlite_db) as db:
        for table, schema in PQ_SCHEMAS.items():
            written = {
                column
                for column in schema.names
                if db.execute(f"SELECT COUNT({column}) FROM {table}").fetchone()[0]
            }
            if not written:
                continue
            parquet_dir = tmp_path / "parquet" / table
            df = (
                pq.read_table(parquet_dir).to_pandas() if parquet_dir.exists() else None
            )
            for column in sorted(written):
                if df is None or column not in df or df[column].isna().all():
                    missing.append(f"{table}.{column}")
    assert (dropped, missing) == ([], [])
