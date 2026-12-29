"""Contents are stored while storage goes on reading"""

import asyncio
import base64
import time
from pathlib import Path
from queue import Queue
from typing import Any, Callable, Dict, Iterator, List, Optional, Set
from unittest.mock import Mock

import aiohttp
import botocore.exceptions
import pytest
from aiohttp import ClientConnectorCertificateError
from botocore.exceptions import ClientError
from fsspec.implementations.memory import MemoryFileSystem
from gcsfs.retry import HttpError
from google.auth.exceptions import RefreshError, TransportError
from s3fs.errors import translate_boto_error

from openwpm import visit_event
from openwpm.storage import storage_controller
from openwpm.storage.cloud_storage import gcp_storage, s3_storage
from openwpm.storage.cloud_storage.gcp_storage import GcsUnstructuredProvider
from openwpm.storage.cloud_storage.s3_storage import (
    S3StructuredProvider,
    S3UnstructuredProvider,
)
from openwpm.storage.in_memory_storage import (
    MemoryArrowProvider,
    MemoryStructuredProvider,
    MemoryUnstructuredProvider,
)
from openwpm.storage.leveldb import LDB_BATCH_SIZE, LevelDbProvider
from openwpm.storage.local_storage import LocalGzipProvider
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.storage.storage_controller import (
    DataSocket,
    StorageController,
    VisitReport,
    VisitState,
    _Client,
)
from openwpm.storage.storage_providers import TableName
from openwpm.types import BrowserId, VisitId
from openwpm.visit_event import VisitEvent

from .test_confirm_visit import Storage as ConfirmStorage
from .test_slow_write import SlowBatch, SlowWrite
from .test_storage_controller import COOKIE_CHANGE, FINALIZE

CHANGES = TableName("storage_changes")
SLOW = 1.0  # seconds

pytestmark = pytest.mark.pyonly


class Contents(LocalGzipProvider):
    """Files named slow* take a second, lost* fail after one, flaky* fail once.
    While the server is away, away* fail"""

    async def store_blob(
        self, filename: str, blob: bytes, overwrite: bool = False
    ) -> None:
        with (self.storage_path / "calls").open("a") as f:
            f.write(filename + "\n")
        if filename.startswith(("slow", "lost")):
            await asyncio.sleep(SLOW)
        if filename.startswith("lost"):
            raise OSError("No space left on device")
        if filename.startswith("away") and (self.storage_path / "is_away").exists():
            raise ConnectionRefusedError
        calls = (self.storage_path / "calls").read_text().split()
        if filename.startswith("flaky") and calls.count(filename) == 1:
            raise ConnectionRefusedError
        await super().store_blob(filename, blob, overwrite)

    def may_recover(self, error: Exception) -> bool:
        return isinstance(error, ConnectionRefusedError)


class Storage(ConfirmStorage):
    def __init__(self, path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("test.storage.test_confirm_visit.SlowContents", Contents)
        self.path = path
        super().__init__(SQLiteStorageProvider(path / "crawl.sqlite"), path)
        self.second = self.connect("Browser-2")

    def visit(self, browser: DataSocket, visit: int, files: List[str]) -> None:
        for name in files:
            send_file(browser, name)
            record(browser, visit, name)
        record(browser, visit, "")
        browser.finalize_visit_id(VisitId(visit), True)

    def confirm(self, visit: int, browser: int = 1) -> VisitState:
        return self.sock.confirm_visit(VisitId(visit), BrowserId(browser)).state

    def has(self, name: str) -> bool:
        return (self.path / f"{name}.zip").exists()

    def set_away(self, is_away: bool) -> None:
        if is_away:
            (self.path / "is_away").touch()
        else:
            (self.path / "is_away").unlink()

    def calls(self) -> List[str]:
        return (self.path / "calls").read_text().split()


def send_file(browser: DataSocket, name: str) -> None:
    content = base64.b64encode(name.encode()).decode()
    browser.socket.send(("page_content", (content, name)))


def record(browser: DataSocket, visit: int, file: str) -> None:
    row = {"browser_id": 1, **COOKIE_CHANGE, "new_value_hash": file}
    browser.store_record(CHANGES, VisitId(visit), row)


@pytest.fixture
def storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Storage]:
    storage = Storage(tmp_path, monkeypatch)
    yield storage
    if storage.handle.storage_controller.is_alive():  # type: ignore[attr-defined]
        storage.second.close()
        storage.shutdown()


