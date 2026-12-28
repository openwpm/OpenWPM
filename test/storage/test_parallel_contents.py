"""Contents are stored while storage goes on reading"""

import asyncio
import base64
import time
from pathlib import Path
from queue import Queue
from typing import Any, Callable, Iterator, List, Set

import pytest
from fsspec.implementations.memory import MemoryFileSystem

from openwpm.storage import storage_controller
from openwpm.storage.cloud_storage.gcp_storage import GcsUnstructuredProvider
from openwpm.storage.cloud_storage.s3_storage import S3UnstructuredProvider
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
    VisitState,
    _Client,
)
from openwpm.storage.storage_providers import TableName
from openwpm.types import BrowserId, VisitId

from .test_confirm_visit import Storage as ConfirmStorage
from .test_slow_write import SlowBatch, SlowWrite
from .test_storage_controller import COOKIE_CHANGE, FINALIZE

CHANGES = TableName("storage_changes")
SLOW = 1.0  # seconds

pytestmark = pytest.mark.pyonly


class Contents(LocalGzipProvider):
    """Files named slow* take a second, lost* fail after one"""

    async def store_blob(
        self, filename: str, blob: bytes, overwrite: bool = False
    ) -> None:
        with (self.storage_path / "calls").open("a") as f:
            f.write(filename + "\n")
        if filename.startswith(("slow", "lost")):
            await asyncio.sleep(SLOW)
        if filename.startswith("lost"):
            raise OSError("No space left on device")
        await super().store_blob(filename, blob, overwrite)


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
        return self.sock.confirm_visit(VisitId(visit), BrowserId(browser))

    def has(self, name: str) -> bool:
        return (self.path / f"{name}.zip").exists()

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

    class Contents:
        async def store_blob(self, filename: str, blob: bytes) -> None:
            running.add(filename)
            await go_on.wait()
            running.remove(filename)

    controller = StorageController(
        MemoryStructuredProvider(), Contents(), Queue(), Queue(), Queue()  # type: ignore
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
