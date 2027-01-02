import asyncio
import base64
import contextlib
import fcntl
import gzip
import io
import logging
import queue
import socket
import sqlite3
import struct
import time
from asyncio import Task
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock

import pandas as pd
import pyarrow.parquet as pq
import pytest
from multiprocess import Queue
from pandas.testing import assert_frame_equal
from pyarrow import Table

from openwpm.mp_logger import MPLogger
from openwpm.storage import arrow_storage, storage_controller
from openwpm.storage.arrow_storage import ArrowProvider
from openwpm.storage.in_memory_storage import (
    MemoryArrowProvider,
    MemoryStructuredProvider,
)
from openwpm.storage.leveldb import LevelDbProvider
from openwpm.storage.local_storage import LocalArrowProvider, LocalGzipProvider
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.storage.storage_controller import (
    ACTION_TYPE_FINALIZE,
    INVALID_VISIT_ID,
    SHUTDOWN_SIGNAL,
    DataSocket,
    StorageController,
    StorageControllerHandle,
    VisitState,
)
from openwpm.storage.storage_providers import StructuredStorageProvider, TableName
from openwpm.types import BrowserId, VisitId
from openwpm.utilities import db_utils
from openwpm.utilities.multiprocess_utils import Process
from test.storage.fixtures import dt_test_values


def test_startup_and_shutdown(mp_logger: MPLogger, test_values: dt_test_values) -> None:
    test_table, visit_ids = test_values
    structured = MemoryStructuredProvider()
    with StorageControllerHandle(structured, None) as controller_handle:
        cs = controller_handle.sock
        for table, data in test_table.items():
            visit_id = data["visit_id"]
            cs.store_record(
                table, visit_id, data
            )  # cloning to avoid the modifications in store_record

        for visit_id in visit_ids:
            cs.finalize_visit_id(visit_id, True)

    handle = structured.handle
    handle.poll_queue()
    for table, data in test_table.items():
        if data["visit_id"] == INVALID_VISIT_ID:
            del data["visit_id"]
        assert handle.storage[table] == [data]


def test_arrow_provider(mp_logger: MPLogger, test_values: dt_test_values) -> None:
    test_table, visit_ids = test_values
    structured = MemoryArrowProvider()
    controller_handle = StorageControllerHandle(structured, None)
    controller_handle.launch()
    cs = controller_handle.sock

    for table, data in test_table.items():
        visit_id = data["visit_id"]
        cs.store_record(table, visit_id, data)

    for visit_id in visit_ids:
        cs.finalize_visit_id(visit_id, True)
    controller_handle.shutdown()

    handle = structured.handle
    handle.poll_queue()
    for table, data in test_table.items():
        t1 = handle.storage[table][0].to_pandas()
        if data["visit_id"] == INVALID_VISIT_ID:
            del data["visit_id"]
        t2 = pd.DataFrame({k: [v] for k, v in data.items()})
        # Since t2 doesn't get created schema the inferred types are different
        assert_frame_equal(t1, t2, check_dtype=False)


@pytest.mark.pyonly
def test_unencodable_string_is_stored(mp_logger: MPLogger, tmp_path: Path) -> None:
    """A lone surrogate (e.g. from a page-chosen JS string) cannot be encoded as
    UTF-8. Neither it nor the records after it may be lost."""
    db = tmp_path / "crawl-data.sqlite"
    controller_handle = StorageControllerHandle(SQLiteStorageProvider(db), None)
    controller_handle.launch()
    cs = controller_handle.sock
    for visit_id, call_stack in [(1, "lone\ud800name"), (2, "after")]:
        cs.store_record(
            TableName("callstacks"),
            VisitId(visit_id),
            {"request_id": 1, "browser_id": 1, "call_stack": call_stack},
        )
        cs.finalize_visit_id(VisitId(visit_id), True)
    controller_handle.shutdown()

    rows = db_utils.query_db(
        db, "SELECT visit_id, call_stack FROM callstacks ORDER BY visit_id"
    )
    assert [tuple(row) for row in rows] == [(1, "lone\ufffdname"), (2, "after")]


@pytest.mark.pyonly
@pytest.mark.parametrize("provider", ["sqlite", "arrow"])
def test_records_after_finalize(
    mp_logger: MPLogger, tmp_path: Path, provider: str
) -> None:
    """The first finalize decides a visit's outcome. Later records are stored,
    but neither they nor a second finalize may mark or complete it again."""
    db = tmp_path / "crawl.sqlite"
    structured: StructuredStorageProvider = (
        SQLiteStorageProvider(db)
        if provider == "sqlite"
        else LocalArrowProvider(tmp_path)
    )
    # visit_id -> (success of the first finalize, whether a second one follows)
    visits = {
        VisitId(1): (True, False),
        VisitId(2): (True, True),
        VisitId(3): (False, False),
        VisitId(4): (False, True),
    }
    table = TableName("crawl_history")
    controller_handle = StorageControllerHandle(structured, None)
    controller_handle.launch()
    assert controller_handle.listener_address is not None
    first_sock = controller_handle.sock
    late_sock = DataSocket(controller_handle.listener_address, "Late")
    for visit_id, (success, _) in visits.items():
        first_sock.store_record(table, visit_id, {"browser_id": 1, "command": "early"})
        first_sock.finalize_visit_id(visit_id, success)
    # Let the finalizes overtake the records on the other socket.
    time.sleep(1)
    for visit_id, (success, second_finalize) in visits.items():
        late_sock.store_record(table, visit_id, {"browser_id": 1, "command": "late"})
        if second_finalize:
            late_sock.finalize_visit_id(visit_id, not success)
    late_sock.close()
    controller_handle.shutdown()

    completed = controller_handle.get_new_completed_visits()
    assert sorted(completed) == [(1, True), (2, True), (3, False), (4, False)]
    if provider == "sqlite":
        with sqlite3.connect(db) as con:
            history = con.execute("SELECT visit_id, command FROM crawl_history")
            rows = history.fetchall()
            incomplete = [v for (v,) in con.execute("SELECT * FROM incomplete_visits")]
    else:
        history = pq.read_table(tmp_path / "crawl_history").to_pydict()
        rows = list(zip(history["visit_id"], history["command"]))
        incomplete_visits = pq.read_table(tmp_path / "incomplete_visits")
        incomplete = incomplete_visits.column("visit_id").to_pylist()
    assert sorted(rows) == [(v, c) for v in visits for c in ("early", "late")]
    assert sorted(incomplete) == [3, 4]


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_completion_waits_for_late_records(mp_logger: MPLogger) -> None:
    """The visit's first records are written before its late ones arrive. Its
    completion must wait until those are written too."""
    provider = MemoryArrowProvider()
    await provider.init()
    controller = StorageController(provider, None, Queue(), Queue(), Queue())
    visit_id = VisitId(1000)
    row = {"browser_id": 1, "visit_id": visit_id}
    table = TableName("crawl_history")
    await controller.store_record(table, visit_id, {**row, "command": "early"})
    await controller._handle_meta(
        visit_id, {"action": ACTION_TYPE_FINALIZE, "success": True}
    )
    await provider.flush_cache()
    for i in range(100):
        await controller.store_record(table, visit_id, {**row, "command": f"late{i}"})
    await asyncio.gather(*controller._late_flush_tasks)
    # A backlog is one batch, not one per record.
    assert [b.num_rows for b in provider._batches[table]] == [100]
    ((_, token, success),) = controller.finalize_tasks
    assert success
    assert token is not None and not token.done()
    await provider.flush_cache()
    await asyncio.sleep(0)
    assert token.done()