def test_visit_is_saved_after_its_files(storage: Storage) -> None:
    files = [f"slow{i}" for i in range(8)]
    start = time.monotonic()
    storage.visit(storage.browser, 1, files)
    assert storage.confirm(1) is VisitState.SAVED
    assert all(map(storage.has, files))
    assert SLOW <= time.monotonic() - start < 4 * SLOW  # Not one after the other


@pytest.mark.parametrize("name", ["slow", "lost"])
def test_same_file_from_two_browsers(storage: Storage, name: str) -> None:
    storage.visit(storage.browser, 1, [name])
    storage.visit(storage.second, 2, [name])
    for i in (1, 2):
        state = storage.confirm(i, browser=i)
        assert state is (VisitState.SAVED if name == "slow" else VisitState.LOST)
        assert storage.has(name) == (name == "slow")
    assert storage.calls() == [name]


def test_lost_file_without_a_record(storage: Storage) -> None:
    """It may be of a table whose column has another name"""
    for browser, visit in ((storage.browser, 1), (storage.second, 2)):
        send_file(browser, "lost")
        storage.visit(browser, visit, [])
    assert storage.confirm(1) is VisitState.LOST
    assert storage.confirm(2, browser=2) is VisitState.LOST
    storage.visit(storage.browser, 3, [])
    assert storage.confirm(3) is VisitState.SAVED


def test_record_from_another_connection(storage: Storage) -> None:
    send_file(storage.browser, "lost")
    time.sleep(SLOW / 4)
    storage.visit(storage.second, 2, [])
    record(storage.second, 3, "lost")
    storage.second.finalize_visit_id(VisitId(3), True)
    assert storage.confirm(2, browser=2) is VisitState.SAVED
    assert storage.confirm(3, browser=2) is VisitState.LOST


def test_forced_close(storage: Storage) -> None:
    storage.visit(storage.browser, 1, ["slow1"])
    storage.visit(storage.second, 2, ["lost"])
    send_file(storage.browser, "slow2")
    record(storage.browser, 3, "slow2")  # Not finalized
    storage.second.close()
    assert sorted(storage.shutdown()) == [(1, True), (2, False), (3, False)]
    assert storage.handle.storage_controller.exitcode == 0  # type: ignore
    assert all(map(storage.has, ["slow1", "slow2"]))


def test_forced_close_with_a_file_without_a_record(storage: Storage) -> None:
    send_file(storage.browser, "slow")
    storage.second.close()
    storage.shutdown()
    assert storage.has("slow")


def test_upload_is_repeated_until_the_server_is_back(storage: Storage) -> None:
    storage.set_away(True)
    files = [f"away{i}" for i in range(2 * storage_controller.MAX_UPLOADS)]
    storage.visit(storage.browser, 1, files)
    time.sleep(0.5)
    # The others do not wait for the pauses
    storage.visit(storage.second, 2, ["other"])
    start = time.monotonic()
    assert storage.confirm(2, browser=2) is VisitState.SAVED
    assert time.monotonic() - start < 0.5
    storage.set_away(False)
    assert storage.confirm(1) is VisitState.SAVED
    assert all(map(storage.has, files))


def test_upload_is_given_up_in_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(storage_controller, "UPLOAD_TIMEOUT", 1.5)
    storage = Storage(tmp_path, monkeypatch)
    storage.set_away(True)
    storage.visit(storage.browser, 1, ["away"])
    storage.visit(storage.second, 2, ["away"])
    assert storage.confirm(1) is VisitState.LOST
    assert storage.confirm(2, browser=2) is VisitState.LOST
    assert storage.calls() == ["away"] * 2
    storage.second.close()
    storage.shutdown()


def test_report_counts_a_repeated_upload_once(storage: Storage) -> None:
    storage.visit(storage.browser, 1, ["flaky"])
    report = storage.sock.confirm_visit(VisitId(1), BrowserId(1))
    assert storage.calls() == ["flaky"] * 2
    assert (report.files, report.file_bytes, report.lost) == (1, 5, [])


