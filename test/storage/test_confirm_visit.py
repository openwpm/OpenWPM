"""DataSocket.confirm_visit against a real storage controller process"""

import asyncio
import base64
import json
import logging
import sqlite3
import struct
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from select import select
from threading import Timer
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import pytest
from multiprocess import Queue
from pyarrow import Table

from openwpm import socket_interface
from openwpm.errors import StorageConnectionError
from openwpm.storage import arrow_storage, storage_controller
from openwpm.storage.in_memory_storage import (
    MemoryArrowProvider,
    MemoryStructuredProvider,
)
from openwpm.storage.local_storage import LocalArrowProvider, LocalGzipProvider
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.storage.storage_controller import (
    ACTION_TYPE_FINALIZE,
    RECORD_TYPE_CONTENT,
    DataSocket,
    StorageController,
    StorageControllerHandle,
    VisitState,
    _Client,
)
from openwpm.storage.storage_providers import (
    StructuredStorageProvider,
    TableName,
    UnstructuredStorageProvider,
)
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


# Progress of slow storage. No real clock

PROGRESS = {"visit_id": VISIT, "progress": True}
SAVED = {"visit_id": VISIT, "state": "SAVED"}


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


class ScriptedSocket:
    """Receives each message of the script after its number of seconds. None
    stands for the end of the connection"""

    def __init__(self, clock: Clock, script: List[Tuple[float, Any]]) -> None:
        self.clock = clock
        self.script = script

    def connect(self, *address: Any) -> None:
        pass

    def send(self, msg: Any) -> None:
        pass

    def receive(self, timeout: float) -> Any:
        if not self.script or self.script[0][0] > timeout:
            self.clock.now += timeout
            raise TimeoutError
        wait, msg = self.script.pop(0)
        self.clock.now += wait
        if msg is None:
            raise ConnectionError
        return dict(msg)