COOKIE_CHANGE = {"storage_type": "cookie", "operation": "set", "time_stamp": "now"}


@pytest.mark.pyonly
@pytest.mark.asyncio
@pytest.mark.parametrize("config_finalized", [True, False])
@pytest.mark.parametrize("provider", ["sqlite", "arrow"])
async def test_records_between_visits_are_kept(
    mp_logger: MPLogger,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    provider: str,
    config_finalized: bool,
) -> None:
    """The extension sends visit_id -1 while no visit is active"""
    monkeypatch.setattr(storage_controller, "FINALIZED_VISIT_MEMORY", 1)
    db = tmp_path / "crawl.sqlite"
    structured: StructuredStorageProvider = (
        SQLiteStorageProvider(db)
        if provider == "sqlite"
        else LocalArrowProvider(tmp_path)
    )
    await structured.init()
    controller = StorageController(structured, None, Queue(), Queue(), Queue())
    finalize = {"action": ACTION_TYPE_FINALIZE, "success": True}

    async def store(table: str, visit_id: int, **data: Any) -> None:
        await controller.store_record(
            TableName(table),
            VisitId(visit_id),
            {"browser_id": 1, "visit_id": visit_id, **data},
        )

    await store("crawl", -1, task_id=1, browser_params="{}")
    if config_finalized:
        await controller._handle_meta(INVALID_VISIT_ID, finalize)
    for visit_id in (1, 2):
        await store("site_visits", visit_id, site_url="https://example.com")
        await store("callstacks", visit_id, request_id=visit_id)
        await controller._handle_meta(VisitId(visit_id), finalize)
    for request_id in (3, 4):
        await store("callstacks", -1, request_id=request_id)
    await store("storage_changes", -1, **COOKIE_CHANGE)
    if config_finalized:
        # Stored during the crawl, not only at shutdown.
        await asyncio.gather(*controller._late_flush_tasks)
        assert INVALID_VISIT_ID not in controller.store_record_tasks
    await controller.shutdown(asyncio.create_task(controller.update_completion_queue()))

    problems = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(problems) == 2
    assert "callstacks" in problems[0]
    assert "storage_changes" in problems[1]

    with sqlite3.connect(db if provider == "sqlite" else ":memory:") as con:
        if provider == "arrow":
            assert not (tmp_path / "incomplete_visits").exists()
            for table in ("crawl", "site_visits", "callstacks", "storage_changes"):
                pq.read_table(tmp_path / table).to_pandas().to_sql(table, con)
        else:
            assert not con.execute("SELECT * FROM incomplete_visits").fetchall()
        callstacks = con.execute("SELECT visit_id, request_id FROM callstacks")
        assert sorted(callstacks) == [(-1, 3), (-1, 4), (1, 1), (2, 2)]
        cookies = con.execute("SELECT visit_id FROM storage_changes")
        assert cookies.fetchall() == [(-1,)]
        assert con.execute("SELECT browser_id FROM crawl").fetchall() == [(1,)]
        # The join analyses use to attribute records to sites
        joined = con.execute(
            "SELECT request_id FROM callstacks JOIN site_visits USING (visit_id)"
        )
        assert sorted(joined) == [(1,), (2,)]


FINALIZE = {"action": ACTION_TYPE_FINALIZE, "success": True}


@pytest.mark.pyonly
@pytest.mark.asyncio
@pytest.mark.parametrize("bad_request_id", [None, 2**70])
async def test_bad_record_does_not_affect_later_flushes(
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    bad_request_id: Any,
) -> None:
    """visit_id -1 is flushed repeatedly, so a record that cannot be converted
    must neither block nor repeat the rows around it."""
    provider = LocalArrowProvider(tmp_path)
    await provider.init()
    controller = StorageController(provider, None, Queue(), Queue(), Queue())

    async def store(table: str, **data: Any) -> None:
        await controller.store_record(
            TableName(table),
            INVALID_VISIT_ID,
            {"browser_id": 1, "visit_id": INVALID_VISIT_ID, **data},
        )

    await store("crawl", task_id=1, browser_params="{}")
    await controller._handle_meta(INVALID_VISIT_ID, FINALIZE)
    # One flush with a good table before and after the bad one
    await store("storage_changes", **COOKIE_CHANGE)
    await store("callstacks", request_id=bad_request_id)
    await store("crawl_history", command="good")
    await asyncio.gather(*controller._late_flush_tasks, return_exceptions=True)
    for request_id in range(3):
        await store("callstacks", request_id=request_id)
        await asyncio.gather(*controller._late_flush_tasks, return_exceptions=True)
    await provider.flush_cache()

    assert pq.read_table(tmp_path / "storage_changes").num_rows == 1
    assert pq.read_table(tmp_path / "crawl_history").num_rows == 1
    callstacks = pq.read_table(tmp_path / "callstacks")
    assert sorted(callstacks["request_id"].to_pylist()) == [0, 1, 2]
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "Lost data of visit_id -1" in errors[0]
    assert "Lost 1 records for table callstacks" in caplog.text