def test_report_names_a_file_given_up_after_repetitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(storage_controller, "UPLOAD_TIMEOUT", 1.5)
    storage = Storage(tmp_path, monkeypatch)
    storage.set_away(True)
    storage.visit(storage.browser, 1, ["away", "away"])
    report = storage.sock.confirm_visit(VisitId(1), BrowserId(1))
    assert len(storage.calls()) > 1
    assert report.state is VisitState.LOST
    assert (report.files, report.file_bytes) == (2, 8)
    assert report.lost == ["file", "record:storage_changes"]
    assert report.storage_finalize_ms >= 900  # type: ignore[operator]
    storage.second.close()
    storage.shutdown()


@pytest.mark.parametrize("state", [VisitState.LOST, VisitState.DISCONNECTED])
def test_report_of_a_failed_visit_does_not_wait_for_uploads(
    storage: Storage, state: VisitState
) -> None:
    storage.set_away(True)
    send_file(storage.browser, "away")
    # Storage has read the file once it answers the browser
    storage.sock.finalize_visit_id(VisitId(9), True)
    storage.browser.confirm_visit(VisitId(9), BrowserId(9))
    if state is VisitState.LOST:
        storage.sock.finalize_visit_id(VisitId(1), False)
    else:
        storage.browser.socket.send(("crawl_history", {"browser_id": 1, "visit_id": 1}))
        storage.browser.close()
    report = storage.sock.confirm_visit(VisitId(1), BrowserId(1), timeout=5)
    # Its files are counted once the handle has finalized it
    files = 1 if state is VisitState.LOST else 0
    assert (report.state, report.files, report.lost) == (state, files, [])
    storage.set_away(False)


