"""``javascript_cookies`` rebuilt from ``storage_changes`` against the rows that
OpenWPM recorded when it still had that table."""

import asyncio
import sqlite3
from pathlib import Path
from typing import Any, Dict, List

import pyarrow as pa
import pytest
from pyarrow.parquet import ParquetDataset

from openwpm.command_sequence import CommandSequence
from openwpm.config import BrowserParams, ManagerParams
from openwpm.storage.local_storage import LocalArrowProvider
from openwpm.storage.parquet_schema import PQ_SCHEMAS
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.storage.storage_controller import INVALID_VISIT_ID
from openwpm.storage.storage_providers import StructuredStorageProvider, TableName
from openwpm.task_manager import TaskManager
from openwpm.types import VisitId
from openwpm.utilities import db_utils
from openwpm.utilities.rebuild_javascript_cookies import (
    PARQUET_SCHEMA,
    SQL_TABLE,
    main,
)

from .utilities import ServerUrls

RECORDED = TableName("recorded_cookies")
# Differ between two listeners for the same event
PER_LISTENER = {"id", "event_ordinal", "extension_session_uuid", "time_stamp"}

# The cookie instrument of v0.39.0, writing to RECORDED.
OLD_INSTRUMENT = """
const boolToInt = (bool) => (bool ? 1 : 0);
const escapeString = (str) => unescape(encodeURIComponent(String(str)));
const transformCookieObjectToMatchOpenWPMSchema = (cookie) => {
  const javascriptCookie = {};
  const expiryTime = cookie.expirationDate; // returns seconds
  let expiryTimeString;
  const maxInt64 = 9223372036854776000;
  if (!expiryTime || expiryTime === maxInt64) {
    expiryTimeString = "9999-12-31T21:59:59.000Z";
  } else {
    const expiryTimeDate = new Date(expiryTime * 1000); // requires milliseconds
    expiryTimeString = expiryTimeDate.toISOString();
  }
  javascriptCookie.expiry = expiryTimeString;
  javascriptCookie.is_http_only = boolToInt(cookie.httpOnly);
  javascriptCookie.is_host_only = boolToInt(cookie.hostOnly);
  javascriptCookie.is_session = boolToInt(cookie.session);

  javascriptCookie.host = escapeString(cookie.domain);
  javascriptCookie.is_secure = boolToInt(cookie.secure);
  javascriptCookie.name = escapeString(cookie.name);
  javascriptCookie.path = escapeString(cookie.path);
  javascriptCookie.value = escapeString(cookie.value);
  javascriptCookie.same_site = escapeString(cookie.sameSite);
  javascriptCookie.first_party_domain = escapeString(cookie.firstPartyDomain);
  javascriptCookie.store_id = escapeString(cookie.storeId);

  javascriptCookie.time_stamp = new Date().toISOString();

  return javascriptCookie;
};
browser.cookies.onChanged.addListener(async (changeInfo) => {
  const eventType = changeInfo.removed ? "deleted" : "added-or-changed";
  const update = {
    record_type: eventType,
    change_cause: changeInfo.cause,
    browser_id: config.browser_id,
    ...transformCookieObjectToMatchOpenWPMSchema(changeInfo.cookie),
  };
  loggingDB.saveRecord("recorded_cookies", update);
});
"""


def _crawl(
    data_dir: Path, server: ServerUrls, provider: StructuredStorageProvider
) -> None:
    manager_params = ManagerParams(
        num_browsers=1,
        data_directory=data_dir,
        log_path=data_dir / "openwpm.log",
        testing=True,
    )
    browser_params = BrowserParams(
        display_mode="headless",
        prefs={"network.cookie.cookieBehavior": 5},
        custom_params={"pre_instrumentation_code": OLD_INSTRUMENT},
    )
    manager = TaskManager(manager_params, [browser_params], provider, None)
    sequence = CommandSequence(server.base + "/storage_cookies.html")
    sequence.get(sleep=4)
    manager.execute_command_sequence(sequence)
    manager.close()