@pytest.mark.pyonly
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_table, bad_data", [("callstacks", {"request_id": None}), ("no_schema", {})]
)
async def test_bad_record_does_not_abort_shutdown(
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    bad_table: str,
    bad_data: Dict[str, Any],
) -> None:
    provider = LocalArrowProvider(tmp_path)
    await provider.init()
    controller = StorageController(provider, None, Queue(), Queue(), Queue())
    visit_ids = [VisitId(i) for i in range(1, 6)]
    for visit_id in visit_ids:
        row = {"browser_id": 1, "visit_id": visit_id}
        # Not bad_table: a good batch there would hide a bad one
        await controller.store_record(TableName("crawl_history"), visit_id, row)
        await controller._handle_meta(visit_id, FINALIZE)
    pending = VisitId(6)
    await controller.store_record(
        TableName(bad_table),
        pending,
        {"browser_id": 1, "visit_id": pending, **bad_data},
    )
    await controller.shutdown(asyncio.create_task(controller.update_completion_queue()))

    history = pq.read_table(tmp_path / "crawl_history")
    assert sorted(history["visit_id"].to_pylist()) == visit_ids
    incomplete = pq.read_table(tmp_path / "incomplete_visits")
    assert incomplete["visit_id"].to_pylist() == [pending]
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "Lost" in errors[0]


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_custom_table_without_visit_id(tmp_path: Path) -> None:
    db = tmp_path / "crawl.sqlite"
    provider = SQLiteStorageProvider(db)
    await provider.init()
    provider.execute_statement("CREATE TABLE custom (note TEXT)")
    controller = StorageController(provider, None, Queue(), Queue(), Queue())
    await controller.store_record(
        TableName("custom"),
        INVALID_VISIT_ID,
        {"visit_id": INVALID_VISIT_ID, "note": "kept"},
    )
    await controller.finalize_visit_id(INVALID_VISIT_ID, success=True)
    with sqlite3.connect(db) as con:
        assert con.execute("SELECT note FROM custom").fetchall() == [("kept",)]


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_shutdown_waits_for_late_flush(tmp_path: Path) -> None:
    """A late record still being stored when shutdown starts must be written,
    and must not mark its finalized visit incomplete."""
    storing = asyncio.Event()
    resume = asyncio.Event()

    class SlowProvider(LocalArrowProvider):
        async def store_record(
            self, table: TableName, visit_id: VisitId, record: Dict[str, Any]
        ) -> None:
            if record.get("command") == "late":
                storing.set()
                await resume.wait()
            await super().store_record(table, visit_id, record)

    provider = SlowProvider(tmp_path)
    await provider.init()
    controller = StorageController(provider, None, Queue(), Queue(), Queue())
    visit_id = VisitId(1)
    table = TableName("crawl_history")
    row = {"browser_id": 1, "visit_id": visit_id}
    await controller.store_record(table, visit_id, {**row, "command": "early"})
    await controller._handle_meta(visit_id, FINALIZE)
    await controller.store_record(table, visit_id, {**row, "command": "late"})
    await storing.wait()
    # The late flush has taken the record from store_record_tasks and awaits it.
    await asyncio.sleep(0)
    assert visit_id not in controller.store_record_tasks

    asyncio.get_running_loop().call_later(0.5, resume.set)
    completion_queue_task = asyncio.create_task(controller.update_completion_queue())
    await asyncio.wait_for(controller.shutdown(completion_queue_task), timeout=20)

    commands = pq.read_table(tmp_path / "crawl_history")["command"].to_pylist()
    assert sorted(commands) == ["early", "late"]
    assert not (tmp_path / "incomplete_visits").exists()
    assert controller.completion_queue.get(timeout=5) == (visit_id, True)
    assert controller.completion_queue.empty()


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_idle_flush_is_retried_after_failure(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(storage_controller, "BATCH_COMMIT_TIMEOUT", 0.1)
    attempts = []
    flushed = asyncio.Event()

    class FlakyProvider(MemoryArrowProvider):
        async def flush_cache(self, lock: Optional[asyncio.Lock] = None) -> None:
            attempts.append(time.monotonic())
            if len(attempts) < 3:
                raise OSError("503 SlowDown")
            flushed.set()

    controller = StorageController(FlakyProvider(), None, Queue(), Queue(), Queue())
    controller._last_record_received = time.time()
    idle_flush = asyncio.create_task(controller.save_batch_if_past_timeout())
    try:
        await asyncio.wait_for(flushed.wait(), timeout=5)
    finally:
        idle_flush.cancel()

    # Retries wait instead of spinning; allow for timer granularity.
    assert all(b - a > 0.09 for a, b in zip(attempts, attempts[1:]))
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 2
    assert "Failed to save current records" in errors[0]


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_record_during_an_idle_flush_gets_the_next_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(storage_controller, "BATCH_COMMIT_TIMEOUT", 0.1)
    second_flush = asyncio.Event()

    class SlowProvider(MemoryArrowProvider):
        flushes = 0

        async def flush_cache(self, lock: Optional[asyncio.Lock] = None) -> None:
            self.flushes += 1
            if self.flushes == 1:
                controller._last_record_received = long_ago  # One arrives
            else:
                second_flush.set()

    long_ago = 1.0
    controller = StorageController(SlowProvider(), None, Queue(), Queue(), Queue())
    controller._last_record_received = long_ago
    idle_flush = asyncio.create_task(controller.save_batch_if_past_timeout())
    try:
        await asyncio.wait_for(second_flush.wait(), timeout=5)
    finally:
        idle_flush.cancel()


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_completion_waits_for_late_record_being_stored(tmp_path: Path) -> None:
    """The first records are already written, so the visit's token is done, but
    a late record that was received is not stored yet."""
    resume = asyncio.Event()

    class SlowProvider(LocalArrowProvider):
        async def store_record(
            self, table: TableName, visit_id: VisitId, record: Dict[str, Any]
        ) -> None:
            if record.get("command") == "late":
                await resume.wait()
            await super().store_record(table, visit_id, record)

    provider = SlowProvider(tmp_path)
    await provider.init()
    controller = StorageController(provider, None, Queue(), Queue(), Queue())
    visit_id = VisitId(1)
    table = TableName("crawl_history")
    row = {"browser_id": 1, "visit_id": visit_id}
    await controller.store_record(table, visit_id, {**row, "command": "early"})
    await controller._handle_meta(visit_id, FINALIZE)
    await provider.flush_cache()
    await asyncio.sleep(0)
    ((_, token, _),) = controller.finalize_tasks
    assert token is not None and token.done()

    await controller.store_record(table, visit_id, {**row, "command": "late"})
    completion_queue_task = asyncio.create_task(controller.update_completion_queue())
    await asyncio.sleep(0.1)
    assert [v for v, _, _ in controller.finalize_tasks] == [visit_id]

    resume.set()
    await asyncio.wait_for(controller.shutdown(completion_queue_task), timeout=20)
    assert controller.completion_queue.get(timeout=5) == (visit_id, True)
    commands = pq.read_table(tmp_path / "crawl_history")["command"].to_pylist()
    assert sorted(commands) == ["early", "late"]


@pytest.mark.pyonly
def test_unread_statuses_do_not_block_exit(
    mp_logger: MPLogger, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(storage_controller, "STATUS_UPDATE_INTERVAL", 0.0001)
    provider = SQLiteStorageProvider(tmp_path / "crawl.sqlite")
    controller_handle = StorageControllerHandle(provider, None)
    pipe = controller_handle.status_queue._writer.fileno()
    fcntl.fcntl(pipe, fcntl.F_SETPIPE_SZ, 4096)
    controller_handle.launch()
    time.sleep(3)
    controller_handle.sock.close()
    controller_handle.shutdown_queue.put(SHUTDOWN_SIGNAL)
    process = controller_handle.storage_controller
    assert isinstance(process, Process)
    process.join(20)
    assert process.exitcode == 0


async def shut_down(controller: StorageController, visits: int) -> List[Any]:
    completion_queue_task = asyncio.create_task(controller.update_completion_queue())
    await asyncio.wait_for(controller.shutdown(completion_queue_task), timeout=20)
    return [controller.completion_queue.get(timeout=5) for _ in range(visits)]


@pytest.mark.pyonly
@pytest.mark.asyncio
@pytest.mark.parametrize("provider_name", ["sqlite", "arrow"])
async def test_visit_that_lost_a_record_is_incomplete(
    caplog: pytest.LogCaptureFixture, tmp_path: Path, provider_name: str
) -> None:
    db = tmp_path / "crawl.sqlite"
    provider: StructuredStorageProvider = (
        SQLiteStorageProvider(db)
        if provider_name == "sqlite"
        else LocalArrowProvider(tmp_path)
    )
    await provider.init()
    controller = StorageController(provider, None, Queue(), Queue(), Queue())

    async def store(visit_id: int, table: str = "callstacks", **data: Any) -> None:
        row = {"visit_id": visit_id, "browser_id": 1, **data}
        await controller.store_record(TableName(table), VisitId(visit_id), row)

    for visit_id in range(1, 5):
        await store(visit_id, request_id=visit_id)
    await store(2, request_id=2**70)
    await store(3, table="no_schema")
    for visit_id in range(1, 5):
        await controller._handle_meta(VisitId(visit_id), FINALIZE)
    for visit_id in (3, 4):  # After their finalize
        await store(visit_id, request_id=2**70)

    completed = await shut_down(controller, 4)
    assert sorted(completed) == [(1, True), (2, False), (3, False), (4, False)]
    if provider_name == "sqlite":
        with sqlite3.connect(db) as con:
            incomplete = [v for (v,) in con.execute("SELECT * FROM incomplete_visits")]
    else:
        table = pq.read_table(tmp_path / "incomplete_visits")
        incomplete = table["visit_id"].to_pylist()
    assert sorted(incomplete) == [2, 3, 4]
    assert "Lost 1 record for table no_schema" in caplog.text


@pytest.mark.pyonly
@pytest.mark.parametrize("provider_name", ["sqlite", "arrow"])
def test_files_are_saved_before_their_visit_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider_name: str
) -> None:
    class FlakyProvider(LevelDbProvider):
        async def flush_cache(self) -> None:
            if any(key == b"bad" for key in self.pending):
                raise OSError("No space left on device")
            await super().flush_cache()
            self.pending.clear()

        async def store_blob(
            self, filename: str, blob: bytes, overwrite: bool = False
        ) -> None:
            self.pending.append(filename.encode())
            await super().store_blob(filename, blob, overwrite)

        pending: List[bytes] = []

    monkeypatch.setattr(arrow_storage, "CACHE_SIZE", 0)
    provider: StructuredStorageProvider = (
        SQLiteStorageProvider(tmp_path / "crawl.sqlite")
        if provider_name == "sqlite"
        else LocalArrowProvider(tmp_path)
    )
    content = tmp_path / "content.ldb"
    handle = StorageControllerHandle(provider, FlakyProvider(content))
    handle.launch()
    for visit_id, content_hash in enumerate(("good", "bad"), start=1):
        blob = base64.b64encode(content_hash.encode()).decode()
        handle.sock.socket.send(("page_content", (blob, content_hash)))
        row = {"browser_id": 1, **COOKIE_CHANGE, "new_value_hash": content_hash}
        handle.sock.store_record(TableName("storage_changes"), VisitId(visit_id), row)
        handle.sock.finalize_visit_id(VisitId(visit_id), True)
    completed = [handle.completion_queue.get(timeout=20) for _ in range(2)]
    # Nothing can be made up for at the shutdown
    process = handle.storage_controller
    assert isinstance(process, Process)
    process.kill()
    process.join()
    assert completed == [(1, True), (2, False)]
    assert [key for key, _ in db_utils.get_content(content)] == [b"good"]


@pytest.mark.pyonly
def test_failed_message_does_not_end_the_connection(tmp_path: Path) -> None:
    class FlakyProvider(LocalGzipProvider):
        failed = False

        def _compress(self, blob: bytes) -> io.BytesIO:  # type: ignore[override]
            compressed = super()._compress(blob)
            if blob == b"bad" and not self.failed:
                self.failed = True
                compressed.close()  # Fails once the file is open
            return compressed

    handle = StorageControllerHandle(
        LocalArrowProvider(tmp_path), FlakyProvider(tmp_path)
    )
    handle.launch()
    sock = handle.sock
    sock.socket.send(5)  # Malformed, counts as a lost record of visit 1
    # Visit 3 refers to a file sent before
    for visit_id, content_hash, send in [
        (1, "good", True),
        (2, "bad", True),
        (3, "bad", False),
        (4, "other", True),
        (5, "bad", True),
    ]:
        if send:
            content = base64.b64encode(content_hash.encode()).decode()
            sock.socket.send(("page_content", (content, content_hash)))
        row = {"browser_id": 1, **COOKIE_CHANGE, "new_value_hash": content_hash}
        sock.store_record(TableName("storage_changes"), VisitId(visit_id), row)
        sock.finalize_visit_id(VisitId(visit_id), True)
    handle.shutdown()
    completed = handle.get_new_completed_visits()
    assert sorted(completed) == [
        (1, False),
        (2, False),
        (3, False),
        (4, True),
        (5, True),
    ]
    assert pq.read_table(tmp_path / "storage_changes").num_rows == 5
    for name in ("good", "bad", "other"):
        content = gzip.decompress((tmp_path / f"{name}.zip").read_bytes()).decode()
        assert content == name


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_interrupted_visit_with_a_bad_value_is_flushed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(arrow_storage, "CACHE_SIZE", 0)
    provider = LocalArrowProvider(tmp_path)
    await provider.init()
    controller = StorageController(provider, None, Queue(), Queue(), Queue())
    visit_id = VisitId(1)
    row = {"visit_id": visit_id, "browser_id": 1}
    await controller.store_record(TableName("crawl_history"), visit_id, {**row})
    bad_row = {**row, "request_id": 2**70}
    await controller.store_record(TableName("callstacks"), visit_id, bad_row)
    await controller._handle_meta(visit_id, {**FINALIZE, "success": False})

    ((_, token, _),) = controller.finalize_tasks
    assert token is not None
    for table in ("crawl_history", "incomplete_visits"):
        assert pq.read_table(tmp_path / table)["visit_id"].to_pylist() == [visit_id]


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_dict_in_a_hash_column(tmp_path: Path) -> None:
    provider = SQLiteStorageProvider(tmp_path / "crawl.sqlite")
    await provider.init()
    provider.execute_statement("CREATE TABLE custom (visit_id INTEGER, a_hash TEXT)")
    controller = StorageController(provider, None, Queue(), Queue(), Queue())
    row = {"visit_id": 1, "a_hash": {"sha256": "x"}}
    await controller.store_record(TableName("custom"), VisitId(1), row)
    await controller._handle_meta(VisitId(1), FINALIZE)
    assert await shut_down(controller, 1) == [(1, True)]


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_visit_finalized_during_shutdown_is_reported(
    tmp_path: Path,
) -> None:
    provider = SQLiteStorageProvider(tmp_path / "crawl.sqlite")
    await provider.init()
    controller = StorageController(provider, None, Queue(), Queue(), Queue())
    controller.shutdown_queue.put(SHUTDOWN_SIGNAL)
    await controller.should_shutdown()
    completion_queue_task = asyncio.create_task(controller.update_completion_queue())
    await asyncio.sleep(0)
    # Handlers go on until their clients have closed
    row = {"visit_id": 1, "browser_id": 1, "request_id": 1}
    await controller.store_record(TableName("callstacks"), VisitId(1), row)
    await controller._handle_meta(VisitId(1), FINALIZE)
    await asyncio.wait_for(controller.shutdown(completion_queue_task), timeout=20)
    assert controller.completion_queue.get(timeout=5) == (VisitId(1), True)


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_late_record_lost_during_the_finalize(tmp_path: Path) -> None:
    finalizing = asyncio.Event()
    resume = asyncio.Event()

    class BlockingProvider(SQLiteStorageProvider):
        async def finalize_visit_id(
            self, visit_id: VisitId, interrupted: bool = False
        ) -> None:
            if not finalizing.is_set():
                finalizing.set()
                await resume.wait()
            await super().finalize_visit_id(visit_id, interrupted)

    provider = BlockingProvider(tmp_path / "crawl.sqlite")
    await provider.init()
    controller = StorageController(provider, None, Queue(), Queue(), Queue())
    visit_id = VisitId(1)
    table = TableName("callstacks")
    row = {"visit_id": visit_id, "browser_id": 1}
    await controller.store_record(table, visit_id, {**row, "request_id": 1})
    finalize = asyncio.create_task(controller._handle_meta(visit_id, FINALIZE))
    await finalizing.wait()
    await controller.store_record(table, visit_id, {**row, "request_id": 2**70})
    await asyncio.gather(*controller._late_flush_tasks)
    resume.set()
    await finalize

    assert await shut_down(controller, 1) == [(visit_id, False)]


@pytest.mark.pyonly
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "next_call", ["store_record", "flush_cache", "finalize_visit_id"]
)
async def test_rollback_fails_all_visits_in_the_transaction(
    tmp_path: Path, next_call: str
) -> None:
    db = tmp_path / "crawl.sqlite"
    provider = SQLiteStorageProvider(db)
    await provider.init()
    controller = StorageController(provider, None, Queue(), Queue(), Queue())

    async def store(visit_id: int, site_url: str = "https://example.com") -> None:
        row = {"visit_id": visit_id, "browser_id": 1, "site_url": site_url}
        table = TableName("site_visits")
        await controller.store_record(table, VisitId(visit_id), row)
        await asyncio.wait(controller.store_record_tasks[VisitId(visit_id)])

    await store(1)
    await controller._handle_meta(VisitId(1), FINALIZE)
    await store(2)
    (pages,) = provider.db.execute("PRAGMA page_count").fetchone()
    provider.db.execute(f"PRAGMA max_page_count = {pages}")
    await store(3, site_url="x" * 10**7)
    assert not provider.db.in_transaction
    if next_call == "store_record":
        await store(4)
    elif next_call == "flush_cache":
        await provider.flush_cache()
    await controller._handle_meta(VisitId(2), FINALIZE)
    if next_call != "store_record":
        await store(4)
    for visit_id in (3, 4):
        await controller._handle_meta(VisitId(visit_id), FINALIZE)

    assert await shut_down(controller, 4) == [
        (1, True),
        (2, False),
        (3, False),
        (4, True),
    ]
    with sqlite3.connect(db) as con:
        saved = con.execute("SELECT visit_id FROM site_visits")
        assert sorted(saved) == [(1,), (4,)]
        incomplete = con.execute("SELECT * FROM incomplete_visits")
        assert sorted(incomplete) == [(2,), (3,)]


