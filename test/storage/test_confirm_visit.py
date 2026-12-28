"""DataSocket.confirm_visit against a real storage controller process"""

import asyncio
import base64
import json
import sqlite3
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from select import select
from threading import Timer
from typing import Any, Callable, Dict, Iterator, List

import pytest

from openwpm.errors import StorageConnectionError
from openwpm.storage import storage_controller
from openwpm.storage.local_storage import LocalArrowProvider, LocalGzipProvider
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.storage.storage_controller import (
    RECORD_TYPE_CONTENT,
    DataSocket,
    StorageControllerHandle,
    VisitState,
)
from openwpm.storage.storage_providers import StructuredStorageProvider, TableName
from openwpm.types import BrowserId, VisitId
from openwpm.utilities.multiprocess_utils import Process

pytestmark = pytest.mark.pyonly

BROWSER = BrowserId(1)
VISIT = VisitId(1)
HISTORY = TableName("crawl_history")


CHECK_INTERVAL = 0.3
SLOW = 5 * CHECK_INTERVAL  # Longer than a browser may be silent


class SlowContents(LocalGzipProvider):
    async def store_blob(self, *args: Any, **kwargs: Any) -> None:
        await asyncio.sleep(SLOW)
        await super().store_blob(*args, **kwargs)


class SlowRecords(StructuredStorageProvider):
    """Stores a record after its "delay", or loses it then if "lose" is set"""

    async def store_record(
        self, table: TableName, visit_id: VisitId, record: Dict[str, Any]
    ) -> None:
        if "delay" in record:
            await asyncio.sleep(record.pop("delay"))
        if record.pop("lose", False):
            raise OSError("The disk is gone")
        await super().store_record(table, visit_id, record)  # type: ignore[safe-super]


class SlowSQLite(SlowRecords, SQLiteStorageProvider):
    pass


class SlowArrow(SlowRecords, LocalArrowProvider):
    pass


class Storage:
    def __init__(self, structured: StructuredStorageProvider, contents: Path) -> None:
        self.handle = StorageControllerHandle(structured, SlowContents(contents))
        self.handle.launch()
        self.browser = self.connect(f"Browser-{BROWSER}")
        self.sock = self.connect("BrowserManagerHandle-1")

    def connect(self, name: str) -> DataSocket:
        assert self.handle.listener_address is not None
        return DataSocket(self.handle.listener_address, name)

    def shutdown(self) -> List[Any]:
        self.browser.close()
        self.sock.close()
        self.handle.shutdown()
        return self.handle.get_new_completed_visits()


@pytest.fixture(params=["sqlite", "arrow"])
def storage(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Storage]:
    monkeypatch.setattr(storage_controller, "SILENT_CHECK_INTERVAL", CHECK_INTERVAL)
    structured: StructuredStorageProvider = (
        SlowSQLite(tmp_path / "crawl.sqlite")
        if request.param == "sqlite"
        else SlowArrow(tmp_path)
    )
    storage = Storage(structured, tmp_path)
    yield storage
    process = storage.handle.storage_controller
    assert isinstance(process, Process)
    process.kill()
    process.join()


def test_visit_is_saved(storage: Storage, tmp_path: Path) -> None:
    storage.browser.store_record(HISTORY, VISIT, {"browser_id": BROWSER})
    storage.browser.finalize_visit_id(VISIT, True)
    # The handle's last row comes after the browser has finalized the visit
    storage.sock.store_record(HISTORY, VISIT, {"browser_id": BROWSER})
    assert storage.sock.confirm_visit(VISIT, BROWSER).state is VisitState.SAVED
    if (tmp_path / "crawl.sqlite").exists():
        with sqlite3.connect(tmp_path / "crawl.sqlite") as db:
            rows = db.execute("SELECT visit_id FROM crawl_history").fetchall()
        assert rows == [(VISIT,)] * 2
    assert storage.shutdown() == [(VISIT, True)]


def test_question_before_the_end_of_the_visit(storage: Storage) -> None:
    storage.browser.store_record(HISTORY, VISIT, {"browser_id": BROWSER})
    Timer(0.2, storage.browser.finalize_visit_id, (VISIT, True)).start()
    assert storage.sock.confirm_visit(VISIT, BROWSER).state is VisitState.SAVED