def client(
    monkeypatch: pytest.MonkeyPatch, script: List[Tuple[float, Any]]
) -> Tuple[DataSocket, Clock]:
    clock = Clock()
    monkeypatch.setattr(storage_controller, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(
        storage_controller,
        "ClientSocket",
        lambda **kwargs: ScriptedSocket(clock, script),
    )
    return DataSocket(("localhost", 0), "BrowserManagerHandle-1"), clock


def test_slow_storage_that_reports_progress_is_waited_for(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sock, clock = client(monkeypatch, [(250, PROGRESS)] * 4 + [(250, SAVED)])
    with caplog.at_level(logging.INFO, "openwpm"):
        assert sock.confirm_visit(VISIT, BROWSER).state is VisitState.SAVED
    assert clock.now == 1250
    assert caplog.text.count("Storage is slow") == 1


@pytest.mark.parametrize(
    "script,state",
    [
        ([(250, PROGRESS), (100, SAVED)], VisitState.SAVED),
        ([(250, PROGRESS)], VisitState.UNKNOWN),
    ],
)
def test_a_long_wait_is_logged_however_it_ends(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    script: List[Tuple[float, Any]],
    state: VisitState,
) -> None:
    sock, _ = client(monkeypatch, script)
    with caplog.at_level(logging.INFO, "openwpm"):
        assert sock.confirm_visit(VISIT, BROWSER).state is state
    assert caplog.text.count("Storage is slow") == 1


def test_silence_is_not_logged_as_slow_storage(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sock, clock = client(monkeypatch, [])

    def time_out(timeout: float) -> None:
        clock.now += timeout + 1  # As late as a real one
        raise TimeoutError

    monkeypatch.setattr(sock.socket, "receive", time_out)
    with caplog.at_level(logging.INFO, "openwpm"):
        assert sock.confirm_visit(VISIT, BROWSER).state is VisitState.UNKNOWN
    assert "Storage is slow" not in caplog.text


@pytest.mark.parametrize(
    "script,gives_up_at",
    [
        ([], 300),
        ([(250, PROGRESS)], 550),
        # Neither is about this visit
        ([(250, {**PROGRESS, "visit_id": 2}), (10, {**SAVED, "visit_id": 2})], 300),
    ],
)
def test_silence_ends_the_wait(
    monkeypatch: pytest.MonkeyPatch,
    script: List[Tuple[float, Any]],
    gives_up_at: float,
) -> None:
    sock, clock = client(monkeypatch, script)
    assert sock.confirm_visit(VISIT, BROWSER).state is VisitState.UNKNOWN
    assert clock.now == gives_up_at


def test_progress_on_a_visit_finalized_ahead_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ahead = {**PROGRESS, "visit_id": 2}
    sock, _ = client(monkeypatch, [(250, ahead), (250, SAVED)])
    for visit_id in (2, 3):
        sock.finalize_visit_id(VisitId(visit_id), success=False)
    assert sock.confirm_visit(VISIT, BROWSER).state is VisitState.SAVED


def test_progress_does_not_extend_a_given_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock, clock = client(monkeypatch, [(3, PROGRESS), (3, SAVED)])
    assert sock.confirm_visit(VISIT, BROWSER, 5).state is VisitState.UNKNOWN
    assert clock.now == 5


@pytest.mark.parametrize("timeout,about", [(5, 1), (None, 2)])
def test_buffered_progress_does_not_outlast_the_deadline(
    monkeypatch: pytest.MonkeyPatch, timeout: Optional[float], about: int
) -> None:
    progress = {**PROGRESS, "visit_id": about}
    script = [(timeout or 300, progress), (0, progress), (0, SAVED)]
    sock, _ = client(monkeypatch, script)
    assert sock.confirm_visit(VISIT, BROWSER, timeout).state is VisitState.UNKNOWN


def test_dead_storage_ends_a_wait_with_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock, _ = client(monkeypatch, [(250, PROGRESS), (1, None)])
    with pytest.raises(StorageConnectionError):
        sock.confirm_visit(VISIT, BROWSER)


def test_close_reads_progress_of_a_failed_visit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock, _ = client(monkeypatch, [])
    closed: List[str] = []
    monkeypatch.setattr(
        sock.socket,
        "close_after_answers",
        lambda timeout: closed.append("drained"),
        raising=False,
    )
    sock.finalize_visit_id(VISIT, success=False)

    sock.close()

    assert closed == ["drained"]


@pytest.mark.parametrize("ends", [False, True])
def test_a_close_does_not_drain_without_limit(
    monkeypatch: pytest.MonkeyPatch, ends: bool
) -> None:
    """Nor does it close while the server sends, which would cost it its input"""
    clock, closed = Clock(), []

    class Sending:
        def shutdown(self, how: int) -> None:
            pass

        def settimeout(self, timeout: float) -> None:
            pass

        def recv(self, size: int) -> bytes:
            clock.now += 3
            assert clock.now < 100, "It drains on and on"
            return b"" if ends and clock.now > 5 else b"progress"

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(socket_interface, "time", SimpleNamespace(monotonic=clock))
    sock = socket_interface.ClientSocket()
    sock.sock.close()
    sock.sock = Sending()

    sock.close_after_answers(10)

    assert closed == ([True] if ends else [])


class Writer:
    def __init__(self) -> None:
        self.messages: List[Dict[str, Any]] = []

    def is_closing(self) -> bool:
        return False

    def write(self, data: bytes) -> None:
        self.messages.append(json.loads(data[5:]))

    def progress(self) -> List[int]:
        return [m["visit_id"] for m in self.messages if m.get("progress")]


class HeldFiles(UnstructuredStorageProvider):
    """Stores a file once it is released"""

    def __init__(self) -> None:
        super().__init__()
        self.released: Dict[str, asyncio.Event] = defaultdict(asyncio.Event)
        self.broken: set[str] = set()

    async def init(self) -> None:
        pass

    async def store_blob(
        self, filename: str, blob: bytes, overwrite: bool = False
    ) -> None:
        await self.released[filename].wait()
        if filename in self.broken:
            raise ValueError(filename)

    async def flush_cache(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass


async def run_tasks() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


class Controlled:
    def __init__(self, structured: Optional[MemoryArrowProvider] = None) -> None:
        self.files = HeldFiles()
        self.controller = StorageController(
            structured or MemoryStructuredProvider(),
            self.files,
            Queue(),
            Queue(),
            Queue(),
        )
        self.tasks: List[asyncio.Task] = []

    @classmethod
    async def start(
        cls, structured: Optional[MemoryArrowProvider] = None
    ) -> "Controlled":
        storage = cls(structured)
        await storage.controller.structured_storage.init()
        return storage

    def connect(self, name: str) -> Tuple[_Client, Writer]:
        writer = Writer()
        connected = _Client(writer, name)  # type: ignore[arg-type]
        self.controller._clients[name] = connected
        return connected, writer

    async def send(self, sender: _Client, *names: str) -> None:
        for name in names:
            await self.controller._receive_file(name, b"x", sender)
        await run_tasks()

    async def release(self, name: str) -> None:
        self.files.released[name].set()
        await run_tasks()

    async def finalize(
        self, sender: _Client, visit_id: VisitId = VISIT, success: bool = True
    ) -> None:
        data = {"action": ACTION_TYPE_FINALIZE, "success": success}
        self.tasks.append(
            asyncio.create_task(self.controller._handle_meta(visit_id, data, sender))
        )
        await run_tasks()

    async def confirm(self, visit_id: VisitId = VISIT, browser: int = 1) -> Writer:
        writer = Writer()
        self.tasks.append(
            asyncio.create_task(
                self.controller._confirm_visit(
                    visit_id, BrowserId(browser), writer  # type: ignore[arg-type]
                )
            )
        )
        await run_tasks()
        return writer

    async def end(self) -> None:
        for event in self.files.released.values():
            event.set()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("finalized", [False, True])
async def test_a_hung_upload_is_not_hidden_by_others(finalized: bool) -> None:
    storage = await Controlled.start()
    browser, _ = storage.connect("Browser-1")
    other, _ = storage.connect("Browser-2")
    await storage.send(browser, "hung", "stored")
    if finalized:
        await storage.finalize(browser)
    answer = await storage.confirm()

    await storage.release("stored")
    await storage.send(other, "other")
    await storage.release("other")

    assert answer.messages == [PROGRESS]
    await storage.end()


@pytest.mark.asyncio
async def test_uploads_ahead_in_the_slots_are_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(storage_controller, "MAX_UPLOADS", 1)
    storage = await Controlled.start()
    browser, _ = storage.connect("Browser-1")
    other, _ = storage.connect("Browser-2")
    await storage.send(other, "first", "second")
    await storage.send(browser, "own")
    await storage.finalize(browser)
    answer = await storage.confirm()

    for name in ("first", "second"):
        await storage.release(name)

    assert answer.progress() == [VISIT, VISIT]
    await storage.end()


@pytest.mark.asyncio
async def test_a_failed_upload_is_no_progress() -> None:
    storage = await Controlled.start()
    browser, _ = storage.connect("Browser-1")
    storage.files.broken.add("broken")
    await storage.send(browser, "broken", "hung")
    answer = await storage.confirm()

    await storage.release("broken")

    assert answer.messages == []
    await storage.end()


@pytest.mark.asyncio
async def test_written_files_are_progress_on_a_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(arrow_storage, "CACHE_SIZE", 0)
    written = asyncio.Semaphore(0)

    class HeldProvider(MemoryArrowProvider):
        async def write_table(
            self, table_name: TableName, table: Table, basename_template: str
        ) -> None:
            await written.acquire()

    structured = HeldProvider()
    storage = await Controlled.start(structured)
    browser, _ = storage.connect("Browser-1")
    other, _ = storage.connect("Browser-2")
    await storage.send(other, "hung")
    uploading = await storage.confirm(VisitId(2), browser=2)
    for table in ("callstacks", "crawl_history"):
        row = {"visit_id": VISIT, "browser_id": 1, "request_id": 1}
        await storage.controller.store_record(TableName(table), VISIT, row)
    await storage.finalize(browser)
    answer = await storage.confirm()

    for files in (1, 2):
        written.release()
        await run_tasks()
        assert answer.progress() == [VISIT] * files

    assert uploading.messages == []
    await storage.end()


@pytest.mark.asyncio
@pytest.mark.parametrize("success", [False, True])
async def test_a_handle_is_told_of_the_finalize_ahead_of_its_question(
    success: bool,
) -> None:
    """Only of a failed visit's: the socket reads nothing else unasked"""
    storage = await Controlled.start()
    browser, _ = storage.connect("Browser-1")
    handle, writer = storage.connect("BrowserManagerHandle-1")
    await storage.send(browser, "slow")
    row = {"visit_id": VISIT, "content_hash": "slow"}
    await storage.controller.store_record(TableName("http_responses"), VISIT, row)
    await storage.finalize(handle, success=success)

    await storage.release("slow")

    assert writer.progress() == ([] if success else [VISIT])
    assert not storage.controller._visits[VISIT].lost
    await storage.end()


@pytest.mark.asyncio
async def test_a_flush_is_followed_until_the_last_finalize_of_the_visit_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = await Controlled.start()
    releases: List[asyncio.Event] = []

    async def hold(*args: Any, **kwargs: Any) -> None:
        releases.append(asyncio.Event())
        await releases[-1].wait()

    controller = storage.controller
    monkeypatch.setattr(controller.structured_storage, "finalize_visit_id", hold)
    row = {"visit_id": VISIT, "browser_id": 1}
    for _ in range(2):  # The second is a late record
        await controller.store_record(TableName("crawl_history"), VISIT, {**row})
        storage.tasks.append(
            asyncio.create_task(controller.finalize_visit_id(VISIT, True))
        )
        await run_tasks()
    answer = await storage.confirm()

    releases[0].set()
    await run_tasks()
    controller._report_file()

    assert answer.progress() == [VISIT]
    await storage.end()