class FullDiskConnection(sqlite3.Connection):
    disk_full = False

    def commit(self) -> None:
        if self.disk_full:
            self.disk_full = False
            self.rollback()
            raise sqlite3.OperationalError("database or disk is full")
        super().commit()


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_rolled_back_commit_keeps_the_incomplete_entry(tmp_path: Path) -> None:
    db = tmp_path / "crawl.sqlite"
    provider = SQLiteStorageProvider(db)
    await provider.init()
    provider.db.close()
    connection = sqlite3.connect(
        db, factory=FullDiskConnection, check_same_thread=False
    )
    provider.db, provider.cur = connection, connection.cursor()
    controller = StorageController(provider, None, Queue(), Queue(), Queue())

    async def store(visit_id: int, request_id: int) -> None:
        row = {"visit_id": visit_id, "browser_id": 1, "request_id": request_id}
        await controller.store_record(TableName("callstacks"), VisitId(visit_id), row)
        await asyncio.wait(controller.store_record_tasks[VisitId(visit_id)])

    await store(2, request_id=1)
    await store(1, request_id=2)
    await controller._handle_meta(VisitId(1), FINALIZE)  # Commits both rows
    await store(2, request_id=3)
    connection.disk_full = True
    await controller._handle_meta(VisitId(2), {**FINALIZE, "success": False})

    assert await shut_down(controller, 2) == [(1, True), (2, False)]
    with sqlite3.connect(db) as con:
        saved = con.execute("SELECT visit_id, request_id FROM callstacks")
        assert sorted(saved) == [(1, 2), (2, 1)]
        assert list(con.execute("SELECT * FROM incomplete_visits")) == [(2,)]


