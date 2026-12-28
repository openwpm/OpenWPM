"""Storage goes on reading while a batch or contents are being written"""

import asyncio
import logging
import socket
import struct
import threading
from pathlib import Path
from queue import Queue
from typing import Any, List, Tuple

import plyvel
import pyarrow.parquet as pq
import pytest

from openwpm.storage import arrow_storage, storage_controller
from openwpm.storage.cloud_storage.gcp_storage import GcsStructuredProvider
from openwpm.storage.cloud_storage.s3_storage import S3StructuredProvider
from openwpm.storage.in_memory_storage import MemoryArrowProvider
from openwpm.storage.leveldb import LevelDbProvider
from openwpm.storage.local_storage import LocalArrowProvider
from openwpm.storage.storage_controller import DataSocket, StorageController
from openwpm.storage.storage_providers import TableName
from openwpm.types import VisitId

from .test_storage_providers import CloudFileSystem

HISTORY = TableName("crawl_history")

pytestmark = [pytest.mark.pyonly, pytest.mark.asyncio]


class SlowWrite:
    """Lets the first call of a function wait until `go_on` is set"""

    def __init__(self, function: Any) -> None:
        self.function = function
        self.started, self.go_on = threading.Event(), threading.Event()
        self.running = 0
        self.max_running = 0

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        self.started.set()
        # A write in the event loop ends here, and the test fails
        assert self.go_on.wait(5), "Nothing else ran during the write"
        try:
            return self.function(*args, **kwargs)
        finally:
            self.running -= 1

    async def has_started(self) -> None:
        assert await asyncio.to_thread(self.started.wait, 5)


