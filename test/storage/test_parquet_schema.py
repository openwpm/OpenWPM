"""Guard the generated schema files and compare what both outputs record."""

import logging
import sqlite3
from dataclasses import replace
from pathlib import Path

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