@pytest.mark.pyonly
def test_shutdown_is_quick(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(storage_controller, "SHUTDOWN_TIMEOUT", 4)
    handle = StorageControllerHandle(LocalArrowProvider(tmp_path), None)
    handle.launch()
    assert handle.listener_address is not None
    sock = DataSocket(handle.listener_address, "Test")
    row = {"browser_id": 1}
    sock.store_record(TableName("crawl_history"), VisitId(1), {**row})
    sock.finalize_visit_id(VisitId(1), True)
    sock.store_record(TableName("crawl_history"), VisitId(2), {**row})
    sock.close()
    handle.shutdown()
    assert isinstance(handle.storage_controller, Process)
    assert handle.storage_controller.exitcode == 0
    assert handle.get_new_completed_visits() == [(1, True), (2, False)]


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_clients_waiting_at_shutdown_are_served(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    provider = LocalArrowProvider(tmp_path)
    controller = StorageController(provider, None, Queue(), Queue(), Queue())

    async def should_shutdown() -> None:
        # Without an await, so the server cannot accept the client before it ends
        sock = DataSocket(controller.status_queue.get(timeout=5), "Test")
        sock.store_record(TableName("crawl_history"), VisitId(1), {"browser_id": 1})
        sock.finalize_visit_id(VisitId(1), True)
        sock.close()

    monkeypatch.setattr(controller, "should_shutdown", should_shutdown)
    await asyncio.wait_for(controller._run(), timeout=20)
    assert pq.read_table(tmp_path / "crawl_history").num_rows == 1
    assert controller.completion_queue.get(timeout=5) == (1, True)


@pytest.mark.pyonly
@pytest.mark.asyncio
@pytest.mark.parametrize("can_connect", [True, False])
async def test_shutdown_goes_on_if_no_client_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    can_connect: bool,
) -> None:
    monkeypatch.setattr(storage_controller, "ACCEPT_TIMEOUT", 0.1)
    controller = StorageController(
        LocalArrowProvider(tmp_path), None, Queue(), Queue(), Queue()
    )
    with (
        socket.create_server(("127.0.0.1", 0), backlog=0) as never_accepts,
        socket.socket() as waiting_client,
    ):
        address = never_accepts.getsockname()
        if not can_connect:  # Another connection has to wait for this one
            waiting_client.connect(address)
        await asyncio.wait_for(controller._accept_waiting_clients(address), 5)
    assert "Clients may have been dropped" in caplog.text


@pytest.mark.pyonly
@pytest.mark.asyncio
@pytest.mark.parametrize("message_fails", [False, True])
async def test_connection_reset_is_logged_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    message_fails: bool,
) -> None:
    controller = StorageController(
        LocalArrowProvider(tmp_path), None, Queue(), Queue(), Queue()
    )
    connection: List[asyncio.StreamWriter] = []
    stored = asyncio.Event()
    ended = asyncio.Event()
    store_record = controller.store_record

    async def store_and_tell(*args: Any) -> None:
        await store_record(*args)
        stored.set()
        if message_fails:  # After the reset, so nothing reads from the client again
            with contextlib.suppress(ConnectionError):
                await connection[0].wait_closed()
            raise OSError("disk full")

    monkeypatch.setattr(controller, "store_record", store_and_tell)

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        connection.append(writer)
        try:
            await controller._handler(reader, writer)
        finally:
            ended.set()

    async with await asyncio.start_server(handle, "127.0.0.1") as server:
        client = DataSocket(server.sockets[0].getsockname(), "Test")
        client.store_record(TableName("crawl_history"), VisitId(1), {"browser_id": 1})
        await asyncio.wait_for(stored.wait(), 5)
        # Closing with a linger time of 0 resets the connection
        client.socket.sock.setsockopt(
            socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
        )
        client.close()
        await asyncio.wait_for(ended.wait(), 5)
        await asyncio.sleep(0)  # Lets asyncio report what the handler raised
    problems = [r for r in caplog.records if r.levelno >= logging.WARNING]
    messages = [r.getMessage() for r in problems]
    assert messages == ["Lost a message from Test"] * message_fails + [
        "The socket of Test was reset. Its last messages may be lost"
    ]
    assert problems[-1].exc_info is None


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_saved_visit_is_reported_if_the_last_flush_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    provider = SQLiteStorageProvider(tmp_path / "crawl-data.sqlite")
    await provider.init()
    controller = StorageController(provider, None, Queue(), Queue(), Queue())
    row = {"browser_id": 1, "visit_id": 1}
    await controller.store_record(TableName("crawl_history"), VisitId(1), row)
    await controller._handle_meta(VisitId(1), FINALIZE)

    async def flush_cache() -> None:
        raise sqlite3.OperationalError("database or disk is full")

    async def pause_between_reports() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(provider, "flush_cache", flush_cache)
    with pytest.raises(sqlite3.OperationalError):
        await controller.shutdown(asyncio.create_task(pause_between_reports()))
    provider.db.close()
    assert controller.completion_queue.get(timeout=5) == (1, True)


