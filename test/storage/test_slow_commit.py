"""A commit that hangs, here because another connection reads the database"""

import asyncio
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from queue import Queue
from typing import Any, List

import pytest

from openwpm.command_sequence import CommandSequence
from openwpm.commands.types import BaseCommand
from openwpm.config import BrowserParamsInternal, ManagerParamsInternal
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.storage.storage_controller import (
    ACTION_TYPE_FINALIZE,
    DataSocket,
    StorageController,
    VisitState,
)
from openwpm.storage.storage_providers import TableName
from openwpm.task_manager import TaskManager
from openwpm.types import BrowserId, VisitId

from ..conftest import FullConfig
from ..utilities import ServerUrls
from .test_confirm_visit import Storage

HISTORY = TableName("crawl_history")
COMMIT_TIMEOUT = 5  # seconds, the default of sqlite3.connect


def block_commits(db: Path) -> sqlite3.Connection:
    """Until the returned connection is closed"""
    reader = sqlite3.connect(db)
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM crawl_history").fetchall()
    return reader


@pytest.mark.pyonly
@pytest.mark.parametrize("commit", [True, False])
def test_storage_reads_during_a_commit(tmp_path: Path, commit: bool) -> None:
    """Without a commit, SQLite must not write what exceeds its cache"""
    db = tmp_path / "crawl.sqlite"
    storage = Storage(SQLiteStorageProvider(db), tmp_path)
    browser = storage.connect("Browser-2")
    storage.sock.store_record(HISTORY, VisitId(1), {"browser_id": 1})

    def send() -> None:
        for _ in range(30):
            row = {"browser_id": 2, "arguments": "x" * 1_000_000}
            browser.store_record(HISTORY, VisitId(2), row)

    with ThreadPoolExecutor(1) as executor, closing(block_commits(db)):
        if commit:
            storage.browser.finalize_visit_id(VisitId(1), True)
            time.sleep(0.2)
        executor.submit(send).result(timeout=COMMIT_TIMEOUT - 2)

    if not commit:
        storage.browser.finalize_visit_id(VisitId(1), True)
    browser.finalize_visit_id(VisitId(2), True)
    for i in (1, 2):
        state = storage.sock.confirm_visit(VisitId(i), BrowserId(i)).state
        assert state is VisitState.SAVED
    with closing(sqlite3.connect(db)) as con:
        rows = con.execute("SELECT visit_id FROM crawl_history ORDER BY rowid")
        assert [row[0] for row in rows] == [1] + [2] * 30
    browser.close()
    storage.shutdown()


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_cancelled_flush_ends_before_the_next_write(tmp_path: Path) -> None:
    """Shutdown cancels the periodic flush"""
    db = tmp_path / "crawl.sqlite"
    provider = SQLiteStorageProvider(db)
    await provider.init()
    controller = StorageController(provider, None, Queue(), Queue(), Queue())
    await controller.store_record(HISTORY, VisitId(1), {"browser_id": 1, "visit_id": 1})
    await asyncio.wait(controller.store_record_tasks[VisitId(1)])
    with closing(block_commits(db)):
        flush = asyncio.create_task(provider.flush_cache())
        await asyncio.sleep(0.1)
        flush.cancel()
        write = asyncio.create_task(
            provider.store_record(HISTORY, VisitId(1), {"browser_id": 1})
        )
        await asyncio.sleep(0.1)
        assert not write.done()
    await write
    finalize = {"action": ACTION_TYPE_FINALIZE, "success": True}
    await controller._handle_meta(VisitId(1), finalize)
    controller._report_completed_visits()
    assert controller.completion_queue.get(timeout=5) == (1, True)
    await provider.shutdown()


class RecordDuringCommit(BaseCommand):
    def __init__(self, db: Path) -> None:
        self.db = db

    def execute(
        self,
        webdriver: Any,
        browser_params: BrowserParamsInternal,
        manager_params: ManagerParamsInternal,
        extension_socket: Any,
    ) -> None:
        assert manager_params.storage_controller_address is not None
        sock = DataSocket(manager_params.storage_controller_address, "Test")
        sock.store_record(HISTORY, VisitId(1), {"browser_id": 1})
        with closing(block_commits(self.db)):
            sock.finalize_visit_id(VisitId(1), True)
            webdriver.execute_script("""
                for (let i = 0; i < 400; i++) {
                    localStorage.getItem(i + "x".repeat(10000));
                }
                """)
            time.sleep(COMMIT_TIMEOUT - 1.5)
        sock.close()


def test_browser_stays_connected_during_a_commit(
    default_params: FullConfig, xpi: None, server: ServerUrls
) -> None:
    """Another client's: a browser waits for the end of its own visit's commit"""
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    browser_params[0].js_instrument = True
    browser_params[0].prefs["network.tcp.user_timeout"] = 1  # second
    db = manager_params.data_directory / "crawl-data.sqlite"
    results: List[bool] = []
    with TaskManager(
        manager_params, browser_params[:1], SQLiteStorageProvider(db), None
    ) as manager:
        sequence = CommandSequence(
            f"{server.base}/simple_a.html", callback=results.append
        )
        sequence.get()
        sequence.append_command(RecordDuringCommit(db), timeout=30)
        manager.execute_command_sequence(sequence)
    assert results == [True]
    with closing(sqlite3.connect(db)) as con:
        (calls,) = con.execute(
            "SELECT count(*) FROM javascript WHERE symbol LIKE '%getItem'"
        ).fetchone()
    assert calls == 400