def test_event_of_a_failed_visit_gives_up_on_a_hanging_file(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(visit_event, "REPORT_TIMEOUT", 0.5)
    storage.set_away(True)
    send_file(storage.browser, "away")
    record(storage.browser, 1, "away")
    # Storage has read both once it answers the browser
    storage.sock.finalize_visit_id(VisitId(9), True)
    storage.browser.confirm_visit(VisitId(9), BrowserId(9))
    storage.sock.finalize_visit_id(VisitId(1), False)
    event = VisitEvent(VisitId(1), BrowserId(1))
    event.finalized_as_failed()
    event.send(storage.sock, closed_on_purpose=False)
    assert event.report == VisitReport(VisitState.UNKNOWN)
    assert event.to_record()["files"] is None
    storage.set_away(False)


def test_late_answer_leaves_the_next_visits_files(storage: Storage) -> None:
    def read_by_storage(sock: DataSocket) -> None:
        sock.confirm_visit(VisitId(9), BrowserId(9))

    storage.second.finalize_visit_id(VisitId(9), True)
    storage.set_away(True)
    send_file(storage.browser, "away")
    record(storage.browser, 1, "away")
    read_by_storage(storage.browser)
    storage.sock.finalize_visit_id(VisitId(1), False)
    report = storage.sock.confirm_visit(VisitId(1), BrowserId(1), timeout=0.5)
    assert report.state is VisitState.UNKNOWN

    send_file(storage.browser, "next")
    read_by_storage(storage.browser)
    storage.set_away(False)
    read_by_storage(storage.sock)  # The late answer is given before this one
    storage.browser.finalize_visit_id(VisitId(2), True)
    assert storage.sock.confirm_visit(VisitId(2), BrowserId(1)).files == 1


def test_forced_close_ends_the_repetitions(storage: Storage) -> None:
    storage.set_away(True)
    storage.visit(storage.browser, 1, ["away"])
    time.sleep(1.5)  # In the second pause, which takes 2 s
    storage.second.close()
    start = time.monotonic()
    assert storage.shutdown() == [(1, False)]
    assert time.monotonic() - start < 1
    assert storage.calls() == ["away"] * 2


@pytest.mark.asyncio
async def test_records_of_repeated_uploads_do_not_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The manager ends the crawl if too many records wait"""
    monkeypatch.setattr(storage_controller, "STATUS_UPDATE_INTERVAL", 0.01)

    class Contents(MemoryUnstructuredProvider):
        is_away = False

        async def store_blob(self, *_: Any, **__: Any) -> None:
            if self.is_away:
                raise ConnectionRefusedError
            await asyncio.sleep(0.2)

        def may_recover(self, _: Exception) -> bool:
            return True

    contents = Contents()
    status: "Queue[int]" = Queue()
    controller = StorageController(
        MemoryStructuredProvider(), contents, status, Queue(), Queue()
    )
    update = asyncio.create_task(controller.update_status_queue())
    client = _Client(None)  # type: ignore[arg-type]
    for is_away, expected in ((False, 3), (True, 0)):
        contents.is_away = is_away
        await controller._receive_file("hash", b"", client)
        for _ in range(3):
            row = {**COOKIE_CHANGE, "new_value_hash": "hash"}
            await controller.store_record(CHANGES, VisitId(1), row)
        await asyncio.sleep(0.1)
        assert status.queue[-1] == expected
        controller._uploads["hash"].give_up_at = 0  # A repetition hangs
        await asyncio.sleep(0.05)
        assert status.queue[-1] == 3
        controller._closing.set()
        await asyncio.wait(client.uploads)
        controller._closing.clear()
        # Else asyncio logs their errors during a later test
        records = controller.store_record_tasks.pop(VisitId(1))
        await asyncio.gather(*records, return_exceptions=True)
    update.cancel()


@pytest.mark.asyncio
async def test_first_attempts_always_run() -> None:
    controller = StorageController(
        MemoryStructuredProvider(), MemoryUnstructuredProvider(), *[Queue()] * 3
    )
    controller._closing.set()
    client = _Client(None)  # type: ignore[arg-type]
    await controller._receive_file("hash", b"", client)
    await asyncio.wait(client.uploads)
    assert not client.lost_message


def test_second_attempt_after_a_timeout() -> None:
    """The upload to GCS and its cancellation can both time out"""
    for attempt in (s3_storage.READ_TIMEOUT, 2 * (gcp_storage.TIMEOUT.total or 0)):
        assert attempt + 1 + attempt < storage_controller.UPLOAD_TIMEOUT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failures,lasted,wait,attempts",
    [
        (1, 0, 1, 2),
        # For the slot of the retry, past the time uploads are repeated
        (1, 0, 2 * storage_controller.UPLOAD_TIMEOUT, 2),
        (5, 0, 2 * storage_controller.UPLOAD_TIMEOUT, 2),
        # A slow failure gets no time beyond that
        (1, 120, 2 * storage_controller.UPLOAD_TIMEOUT, 1),
    ],
)
async def test_quick_failure_gets_a_retry_however_long_it_waits(
    monkeypatch: pytest.MonkeyPatch,
    failures: int,
    lasted: float,
    wait: float,
    attempts: int,
) -> None:
    """Nor does the wait for the first attempt count"""
    loop = asyncio.get_running_loop()
    real_time, ahead = loop.time, [0.0]
    monkeypatch.setattr(loop, "time", lambda: real_time() + ahead[0])

    def advance(seconds: float) -> None:
        ahead[0] += seconds

    class Fails(MemoryUnstructuredProvider):
        attempts = 0

        async def store_blob(self, *args: Any, **kwargs: Any) -> None:
            self.attempts += 1
            if self.attempts <= failures:
                advance(lasted)
                loop.call_soon(advance, wait)  # Ends the pause
                raise OSError("away")

        def may_recover(self, error: Exception) -> bool:
            return True

    contents = Fails()
    controller = StorageController(MemoryStructuredProvider(), contents, *[Queue()] * 3)
    client = _Client(None)  # type: ignore[arg-type]
    await controller._receive_file("hash", b"", client)
    advance(2 * storage_controller.UPLOAD_TIMEOUT)

    await asyncio.wait(client.uploads)

    assert contents.attempts == attempts
    assert client.lost_message == (attempts <= failures)


def failed_refresh(cause: Exception) -> Exception:
    """as gcsfs reports it"""
    error: Exception = HttpError({"code": 401, "message": "Invalid Credentials"})
    error.__cause__ = cause
    return error


def s3_error(status: int, code: str = "") -> Exception:
    answer = {
        "Error": {"Code": code or str(status)},
        "ResponseMetadata": {"HTTPStatusCode": status},
    }
    error: Exception = translate_boto_error(ClientError(answer, "PutObject"))
    return error


URL = {"endpoint_url": "http://localhost"}


@pytest.mark.parametrize(
    "error, recovers",
    [
        (botocore.exceptions.EndpointConnectionError(**URL), True),
        (botocore.exceptions.ReadTimeoutError(**URL), True),
        (s3_error(503), True),
        (s3_error(502), True),
        (s3_error(400, "RequestTimeout"), True),
        (s3_error(400, "Throttling"), True),
        (s3_error(400, "XAmzContentSHA256Mismatch"), True),
        (s3_error(509, "BandwidthLimitExceeded"), True),
        (s3_error(400), False),
        (s3_error(403), False),
        (s3_error(404), False),
        (botocore.exceptions.NoCredentialsError(), False),
        (botocore.exceptions.SSLError(**URL, error=""), False),
        (FileNotFoundError("Bucket not found"), False),
        (TypeError(), False),
    ],
    ids=repr,
)
def test_s3_errors(error: Exception, recovers: bool) -> None:
    assert S3UnstructuredProvider("bucket", "s3").may_recover(error) == recovers


@pytest.mark.parametrize(
    "provider_class", [S3StructuredProvider, S3UnstructuredProvider]
)
@pytest.mark.parametrize("config, expected", [(None, 120), ({"read_timeout": 9}, 9)])
@pytest.mark.asyncio
async def test_s3_attempt_ends_after_one_timeout(
    config: Optional[Dict[str, int]], expected: int, provider_class: Any
) -> None:
    provider = provider_class("bucket", "s3", config_kwargs=config)
    await provider.init()
    file_system = provider.file_system
    assert file_system.config_kwargs["read_timeout"] == expected
    assert file_system.config_kwargs["retries"] == {"total_max_attempts": 1}
    assert file_system.retries == 1


@pytest.mark.parametrize(
    "error, recovers",
    [
        (aiohttp.ClientConnectionError(), True),
        (TimeoutError(), True),
        (HttpError({"code": 503}), True),
        (TransportError(), True),
        (TransportError("[SSL: CERTIFICATE_VERIFY_FAILED]"), False),
        (failed_refresh(TransportError("[SSL: CERTIFICATE_VERIFY_FAILED]")), False),
        (RefreshError(), False),
        (RefreshError(retryable=True), True),
        (failed_refresh(RefreshError()), False),
        (failed_refresh(RefreshError(retryable=True)), True),
        (ClientConnectorCertificateError(Mock(), ValueError()), False),
        (HttpError({"code": 401, "message": "Invalid Credentials"}), False),
        (OSError("Forbidden: b/o"), False),
        (FileNotFoundError("b"), False),
    ],
    ids=repr,
)
def test_gcs_errors(error: Exception, recovers: bool) -> None:
    provider = GcsUnstructuredProvider("project", "bucket", "gcs")
    assert provider.may_recover(error) == recovers


class WaitingContents(MemoryUnstructuredProvider):
    """Files are stored once `go_on` is set, except lost*"""

    def __init__(self) -> None:
        super().__init__()
        self.go_on = asyncio.Event()

    async def store_blob(self, filename: str, blob: bytes, *_: Any) -> None:
        await self.go_on.wait()
        if filename.startswith("lost"):
            raise OSError


@pytest.mark.asyncio
async def test_first_record_during_the_finalize() -> None:
    """from another connection. The visit is not complete before its batch is"""
    contents = WaitingContents()
    batches = MemoryArrowProvider()
    await batches.init()
    controller = StorageController(batches, contents, Queue(), Queue(), Queue())
    client = _Client(None)  # type: ignore[arg-type]
    await controller._receive_file("file", b"", client)
    finalize = asyncio.create_task(
        controller._handle_meta(VisitId(1), FINALIZE, client)
    )
    await asyncio.sleep(0)
    assert controller._finalized_visits == {VisitId(1): False}
    await controller.store_record(CHANGES, VisitId(1), {})
    contents.go_on.set()
    await asyncio.wait_for(finalize, 5)
    [(_, token, success)] = controller.finalize_tasks
    assert success and token and not token.done()
    await batches.flush_cache()
    await asyncio.wait_for(token, 5)


@pytest.mark.asyncio
async def test_lost_file_before_a_duplicate_finalize() -> None:
    contents = WaitingContents()
    controller = StorageController(
        MemoryStructuredProvider(), contents, Queue(), Queue(), Queue()
    )
    client = _Client(None)  # type: ignore[arg-type]
    await controller._handle_meta(VisitId(1), FINALIZE)
    await controller._receive_file("lost", b"", client)
    contents.go_on.set()
    await controller._handle_meta(VisitId(1), FINALIZE, client)
    await controller._handle_meta(VisitId(2), FINALIZE, client)
    assert [success for *_, success in controller.finalize_tasks] == [True, True]


@pytest.mark.asyncio
async def test_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage_controller, "MAX_UNSAVED_BYTES", 100)
    running: Set[str] = set()
    go_on = asyncio.Event()

    class Contents(MemoryUnstructuredProvider):
        async def store_blob(self, filename: str, blob: bytes, *_: Any) -> None:
            running.add(filename)
            await go_on.wait()
            running.remove(filename)

    controller = StorageController(
        MemoryStructuredProvider(), Contents(), Queue(), Queue(), Queue()
    )
    clients = [_Client(None) for _ in range(3)]  # type: ignore[arg-type]

    async def send(client: _Client, names: str, size: int) -> None:
        for name in names:
            await controller._receive_file(name, bytes(size), client)

    big = asyncio.create_task(send(clients[0], "abc", 50))
    huge = asyncio.create_task(send(clients[1], "de", 1000))
    many = asyncio.create_task(send(clients[2], "fghijklmno", 1))
    await asyncio.sleep(0.1)
    assert (big.done(), huge.done(), many.done()) == (False, False, True)
    assert len(running) == storage_controller.MAX_UPLOADS
    assert [c.unsaved_bytes for c in clients] == [100, 1000, 10]
    go_on.set()
    await asyncio.gather(big, huge)
    await asyncio.sleep(0.1)
    assert [c.unsaved_bytes for c in clients] == [0, 0, 0]


@pytest.mark.asyncio
async def test_hanging_leveldb_does_not_stop_reading(tmp_path: Path) -> None:
    provider = LevelDbProvider(tmp_path / "content.ldb")
    await provider.init()
    batch = provider.content_batch
    write = SlowWrite(batch.write)
    provider.content_batch = SlowBatch(batch, write)
    controller = StorageController(
        MemoryStructuredProvider(), provider, Queue(), Queue(), Queue()
    )
    client = _Client(None)  # type: ignore[arg-type]
    names = [str(i) for i in range(2 * LDB_BATCH_SIZE)]
    async with asyncio.timeout(4):
        for name in names:
            await controller._receive_file(name, b"content", client)
        await write.has_started()
    assert client.uploads
    write.go_on.set()
    await asyncio.wait(client.uploads)
    await provider.flush_cache()
    assert all(provider.ldb.get(name.encode()) == b"content" for name in names)
    await provider.shutdown()


def gzip_provider(path: Path) -> LocalGzipProvider:
    return LocalGzipProvider(path)


def cloud_provider(provider: Any) -> Callable[[Path], Any]:
    def create(_: Path) -> Any:
        provider.file_system = MemoryFileSystem()
        return provider

    return create


@pytest.mark.parametrize(
    "create, function",
    [
        (gzip_provider, "openwpm.storage.local_storage.LocalGzipProvider._compress"),
        (
            cloud_provider(S3UnstructuredProvider("bucket", "s3")),
            "fsspec.implementations.memory.MemoryFileSystem.pipe_file",
        ),
        (
            cloud_provider(GcsUnstructuredProvider("project", "bucket", "gcs")),
            "fsspec.implementations.memory.MemoryFileSystem.pipe_file",
        ),
    ],
    ids=["gzip", "s3", "gcs"],
)
@pytest.mark.asyncio
async def test_slow_store(
    create: Callable[[Path], Any],
    function: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = create(tmp_path)
    store = SlowWrite(lambda *_, **__: provider)
    monkeypatch.setattr(function, store)
    task = asyncio.create_task(provider.store_blob("name", b"content"))
    await store.has_started()
    assert not task.done()
    task.cancel()
    store.go_on.set()