@pytest.mark.pyonly
def test_interrupt_ends_the_storage_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(storage_controller, "STATUS_UPDATE_INTERVAL", 0.1)
    handle = StorageControllerHandle(LocalArrowProvider(tmp_path), None)
    handle.launch()
    handle.get_status()  # From here on it waits for the shutdown signal
    process = handle.storage_controller
    assert isinstance(process, Process)
    process.interrupt()
    process.join(20)
    assert process.exitcode == 1


@pytest.mark.pyonly
def test_threads_can_share_a_data_socket(tmp_path: Path) -> None:
    db = tmp_path / "crawl.sqlite"
    handle = StorageControllerHandle(SQLiteStorageProvider(db), None)
    handle.launch()
    assert handle.listener_address is not None
    sock = DataSocket(handle.listener_address, "Test")

    def store_visit(visit_id: VisitId) -> None:
        row = {"browser_id": 1, "arguments": str(visit_id) * 10_000_000}
        sock.store_record(TableName("crawl_history"), visit_id, row)
        sock.finalize_visit_id(visit_id, True)

    visit_ids = [VisitId(i) for i in range(1, 9)]
    with ThreadPoolExecutor(len(visit_ids)) as executor:
        list(executor.map(store_visit, visit_ids))
    sock.close()
    handle.shutdown()
    assert sorted(handle.get_new_completed_visits()) == [(v, True) for v in visit_ids]
    rows = db_utils.query_db(db, "SELECT visit_id, arguments FROM crawl_history")
    assert {v: set(arguments) for v, arguments in rows} == {
        v: {str(v)} for v in visit_ids
    }


