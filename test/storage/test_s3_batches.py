"""Batches while S3 is away for a moment or longer"""

import asyncio
from pathlib import Path
from queue import Queue
from typing import Any
from unittest.mock import Mock

import pyarrow.dataset as ds
import pytest

from openwpm.storage import arrow_storage
from openwpm.storage.cloud_storage.s3_storage import S3StructuredProvider
from openwpm.storage.storage_controller import StorageController
from openwpm.storage.storage_providers import TableName
from openwpm.types import VisitId

from .test_storage_providers import CloudFileSystem

HISTORY = TableName("crawl_history")
AWAY = OSError("Service Unavailable")

pytestmark = [pytest.mark.pyonly, pytest.mark.asyncio]


async def make_provider(tmp_path: Path) -> S3StructuredProvider:
    provider = S3StructuredProvider(str(tmp_path), "crawl")
    await provider.init()
    provider.file_system = CloudFileSystem(auto_mkdir=True, skip_instance_cache=True)
    return provider


def stored_visits(tmp_path: Path) -> Any:
    rows = ds.dataset(tmp_path / "crawl" / "visits" / HISTORY).to_table()
    return sorted(rows["visit_id"].to_pylist())


async def finalize(provider: S3StructuredProvider, visit_id: int) -> Any:
    row = {"visit_id": visit_id, "browser_id": 1}
    await provider.store_record(HISTORY, VisitId(visit_id), row)
    return await provider.finalize_visit_id(VisitId(visit_id))


async def test_outage_does_not_hold_up_visits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """They wait for each other's flush, so it must not repeat anything"""
    provider = await make_provider(tmp_path)
    upload = Mock(side_effect=AWAY)
    with monkeypatch.context() as away:
        away.setattr(provider, "_upload", upload)
        tokens = [await finalize(provider, 1)]
        with pytest.raises(OSError):
            await provider.flush_cache()
        tokens += [await finalize(provider, visit_id) for visit_id in range(2, 7)]
        assert upload.call_count == 6
        assert not any(token.done() for token in tokens)
    await provider.flush_cache()
    await asyncio.wait_for(asyncio.gather(*tokens), 5)
    assert stored_visits(tmp_path) == [1, 2, 3, 4, 5, 6]


@pytest.mark.parametrize("failures, is_saved", [(1, True), (2, True), (3, False)])
async def test_only_batch_at_shutdown(
    failures: int, is_saved: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(arrow_storage, "LAST_FLUSH_PAUSES", (0, 0))
    provider = await make_provider(tmp_path)
    store = provider._upload
    results = iter([AWAY] * failures)

    def upload(*args: Any) -> None:
        if error := next(results, None):
            raise error
        store(*args)

    monkeypatch.setattr(provider, "_upload", upload)
    completed: Any = Queue()
    controller = StorageController(provider, None, Queue(), completed, Queue())
    row = {"visit_id": 1, "browser_id": 1}
    await controller.store_record(HISTORY, VisitId(1), row)
    token = await controller.finalize_visit_id(VisitId(1), success=True)
    controller.finalize_tasks.append((VisitId(1), token, True))
    reports = asyncio.create_task(controller.update_completion_queue())
    if is_saved:
        await controller.shutdown(reports)
        assert completed.get_nowait() == (1, True)
        assert stored_visits(tmp_path) == [1]
    else:
        with pytest.raises(OSError):
            await controller.shutdown(reports)
        reports.cancel()
    assert completed.empty()


async def test_slow_failure_at_shutdown_is_not_repeated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(arrow_storage, "MAX_REPEATED_WRITE", -1)
    provider = await make_provider(tmp_path)
    upload = Mock(side_effect=AWAY)
    monkeypatch.setattr(provider, "_upload", upload)
    await finalize(provider, 1)
    with pytest.raises(OSError):
        await provider.flush_at_shutdown()
    assert upload.call_count == 1


async def test_failure_after_slow_files_at_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The limit is per file, or a slow line would have no repetition"""
    monkeypatch.setattr(arrow_storage, "LAST_FLUSH_PAUSES", (0,))
    now = asyncio.get_running_loop().time
    skipped = 0

    provider = await make_provider(tmp_path)
    monkeypatch.setattr(
        asyncio.get_running_loop(), "time", lambda: now() + skipped, raising=False
    )
    store = provider._upload
    results = iter([None, None, AWAY])

    def upload(*args: Any) -> None:
        nonlocal skipped
        if error := next(results, None):
            raise error
        skipped += arrow_storage.MAX_REPEATED_WRITE
        store(*args)

    monkeypatch.setattr(provider, "_upload", upload)
    tables = [HISTORY, TableName("incomplete_visits"), TableName("navigations")]
    for table in tables:
        await provider.store_record(table, VisitId(1), {"visit_id": 1, "browser_id": 1})
    token = await provider.finalize_visit_id(VisitId(1))
    await provider.flush_at_shutdown()
    await asyncio.wait_for(token, 5)
    assert all((tmp_path / "crawl" / "visits" / table).exists() for table in tables)


async def test_failed_bucket_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a 503 s3fs tries to create the bucket, which may be forbidden"""
    monkeypatch.setattr(arrow_storage, "LAST_FLUSH_PAUSES", (0,))
    provider = await make_provider(tmp_path)
    check = Mock(side_effect=[PermissionError("Access Denied"), None])
    monkeypatch.setattr(provider.file_system, "mkdir", check)
    await finalize(provider, 1)
    await provider.flush_at_shutdown()
    assert check.call_count == 2
    await finalize(provider, 2)
    await provider.flush_cache()
    assert check.call_count == 2  # The bucket is known to exist
    assert stored_visits(tmp_path) == [1, 2]