def _comparable(rows: List[Any]) -> List[Dict[str, Any]]:
    return [
        {key: value for key, value in dict(row).items() if key not in PER_LISTENER}
        for row in rows
    ]


def _assert_covers_every_case(rows: List[Dict[str, Any]]) -> None:
    seen = {(r["name"], r["record_type"], r["change_cause"], r["value"]) for r in rows}
    assert {
        ("session", "added-or-changed", "explicit", "s"),
        ("persistent", "added-or-changed", "explicit", "old"),
        # Firefox describes the removed cookie by its replacement.
        ("persistent", "deleted", "overwrite", "new"),
        ("persistent", "added-or-changed", "explicit", "new"),
        ("deleted", "deleted", "explicit", "last value"),
        ("strict", "added-or-changed", "explicit", "nä你"),
        ("http_only", "added-or-changed", "explicit", "h"),
        ("domain", "added-or-changed", "explicit", "d"),
        ("empty", "added-or-changed", "explicit", ""),
        ("third", "added-or-changed", "explicit", "t"),
        ("chips", "added-or-changed", "explicit", "c"),
        ("nested", "added-or-changed", "explicit", "1"),
    } <= seen
    assert any(name == "short" and type_ == "deleted" for name, type_, _, _ in seen)
    assert {row["is_session"] for row in rows} == {0, 1}
    assert {row["is_http_only"] for row in rows} == {0, 1}
    assert {row["is_host_only"] for row in rows} == {0, 1}
    assert {row["is_secure"] for row in rows} == {0, 1}


def test_sqlite_matches_the_old_instrument(
    tmp_path: Path, server: ServerUrls, xpi: None
) -> None:
    db = tmp_path / "crawl-data.sqlite"
    with sqlite3.connect(db) as con:
        con.execute(SQL_TABLE.replace("javascript_cookies", RECORDED))
    con.close()
    _crawl(tmp_path, server, SQLiteStorageProvider(db))
    assert main([str(db)]) == 0

    recorded = db_utils.query_db(db, f"SELECT * FROM {RECORDED} ORDER BY id")
    rebuilt = db_utils.query_db(db, "SELECT * FROM javascript_cookies ORDER BY id")
    _assert_covers_every_case(_comparable(recorded))
    assert _comparable(rebuilt) == _comparable(recorded)

    changes = db_utils.query_db(
        db, "SELECT * FROM storage_changes WHERE storage_type = 'cookie' ORDER BY id"
    )
    for change, row in zip(changes, rebuilt, strict=True):
        assert isinstance(change, sqlite3.Row) and isinstance(row, sqlite3.Row)
        for column in PER_LISTENER - {"id"}:
            assert row[column] == change[column] is not None

    # Cookies and web storage name the same partition alike.
    partitions = {
        row[0]: row[1]
        for row in db_utils.query_db(
            db, "SELECT DISTINCT key, partition_key FROM storage_changes"
        )
    }
    assert partitions["session"] == ""
    assert partitions["third"] == partitions["chips"] == "(http,localhost)"
    beside_cookie = db_utils.query_db(
        db,
        "SELECT partition_key FROM storage_changes WHERE key = 'beside_cookie' "
        "ORDER BY id",
        as_tuple=True,
    )
    assert beside_cookie == [(partitions[k],) for k in ("third", "domain", "nested")]


