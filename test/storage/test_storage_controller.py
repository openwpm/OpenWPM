import asyncio
import sqlite3
import time
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq
import pytest
from multiprocess import Queue
from pandas.testing import assert_frame_equal

from openwpm.mp_logger import MPLogger
from openwpm.storage.in_memory_storage import (
    MemoryArrowProvider,
    MemoryStructuredProvider,
)
from openwpm.storage.local_storage import LocalArrowProvider
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.storage.storage_controller import (
    ACTION_TYPE_FINALIZE,
    INVALID_VISIT_ID,
    DataSocket,
    StorageController,
    StorageControllerHandle,
)
from openwpm.storage.storage_providers import StructuredStorageProvider, TableName
from openwpm.types import VisitId
from openwpm.utilities import db_utils
from test.storage.fixtures import dt_test_values


def test_startup_and_shutdown(mp_logger: MPLogger, test_values: dt_test_values) -> None:
    test_table, visit_ids = test_values
    structured = MemoryStructuredProvider()
    controller_handle = StorageControllerHandle(structured, None)
    controller_handle.launch()
    assert controller_handle.listener_address is not None
    cs = DataSocket(controller_handle.listener_address, "Test")
    for table, data in test_table.items():
        visit_id = data["visit_id"]
        cs.store_record(
            table, visit_id, data
        )  # cloning to avoid the modifications in store_record

    for visit_id in visit_ids:
        cs.finalize_visit_id(visit_id, True)
    cs.close()
    controller_handle.shutdown()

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

    assert controller_handle.listener_address is not None
    cs = DataSocket(controller_handle.listener_address, "Test")

    for table, data in test_table.items():
        visit_id = data["visit_id"]
        cs.store_record(table, visit_id, data)

    for visit_id in visit_ids:
        cs.finalize_visit_id(visit_id, True)
    cs.close()
    controller_handle.shutdown()

    handle = structured.handle
    handle.poll_queue()
    for table, data in test_table.items():
        t1 = handle.storage[table][0].to_pandas().drop(columns=["instance_id"])
        if data["visit_id"] == INVALID_VISIT_ID:
            del data["visit_id"]
        t2 = pd.DataFrame({k: [v] for k, v in data.items()})
        # Since t2 doesn't get created schema the inferred types are different
        assert_frame_equal(t1, t2, check_dtype=False)


@pytest.mark.pyonly
def test_unencodable_string_is_stored(mp_logger: MPLogger, tmp_path: Path) -> None:
    """A lone surrogate (e.g. from a page-chosen JS string) cannot be encoded as
    UTF-8. It must not drop the producer's connection, losing later records."""
    db = tmp_path / "crawl-data.sqlite"
    controller_handle = StorageControllerHandle(SQLiteStorageProvider(db), None)
    controller_handle.launch()
    assert controller_handle.listener_address is not None
    cs = DataSocket(controller_handle.listener_address, "Test")
    for visit_id, call_stack in [(1, "lone\ud800name"), (2, "after")]:
        cs.store_record(
            TableName("callstacks"),
            VisitId(visit_id),
            {"request_id": 1, "browser_id": 1, "call_stack": call_stack},
        )
        cs.finalize_visit_id(VisitId(visit_id), True)
    cs.close()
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
    first_sock = DataSocket(controller_handle.listener_address, "First")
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
    first_sock.close()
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