@pytest.mark.parametrize("name", ["local", "s3", "gcs"])
async def test_batch(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider: Any = {
        "local": lambda: LocalArrowProvider(tmp_path / "crawl" / "visits"),
        "s3": lambda: S3StructuredProvider(str(tmp_path), "crawl"),
        "gcs": lambda: GcsStructuredProvider("project", str(tmp_path), "crawl"),
    }[name]()
    await arrow_storage.ArrowProvider.init(provider)
    provider.file_system = CloudFileSystem(auto_mkdir=True, skip_instance_cache=True)
    write = SlowWrite(pq.write_to_dataset)
    monkeypatch.setattr(pq, "write_to_dataset", write)

    async def finalize(visit_id: int) -> "asyncio.Task[None]":
        row = {"visit_id": visit_id, "browser_id": 1}
        await provider.store_record(HISTORY, VisitId(visit_id), row)
        return await provider.finalize_visit_id(VisitId(visit_id))

    first = await finalize(1)
    # Shutdown cancels the periodic flush
    flush = asyncio.create_task(provider.flush_cache())
    await write.has_started()
    flush.cancel()
    second = asyncio.create_task(finalize(2))
    await asyncio.sleep(0.1)
    assert not first.done() and not second.done()
    assert provider.waiting_records == 1

    write.go_on.set()
    await asyncio.wait_for(first, 5)
    assert provider.waiting_records == 0
    token = await second
    assert not token.done()
    await provider.flush_cache()
    await asyncio.wait_for(token, 5)
    assert write.max_running == 1
    files = (tmp_path / "crawl" / "visits" / HISTORY).glob("*.parquet")
    visits = [pq.read_table(f)["visit_id"].to_pylist() for f in files]
    assert sorted(visits) == [[1], [2]]


@pytest.mark.parametrize("name", ["s3", "gcs"])
async def test_batches_have_their_own_file_system(name: str) -> None:
    """Its transactions would include the files of others"""
    provider: Any = {
        "s3": lambda: S3StructuredProvider("bucket", "crawl", anon=True),
        "gcs": lambda: GcsStructuredProvider("project", "bucket", "crawl", "anon"),
    }[name]()
    await provider.init()
    options = dict(provider.file_system.storage_options)
    options.pop("skip_instance_cache", None)
    assert provider.file_system is not type(provider.file_system)(**options)


class SlowBatch:
    """A LevelDB batch cannot be patched"""

    def __init__(self, batch: Any, write: Any) -> None:
        self.batch, self.write = batch, write

    def put(self, key: bytes, value: bytes) -> None:
        self.batch.put(key, value)

    def append(self, other: Any) -> None:
        self.batch.append(getattr(other, "batch", other))


@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("fails", [False, True])
async def test_leveldb(tmp_path: Path, fails: bool, cancelled: bool) -> None:
    provider = LevelDbProvider(tmp_path / "content.ldb")
    await provider.init()
    await provider.store_blob("a", b"old")
    await provider.store_blob("c", b"c")
    batch = provider.content_batch
    failures = [OSError("No space left on device")] if fails else []

    def write_batch() -> None:
        if failures:
            raise failures.pop()
        batch.write()

    write = SlowWrite(write_batch)
    provider.content_batch = SlowBatch(batch, write)

    first = asyncio.create_task(provider.flush_cache())
    await write.has_started()
    if cancelled:
        first.cancel()
    await provider.store_blob("a", b"new", overwrite=True)
    await provider.store_blob("b", b"b")
    second = asyncio.create_task(provider.flush_cache())
    await asyncio.sleep(0.1)
    assert first.done() == cancelled and not second.done()
    # The shielded flush of a cancelled caller fails with nobody to retrieve it
    flushes = asyncio.all_tasks() - {asyncio.current_task()}
    write.go_on.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    await asyncio.gather(*flushes, return_exceptions=True)
    error = asyncio.CancelledError if cancelled else OSError if fails else type(None)
    assert [type(r) for r in results] == [error, type(None)]
    assert write.max_running == 1
    await provider.shutdown()
    with plyvel.DB(str(tmp_path / "content.ldb")) as db:
        stored: List[Tuple[bytes, bytes]] = list(db)
    assert stored == [(b"a", b"new"), (b"b", b"b"), (b"c", b"c")]


async def test_crawl_goes_on_while_its_store_is_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    provider = LocalArrowProvider(tmp_path)
    await provider.init()

    async def store(visit_id: int) -> None:
        row = {"visit_id": visit_id, "browser_id": 1}
        await provider.store_record(HISTORY, VisitId(visit_id), row)

    async def refuse(*_: Any) -> None:
        await store(9)
        assert provider.waiting_records == 1
        raise OSError("Connection refused")

    for visit_id in (1, 2):
        await store(visit_id)
        await provider.finalize_visit_id(VisitId(visit_id))
    with monkeypatch.context() as m, caplog.at_level(logging.WARNING, "openwpm"):
        m.setattr(provider, "write_table", refuse)
        for waiting in (3, 4):
            with pytest.raises(OSError):
                await provider.flush_cache()
            assert provider.waiting_records == 0
            assert f"{waiting} records wait in memory" in caplog.text
    token = await provider.finalize_visit_id(VisitId(9))
    await asyncio.wait_for(token, 5)
    files = (tmp_path / HISTORY).glob("*.parquet")
    visits = [v for f in files for v in pq.read_table(f)["visit_id"].to_pylist()]
    assert sorted(visits) == [1, 2, 9, 9]


async def test_waiting_records_are_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage_controller, "STATUS_UPDATE_INTERVAL", 0.01)
    provider = MemoryArrowProvider()
    monkeypatch.setattr(MemoryArrowProvider, "waiting_records", 7)
    status: "Queue[int]" = Queue()
    controller = StorageController(provider, None, status, Queue(), Queue())
    update = asyncio.create_task(controller.update_status_queue())
    await asyncio.sleep(0.1)
    update.cancel()
    assert status.get_nowait() == 7


async def test_shutdown_after_a_reset_during_a_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The visit is stored once the write ends, so shutdown has to wait for it"""
    contents = LevelDbProvider(tmp_path / "content.ldb")
    flush = contents.flush_cache
    started, go_on = asyncio.Event(), asyncio.Event()

    async def slow_flush() -> None:
        started.set()
        await go_on.wait()
        await flush()

    monkeypatch.setattr(contents, "flush_cache", slow_flush)
    status: Any = Queue()
    status.cancel_join_thread = lambda: None
    completed: Any = Queue()
    signal: Any = Queue()
    controller = StorageController(
        LocalArrowProvider(tmp_path), contents, status, completed, signal
    )
    run = asyncio.create_task(controller._run())
    browser = DataSocket(await asyncio.to_thread(status.get), "Browser-1")
    browser.store_record(HISTORY, VisitId(1), {"browser_id": 1})
    browser.finalize_visit_id(VisitId(1), True)
    await asyncio.wait_for(started.wait(), 5)
    # Closing with a linger time of 0 resets the connection
    browser.socket.sock.setsockopt(
        socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
    )
    browser.socket.sock.close()
    signal.put("SHUTDOWN")
    await asyncio.wait([run], timeout=0.5)
    go_on.set()
    await asyncio.wait_for(run, 5)
    assert completed.get_nowait() == (1, True) and completed.empty()
    [file] = (tmp_path / HISTORY).glob("*.parquet")
    assert pq.read_table(file)["visit_id"].to_pylist() == [1]