def test_parquet_matches_the_old_instrument(
    tmp_path: Path, server: ServerUrls, xpi: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Inherited by the storage controller, which is forked.
    monkeypatch.setitem(PQ_SCHEMAS, RECORDED, PARQUET_SCHEMA)
    _crawl(tmp_path, server, LocalArrowProvider(tmp_path))
    assert main([str(tmp_path)]) == 0

    recorded = ParquetDataset(tmp_path / RECORDED).read()
    rebuilt = ParquetDataset(tmp_path / "javascript_cookies").read()
    assert rebuilt.schema.equals(recorded.schema)
    _assert_covers_every_case(_comparable(recorded.to_pylist()))
    assert _comparable(rebuilt.to_pylist()) == _comparable(recorded.to_pylist())


def _cookie(**columns: Any) -> Dict[str, Any]:
    return {
        "browser_id": 1,
        "visit_id": 7,
        "extension_session_uuid": "uuid",
        "event_ordinal": 3,
        "storage_type": "cookie",
        "partition_key": "",
        "operation": "set",
        "key": "name",
        "new_value": "value",
        "change_cause": "explicit",
        "expiry": "2030-12-31T00:00:00.000Z",
        "is_http_only": True,
        "is_host_only": False,
        "is_session": False,
        "host": ".example.com",
        "is_secure": True,
        "path": "/",
        "same_site": "lax",
        "first_party_domain": "",
        "store_id": "firefox-default",
        "time_stamp": "2026-01-01T00:00:00.000Z",
        **columns,
    }


CHANGES = [
    _cookie(),
    _cookie(operation="remove", new_value=None, old_value="gone"),
    _cookie(operation="remove", change_cause="overwrite", new_value="next"),
    _cookie(operation="snapshot", change_cause=None, event_ordinal=None),
    {
        "browser_id": 1,
        "visit_id": 7,
        "storage_type": "local",
        "operation": "set",
        "key": "not a cookie",
        "new_value": "x",
        "frame_id": 0,
        "time_stamp": "2026-01-01T00:00:00.000Z",
    },
]
REBUILT = [
    ("added-or-changed", "explicit", "value", 3),
    ("deleted", "explicit", "gone", 3),
    ("deleted", "overwrite", "next", 3),
    ("manual-export", None, "value", None),
]


async def _store(provider: StructuredStorageProvider) -> None:
    await provider.init()
    table = TableName("storage_changes")
    for change in CHANGES:
        await provider.store_record(table, VisitId(7), dict(change))
    token = await provider.finalize_visit_id(VisitId(7))
    tokens = [token]
    if isinstance(provider, LocalArrowProvider):
        # Outside a visit
        change = _cookie(visit_id=INVALID_VISIT_ID)
        await provider.store_record(table, INVALID_VISIT_ID, change)
        tokens.append(await provider.finalize_visit_id(INVALID_VISIT_ID))
    await provider.flush_cache()
    await asyncio.gather(*(token for token in tokens if token is not None))
    await provider.shutdown()


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "crawl-data.sqlite"
    asyncio.run(_store(SQLiteStorageProvider(path)))
    return path


def _dump(db: Path, table: str) -> List[Any]:
    return db_utils.query_db(db, f"SELECT * FROM {table}", as_tuple=True)


REBUILT_COLUMNS = "SELECT record_type, change_cause, value, event_ordinal FROM "


@pytest.mark.pyonly
def test_sqlite_in_place(db: Path, capsys: pytest.CaptureFixture) -> None:
    changes = _dump(db, "storage_changes")
    assert main([str(db)]) == 0
    first = _dump(db, "javascript_cookies")
    assert (
        db_utils.query_db(db, REBUILT_COLUMNS + "javascript_cookies", as_tuple=True)
        == REBUILT
    )
    with sqlite3.connect(db) as con:
        con.execute("UPDATE javascript_cookies SET value = 'edited'")
    con.close()

    assert main([str(db)]) == 1
    assert "already has" in capsys.readouterr().err
    assert _dump(db, "javascript_cookies") != first

    assert main([str(db), "--overwrite"]) == 0
    assert _dump(db, "javascript_cookies") == first
    assert _dump(db, "storage_changes") == changes


@pytest.mark.pyonly
def test_sqlite_schema_is_the_old_one(db: Path) -> None:
    assert main([str(db)]) == 0
    columns = db_utils.query_db(
        db, "PRAGMA table_info(javascript_cookies)", as_tuple=True
    )
    assert [(name, type_) for _, name, type_, *_ in columns] == [
        ("id", "INTEGER"),
        ("browser_id", "INTEGER"),
        ("visit_id", "INTEGER"),
        ("extension_session_uuid", "TEXT"),
        ("event_ordinal", "INTEGER"),
        ("record_type", "TEXT"),
        ("change_cause", "TEXT"),
        ("expiry", "DATETIME"),
        ("is_http_only", "INTEGER"),
        ("is_host_only", "INTEGER"),
        ("is_session", "INTEGER"),
        ("host", "TEXT"),
        ("is_secure", "INTEGER"),
        ("name", "TEXT"),
        ("path", "TEXT"),
        ("value", "TEXT"),
        ("same_site", "TEXT"),
        ("first_party_domain", "TEXT"),
        ("store_id", "STRING"),
        ("time_stamp", "DATETIME"),
    ]


@pytest.mark.pyonly
def test_sqlite_separate_output(db: Path, tmp_path: Path) -> None:
    before = db.read_bytes()
    output = tmp_path / "cookies.sqlite"
    assert main([str(db), "--output", str(output)]) == 0
    assert main([str(db), "--output", str(output)]) == 1
    assert main([str(db), "--output", str(output), "--overwrite"]) == 0
    assert len(_dump(output, "javascript_cookies")) == len(REBUILT)
    assert db.read_bytes() == before


@pytest.mark.pyonly
def test_database_without_storage_changes(tmp_path: Path) -> None:
    db = tmp_path / "old.sqlite"
    with sqlite3.connect(db) as con:
        con.execute(SQL_TABLE)
    con.close()
    assert main([str(db), "--overwrite"]) == 1
    assert _dump(db, "javascript_cookies") == []
    assert main([str(tmp_path / "missing.sqlite")]) == 1
    assert main([str(tmp_path)]) == 1
    assert main([str(db), "--output", str(tmp_path / "new.sqlite")]) == 1
    assert not (tmp_path / "new.sqlite").exists()


@pytest.mark.pyonly
def test_old_database_keeps_its_cookies(tmp_path: Path) -> None:
    db = tmp_path / "crawl-data.sqlite"
    with sqlite3.connect(db) as con:
        con.execute(SQL_TABLE)
        con.execute(
            "INSERT INTO javascript_cookies(browser_id, visit_id, name) "
            "VALUES (1, 2, 'recorded before')"
        )
    con.close()
    old = _dump(db, "javascript_cookies")
    asyncio.run(_store(SQLiteStorageProvider(db)))
    assert _dump(db, "javascript_cookies") == old
    assert len(_dump(db, "storage_changes")) == len(CHANGES)


@pytest.mark.pyonly
def test_parquet_rerun_and_output(tmp_path: Path) -> None:
    asyncio.run(_store(LocalArrowProvider(tmp_path)))
    changes = ParquetDataset(tmp_path / "storage_changes").read()
    assert main([str(tmp_path)]) == 0
    assert main([str(tmp_path)]) == 1
    assert main([str(tmp_path), "--overwrite"]) == 0
    assert main([str(tmp_path), "--output", str(tmp_path / "out")]) == 0

    assert ParquetDataset(tmp_path / "storage_changes").read().equals(changes)
    for root in (tmp_path, tmp_path / "out"):
        table = ParquetDataset(root / "javascript_cookies").read()
        assert table.schema.equals(PARQUET_SCHEMA)
        rows = table.to_pylist()
        columns = ("record_type", "change_cause", "value", "event_ordinal")
        in_visit = [r for r in rows if r["visit_id"] == 7]
        assert [tuple(r[c] for c in columns) for r in in_visit] == REBUILT
        assert len([r for r in rows if r["visit_id"] == INVALID_VISIT_ID]) == 1
        assert all(r["is_http_only"] is True for r in rows)
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "javascript_cookies",
        "out",
        "storage_changes",
    ]


@pytest.mark.pyonly
def test_output_of_the_wrong_kind(
    db: Path, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    parquet = tmp_path / "parquet"
    parquet.mkdir()
    asyncio.run(_store(LocalArrowProvider(parquet)))
    before = db.read_bytes()
    assert main([str(parquet), "--output", str(db)]) == 1
    assert "is a file" in capsys.readouterr().err
    assert db.read_bytes() == before
    assert main([str(db), "--output", str(parquet)]) == 1
    assert "is a directory" in capsys.readouterr().err