def test_answer_comes_with_the_finalize(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not only at the next check. One quick answer is enough on a busy host."""
    monkeypatch.setattr(storage_controller, "CONFIRM_TIMEOUT", CHECK_INTERVAL / 2)
    states = []
    for visit_id in map(VisitId, range(1, 11)):
        storage.browser.store_record(HISTORY, visit_id, {"browser_id": BROWSER})
        Timer(0.02, storage.browser.finalize_visit_id, (visit_id, True)).start()
        states.append(storage.sock.confirm_visit(visit_id, BROWSER).state)
    assert VisitState.SAVED in states


@pytest.mark.parametrize("sender", ["browser", "sock"])
def test_answer_waits_for_records_being_stored(storage: Storage, sender: str) -> None:
    """The browser's when it finalizes the visit, the handle's after that"""
    storage.sock.store_record(HISTORY, VISIT, {"browser_id": BROWSER})
    lost = {"browser_id": BROWSER, "delay": 0.5, "lose": True}
    if sender == "browser":
        storage.browser.store_record(HISTORY, VISIT, lost)
        storage.browser.finalize_visit_id(VISIT, True)
    else:
        storage.browser.finalize_visit_id(VISIT, True)
        time.sleep(0.2)
        storage.sock.store_record(HISTORY, VISIT, lost)
    time.sleep(0.2)  # The question comes while the record is being stored
    assert storage.sock.confirm_visit(VISIT, BROWSER).state is VisitState.LOST


def test_late_answer_is_not_the_next_one(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage.browser.store_record(HISTORY, VISIT, {"browser_id": BROWSER, "delay": 0.5})
    storage.browser.finalize_visit_id(VISIT, True)
    with monkeypatch.context() as patch:
        patch.setattr(storage_controller, "CONFIRM_TIMEOUT", 0.05)
        assert storage.sock.confirm_visit(VISIT, BROWSER).state is VisitState.UNKNOWN
    lost = {"browser_id": BROWSER, "delay": 1, "lose": True}
    storage.browser.store_record(HISTORY, VisitId(2), lost)
    storage.browser.finalize_visit_id(VisitId(2), True)
    assert storage.sock.confirm_visit(VisitId(2), BROWSER).state is VisitState.LOST


def test_unreadable_message_is_a_lost_record(storage: Storage) -> None:
    messages = [b"{", b"[1]", b'["javascript", {}]', b'["javascript", null]']
    for visit_id, unreadable in enumerate(messages, 1):
        row = {"browser_id": BROWSER}
        storage.browser.store_record(HISTORY, VisitId(2 * visit_id), row)
        header = struct.pack(">Lc", len(unreadable), b"j")
        storage.browser.socket.sock.sendall(header + unreadable)
        for i, state in enumerate([VisitState.LOST, VisitState.SAVED]):
            visit = VisitId(2 * visit_id + i)
            storage.browser.store_record(HISTORY, visit, row)
            storage.browser.finalize_visit_id(visit, True)
            assert storage.sock.confirm_visit(visit, BROWSER).state is state


def test_failed_visit_without_records_is_not_saved(storage: Storage) -> None:
    storage.browser.finalize_visit_id(VISIT, False)
    assert storage.sock.confirm_visit(VISIT, BROWSER).state is VisitState.LOST


@pytest.mark.parametrize("sender", ["browser", "sock"])
def test_lost_record(storage: Storage, sender: str) -> None:
    storage.browser.finalize_visit_id(VISIT, True)
    lost = {"browser_id": "not a number", "no_such_column": 1}
    getattr(storage, sender).store_record(HISTORY, VISIT, lost)
    if sender == "browser":
        storage.browser.finalize_visit_id(VisitId(2), True)
        storage.sock.confirm_visit(VisitId(2), BROWSER)
    assert storage.sock.confirm_visit(VISIT, BROWSER).state is VisitState.LOST
    storage.browser.store_record(HISTORY, VisitId(3), {"browser_id": BROWSER})
    storage.browser.finalize_visit_id(VisitId(3), True)
    assert storage.sock.confirm_visit(VisitId(3), BROWSER).state is VisitState.SAVED


def test_browser_that_disconnects(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage.browser.store_record(HISTORY, VISIT, {"browser_id": BROWSER})
    Timer(0.1, storage.browser.close).start()
    assert storage.sock.confirm_visit(VISIT, BROWSER).state is VisitState.DISCONNECTED


def test_silent_browser(storage: Storage) -> None:
    storage.browser.store_record(HISTORY, VISIT, {"browser_id": BROWSER})
    assert storage.sock.confirm_visit(VISIT, BROWSER).state is VisitState.SILENT
    storage.sock.finalize_visit_id(VISIT, False)
    assert storage.sock.confirm_visit(VISIT, BROWSER).state is VisitState.LOST
    storage.browser.finalize_visit_id(VISIT, True)  # Too late
    assert storage.shutdown() == [(VISIT, False)]


def test_sending_browser_is_not_silent(storage: Storage) -> None:
    def send() -> None:
        for _ in range(10):
            storage.browser.store_record(HISTORY, VISIT, {"browser_id": BROWSER})
            time.sleep(SLOW / 5)
        storage.browser.finalize_visit_id(VISIT, True)

    with ThreadPoolExecutor(1) as executor:
        executor.submit(send)
        assert storage.sock.confirm_visit(VISIT, BROWSER).state is VisitState.SAVED


@pytest.mark.parametrize("arrives", [True, False])
def test_message_that_arrives_slowly(
    storage: Storage, monkeypatch: pytest.MonkeyPatch, arrives: bool
) -> None:
    """As a large one does while uploads block the storage controller"""
    monkeypatch.setattr(storage_controller, "CONFIRM_TIMEOUT", 2 * SLOW)
    row = {"visit_id": VISIT, "browser_id": BROWSER}
    message = json.dumps([HISTORY, row]).encode()
    sock = storage.browser.socket.sock
    sock.sendall(struct.pack(">Lc", len(message), b"j") + message[:5])
    if arrives:
        Timer(SLOW, sock.sendall, (message[5:],)).start()
        end = Timer(SLOW + 0.1, storage.browser.finalize_visit_id, (VISIT, True))
        end.start()
    state = VisitState.SAVED if arrives else VisitState.UNKNOWN
    assert storage.sock.confirm_visit(VISIT, BROWSER).state is state


def test_old_connection_of_a_restarted_browser(storage: Storage) -> None:
    storage.browser.store_record(HISTORY, VISIT, {"browser_id": BROWSER})
    old, storage.browser = storage.browser, storage.connect(f"Browser-{BROWSER}")
    storage.browser.store_record(HISTORY, VISIT, {"browser_id": BROWSER})
    time.sleep(0.2)
    old.close()
    time.sleep(0.2)
    Timer(0.2, storage.browser.finalize_visit_id, (VISIT, True)).start()
    assert storage.sock.confirm_visit(VISIT, BROWSER).state is VisitState.SAVED


def test_slow_storage_is_not_a_silent_browser(storage: Storage, tmp_path: Path) -> None:
    content = base64.b64encode(b"content").decode()
    storage.browser._send((RECORD_TYPE_CONTENT, (content, "hash")))
    storage.browser.store_record(HISTORY, VISIT, {"browser_id": BROWSER})
    storage.browser.finalize_visit_id(VISIT, True)
    assert storage.sock.confirm_visit(VISIT, BROWSER).state is VisitState.SAVED
    assert (tmp_path / "hash.zip").exists()


def test_many_browsers_wait_at_once(storage: Storage) -> None:
    ids = range(2, 34)
    browsers = [storage.connect(f"Browser-{i}") for i in ids]
    socks = [storage.connect(f"BrowserManagerHandle-{i}") for i in ids]

    def visit(i: int) -> VisitState:
        row = {"browser_id": i, "arguments": "x" * 1_000_000}
        browsers[i - 2].store_record(HISTORY, VisitId(i), row)
        browsers[i - 2].finalize_visit_id(VisitId(i), i % 2 == 0)
        return socks[i - 2].confirm_visit(VisitId(i), BrowserId(i)).state

    with ThreadPoolExecutor(len(ids)) as executor:
        states = list(executor.map(visit, ids))
    assert states == [VisitState.SAVED, VisitState.LOST] * 16
    for sock in browsers + socks:
        sock.close()


def test_dead_storage_ends_every_wait(storage: Storage) -> None:
    process = storage.handle.storage_controller
    assert isinstance(process, Process) and process.pid is not None
    storage.browser.store_record(HISTORY, VISIT, {"browser_id": BROWSER})
    socks = [storage.sock, storage.connect("2"), storage.connect("3")]
    kill: Callable[[], None] = process.kill
    Timer(0.1, kill).start()

    def confirm(sock: DataSocket) -> bool:
        try:
            sock.confirm_visit(VISIT, BROWSER)
        except StorageConnectionError:
            return True
        return False

    with ThreadPoolExecutor(3) as executor:
        assert list(executor.map(confirm, socks)) == [True] * 3


def test_unanswered_question_loses_nothing(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer has arrived when the socket closes, but nobody has read it"""
    with monkeypatch.context() as patch:
        patch.setattr(storage_controller, "CONFIRM_TIMEOUT", 0.05)
        assert storage.sock.confirm_visit(VISIT, BROWSER).state is VisitState.UNKNOWN
    storage.browser.store_record(HISTORY, VISIT, {"browser_id": BROWSER})
    storage.browser.finalize_visit_id(VISIT, True)
    select([storage.sock.socket.sock], [], [], 10)
    for i in range(2, 200):
        row = {"browser_id": BROWSER, "arguments": "x" * 10_000}
        storage.sock.store_record(HISTORY, VisitId(i), row)
        storage.sock.finalize_visit_id(VisitId(i), True)
    assert storage.shutdown() == [(i, True) for i in range(1, 200)]


def test_report_counts_what_the_browser_sent(storage: Storage) -> None:
    for _ in range(2):
        storage.browser.store_record(HISTORY, VISIT, {"browser_id": BROWSER})
    content = base64.b64encode(b"body").decode()
    storage.browser.socket.send((RECORD_TYPE_CONTENT, (content, "hash")))
    storage.browser.finalize_visit_id(VISIT, True)

    report = storage.sock.confirm_visit(VISIT, BROWSER)
    assert report.records == {"crawl_history": 2}
    assert (report.files, report.file_bytes, report.lost) == (1, 4, [])
    assert report.storage_finalize_ms is not None


def test_report_of_a_failed_visit_names_what_was_lost(storage: Storage) -> None:
    lost = {"browser_id": BROWSER, "lose": True}
    storage.browser.store_record(HISTORY, VISIT, lost)
    storage.browser.socket.send((RECORD_TYPE_CONTENT, ("not base64", "hash")))
    header = struct.pack(">Lc", 1, b"j")
    storage.browser.socket.sock.sendall(header + b"{")
    # Storage has read all of the above once it answers the browser
    storage.sock.finalize_visit_id(VisitId(9), True)
    storage.browser.confirm_visit(VisitId(9), BrowserId(9))
    storage.sock.finalize_visit_id(VISIT, False)

    report = storage.sock.confirm_visit(VISIT, BROWSER)
    assert report.files == 1
    assert report.lost == ["file", "message", "record:crawl_history"]
    # Counted for this visit only
    storage.browser.finalize_visit_id(VisitId(2), True)
    assert storage.sock.confirm_visit(VisitId(2), BROWSER).files == 0


def test_loss_after_a_finalize_is_reported_on_the_visit_it_fails(
    storage: Storage,
) -> None:
    storage.browser.finalize_visit_id(VISIT, True)
    storage.browser.socket.send((RECORD_TYPE_CONTENT, ("not base64", "hash")))
    # Storage has read all of the above once it answers the browser
    storage.sock.finalize_visit_id(VisitId(9), True)
    storage.browser.confirm_visit(VisitId(9), BrowserId(9))

    report = storage.sock.confirm_visit(VISIT, BROWSER)
    assert (report.state, report.lost) == (VisitState.SAVED, [])
    storage.browser.finalize_visit_id(VisitId(2), True)
    report = storage.sock.confirm_visit(VisitId(2), BROWSER)
    assert (report.state, report.lost) == (VisitState.LOST, ["file"])


def test_report_names_the_unfinished_handlers(storage: Storage) -> None:
    finalize = {"action": "Finalize", "visit_id": VISIT, "success": True}
    storage.browser.socket.send(
        ("meta_information", {**finalize, "unfinished_handlers": ["onCompleted"]})
    )
    report = storage.sock.confirm_visit(VISIT, BROWSER)
    assert report.unfinished_handlers == ["onCompleted"]