@pytest.mark.pyonly
@pytest.mark.asyncio
@pytest.mark.parametrize("flush_fails", [False, True])
@pytest.mark.parametrize("provider_name", ["sqlite", "arrow"])
async def test_lost_visit_event_leaves_the_visit_complete(
    tmp_path: Path, provider_name: str, flush_fails: bool
) -> None:
    db = tmp_path / "crawl.sqlite"
    provider: StructuredStorageProvider = (
        SQLiteStorageProvider(db)
        if provider_name == "sqlite"
        else LocalArrowProvider(tmp_path)
    )
    await provider.init()
    files = AsyncMock()
    controller = StorageController(provider, files, Queue(), Queue(), Queue())
    # Neither provider can store it
    bad = {"browser_id": 1, "duration_ms": {1}}

    async def store(visit_id: int, table: str, **data: Any) -> None:
        row = {"visit_id": visit_id, **data}
        await controller.store_record(TableName(table), VisitId(visit_id), row)

    # Before the finalize of visit 1, after that of visit 2
    await store(1, "callstacks", request_id=1, browser_id=1)
    await store(1, "visit_events", **bad)
    await store(2, "callstacks", request_id=2, browser_id=1)
    for visit_id in (1, 2):
        await controller._handle_meta(VisitId(visit_id), FINALIZE)
    if flush_fails:
        files.flush_cache.side_effect = [OSError, None]
    await store(2, "visit_events", **bad)

    completed = await shut_down(controller, 2)
    assert sorted(completed) == [(1, True), (2, True)]
    if provider_name == "sqlite":
        with sqlite3.connect(db) as con:
            assert not con.execute("SELECT * FROM incomplete_visits").fetchall()
    else:
        assert not (tmp_path / "incomplete_visits").exists()


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_visit_event_does_not_hold_the_completion(tmp_path: Path) -> None:
    provider = LocalArrowProvider(tmp_path)
    await provider.init()
    controller = StorageController(provider, None, Queue(), Queue(), Queue())
    visit_id, row = VisitId(1), {"visit_id": 1, "browser_id": 1}
    await controller.store_record(TableName("callstacks"), visit_id, {**row})
    await controller._handle_meta(visit_id, FINALIZE)
    reported = list(controller.finalize_tasks)
    await controller.store_record(TableName("visit_events"), visit_id, {**row})
    await asyncio.gather(*controller._late_flush_tasks)
    assert controller.finalize_tasks == reported
    await shut_down(controller, 1)


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_unwritable_visit_events_hold_up_no_other_table(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    provider = LocalArrowProvider(tmp_path)
    await provider.init()
    write_table = provider.write_table

    async def fail_events(table_name: TableName, *args: Any) -> None:
        if table_name == "visit_events":
            raise OSError
        await write_table(table_name, *args)

    monkeypatch.setattr(provider, "write_table", fail_events)
    visit_id, row = VisitId(1), {"visit_id": 1, "browser_id": 1}
    # The events first, as the other table must not wait behind them
    await provider.store_record(TableName("visit_events"), visit_id, {**row})
    await provider.store_record(
        TableName("callstacks"), visit_id, {**row, "request_id": 1}
    )
    token = await provider.finalize_visit_id(visit_id)

    await provider.flush_cache()

    await token
    assert (tmp_path / "callstacks").exists()


class EventFailingProvider(MemoryArrowProvider):
    """Raises on the first `failures` writes of visit_events"""

    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures = failures
        self.written: List[Tuple[str, int]] = []
        self.event_files: List[str] = []

    async def write_table(
        self, table_name: TableName, table: Table, basename_template: str
    ) -> None:
        if table_name == "visit_events":
            self.event_files.append(basename_template)
            if self.failures:
                self.failures -= 1
                raise OSError
        self.written.append((table_name, table.num_rows))


async def finalize_with_event(provider: ArrowProvider, visit_id: int) -> Task[None]:
    row = {"visit_id": visit_id, "browser_id": 1}
    await provider.store_record(TableName("visit_events"), VisitId(visit_id), {**row})
    await provider.store_record(
        TableName("callstacks"), VisitId(visit_id), {**row, "request_id": 1}
    )
    return await provider.finalize_visit_id(VisitId(visit_id))


def event_rows(provider: EventFailingProvider) -> List[int]:
    return [rows for table, rows in provider.written if table == "visit_events"]


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_visit_events_wait_until_their_file_is_stored() -> None:
    provider = EventFailingProvider(3)
    await provider.init()
    for visit_id in (1, 2, 3):
        token = await finalize_with_event(provider, visit_id)
        await provider.flush_cache()
        await token
        # One attempt per flush: none after a failed one
        assert len(provider.event_files) == visit_id

    await provider.flush_cache()

    # The file of visit 1, the same under each attempt, then the others
    assert len(set(provider.event_files[:4])) == 1
    assert event_rows(provider) == [1, 2]


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_no_events_file_is_begun_once_the_shutdown_has(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = EventFailingProvider(1)
    await provider.init()
    await finalize_with_event(provider, 1)
    await provider.flush_cache()
    write_table = provider.write_table

    async def shut_down_meanwhile(table_name: TableName, *args: Any) -> None:
        if table_name == "visit_events":
            provider.defer_optional_writes()
        await write_table(table_name, *args)

    monkeypatch.setattr(provider, "write_table", shut_down_meanwhile)
    await finalize_with_event(provider, 2)

    await provider.flush_cache()

    assert event_rows(provider) == [1]


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_only_waiting_visit_events_do_not_fill_the_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(arrow_storage, "CACHE_SIZE", 0)
    provider = EventFailingProvider(1)
    await provider.init()

    async def finalize_event(visit_id: int) -> None:
        row = {"visit_id": visit_id, "browser_id": 1}
        await provider.store_record(TableName("visit_events"), VisitId(visit_id), row)
        await provider.finalize_visit_id(VisitId(visit_id))

    await finalize_event(1)
    assert len(provider.event_files) == 1  # A full cache, which is flushed
    await finalize_event(2)

    assert len(provider.event_files) == 1


@pytest.mark.pyonly
@pytest.mark.asyncio
@pytest.mark.parametrize("hangs", [False, True])
async def test_visit_events_come_last_at_shutdown(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, hangs: bool
) -> None:
    monkeypatch.setattr(arrow_storage, "EVENTS_RETRY_PAUSE", 0)
    if hangs:
        monkeypatch.setattr(arrow_storage, "EVENTS_SHUTDOWN_LIMIT", 0)
    provider = EventFailingProvider(1)
    await provider.init()
    write_table, order = provider.write_table, []

    async def record(table_name: TableName, *args: Any) -> None:
        order.append(str(table_name))
        if table_name == "visit_events" and hangs:
            await asyncio.Event().wait()
        await write_table(table_name, *args)

    monkeypatch.setattr(provider, "write_table", record)
    files = AsyncMock()
    files.shutdown.side_effect = lambda: order.append("unstructured")
    controller = StorageController(provider, files, Queue(), Queue(), Queue())
    row = {"visit_id": 1, "browser_id": 1}
    for table in ("visit_events", "callstacks"):
        data = {**row, "request_id": 1} if table == "callstacks" else {**row}
        await controller.store_record(TableName(table), VisitId(1), data)
    await controller._handle_meta(VisitId(1), FINALIZE)

    assert await shut_down(controller, 1) == [(1, True)]

    # A failing one is tried again
    assert "cached entries for table visit_events" not in caplog.text
    attempts = 1 if hangs else 2
    assert order == ["callstacks", "unstructured"] + ["visit_events"] * attempts
    assert caplog.text.count("Lost 1 visit events") == (1 if hangs else 0)


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_waiting_visit_events_are_capped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(arrow_storage, "MAX_WAITING_EVENTS", 2)
    provider = EventFailingProvider(0)
    await provider.init()
    for visit_id in range(4):
        await finalize_with_event(provider, visit_id)

    await provider.flush_cache()

    assert ("visit_events", 2) in provider.written
    assert ("callstacks", 4) in provider.written
    assert caplog.text.count("Dropping visit events") == 1
    await provider.flush_optional()
    assert "Lost 2 visit events" in caplog.text


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_a_slow_write_of_visit_events_does_not_hold_the_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = EventFailingProvider(0)
    await provider.init()
    write_table, release = provider.write_table, asyncio.Event()

    async def block_events(table_name: TableName, *args: Any) -> None:
        if table_name == "visit_events":
            await release.wait()
        await write_table(table_name, *args)

    monkeypatch.setattr(provider, "write_table", block_events)
    token = await finalize_with_event(provider, 1)
    flush = asyncio.create_task(provider.flush_cache())

    for _ in range(10):
        await asyncio.sleep(0)

    assert token.done() and not flush.done()
    release.set()
    await flush


@pytest.mark.pyonly
@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", ["store_record", "finalize_visit_id"])
async def test_stuck_visit_event_holds_nothing_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, blocked: str
) -> None:
    provider = SQLiteStorageProvider(tmp_path / "crawl.sqlite")
    await provider.init()
    completed: queue.Queue = queue.Queue()
    controller = StorageController(provider, None, Queue(), completed, Queue())
    visit_id, row = VisitId(1), {"visit_id": 1, "browser_id": 1}
    await controller.store_record(
        TableName("callstacks"), visit_id, {**row, "request_id": 1}
    )
    await controller._handle_meta(visit_id, FINALIZE)
    release, call = asyncio.Event(), getattr(provider, blocked)

    async def block(*args: Any, **kwargs: Any) -> Any:
        await release.wait()
        return await call(*args, **kwargs)

    async def run_others() -> None:
        for _ in range(10):
            await asyncio.sleep(0)

    monkeypatch.setattr(provider, blocked, block)
    await controller.store_record(TableName("visit_events"), visit_id, {**row})
    await run_others()

    confirm = asyncio.create_task(
        controller._wait_for_visit(visit_id, BrowserId(1), asyncio.Event())
    )
    await run_others()
    assert confirm.done() and confirm.result() is VisitState.SAVED

    async def report_nothing() -> None:
        await release.wait()

    completion_queue_task = asyncio.create_task(report_nothing())
    shutdown = asyncio.create_task(controller.shutdown(completion_queue_task))
    await run_others()
    assert completed.get_nowait() == (1, True)
    release.set()
    await shutdown


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_report_counts_are_dropped_with_the_visit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(storage_controller, "FINALIZED_VISIT_MEMORY", 1)
    provider = LocalArrowProvider(tmp_path)
    await provider.init()
    controller = StorageController(provider, None, Queue(), Queue(), Queue())
    for visit_id in (VisitId(1), VisitId(2)):
        row = {"visit_id": visit_id, "browser_id": 1}
        await controller.store_record(TableName("callstacks"), visit_id, row)
        await controller._handle_meta(visit_id, FINALIZE)
    assert list(controller._visits) == [2]
    await shut_down(controller, 2)


# Announces a serialization that does not exist
UNKNOWN_FRAME = struct.pack(">Lc", 3, b"X") + b"abc"


def launch(tmp_path: Path) -> StorageControllerHandle:
    handle = StorageControllerHandle(LocalArrowProvider(tmp_path), None)
    handle.launch()
    return handle


def connect(handle: StorageControllerHandle, name: str) -> DataSocket:
    assert handle.listener_address is not None
    return DataSocket(handle.listener_address, name)


def visit(client: DataSocket, visit_id: int) -> None:
    client.store_record(
        TableName("crawl_history"), VisitId(visit_id), {"browser_id": 1}
    )
    client.finalize_visit_id(VisitId(visit_id), True)


@pytest.mark.pyonly
def test_disconnect_within_a_message(tmp_path: Path) -> None:
    handle = launch(tmp_path)
    broken = connect(handle, "Browser-2")
    broken.store_record(TableName("crawl_history"), VisitId(3), {"browser_id": 2})
    broken.socket.sock.sendall(struct.pack(">Lc", 100, b"j") + b"[")
    broken.socket.sock.settimeout(60)
    broken.socket.sock.shutdown(socket.SHUT_WR)
    assert broken.socket.sock.recv(1) == b""  # The controller is done with it

    browser = connect(handle, "Browser-1")
    visit(browser, 1)
    report = browser.confirm_visit(VisitId(1), BrowserId(1))
    assert report.state is VisitState.SAVED

    broken.close()
    browser.close()
    assert handle.shutdown() == 0
    assert sorted(handle.get_new_completed_visits()) == [(1, True), (3, False)]


@pytest.mark.pyonly
def test_unreadable_client_name_closes_the_connection(tmp_path: Path) -> None:
    handle = launch(tmp_path)
    assert handle.listener_address is not None
    with socket.create_connection(handle.listener_address, timeout=60) as stranger:
        stranger.sendall(UNKNOWN_FRAME)
        assert stranger.recv(1) == b""
    browser = connect(handle, "Browser-1")
    visit(browser, 1)
    browser.close()
    assert handle.shutdown() == 0
    assert handle.get_new_completed_visits() == [(1, True)]


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_shutdown_signals_each_file_it_stores(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    provider = LocalArrowProvider(tmp_path)
    await provider.init()
    controller = StorageController(provider, None, Queue(), Queue(), Queue())
    row = {"visit_id": 1, "browser_id": 1}
    await controller.store_record(TableName("crawl_history"), VisitId(1), {**row})
    await controller.store_record(TableName("site_visits"), VisitId(1), {**row})
    await controller._handle_meta(VisitId(1), FINALIZE)  # Writes no file yet
    write_table = provider.write_table
    signalled: List[bool] = []

    async def write(table_name: TableName, *args: Any) -> None:
        signalled.append(controller.progress.is_set())
        controller.progress.clear()
        await write_table(table_name, *args)

    monkeypatch.setattr(provider, "write_table", write)
    await shut_down(controller, 1)

    assert signalled == [False, True]
    assert controller.progress.is_set()
