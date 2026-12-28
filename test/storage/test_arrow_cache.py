import asyncio
from typing import Awaitable, Dict

import pytest
from pandas import DataFrame
from pyarrow import Table

from openwpm.mp_logger import MPLogger
from openwpm.storage import arrow_storage
from openwpm.storage.arrow_storage import CACHE_SIZE
from openwpm.storage.in_memory_storage import MemoryArrowProvider
from openwpm.storage.storage_providers import TableName
from openwpm.types import VisitId
from test.storage.test_values import dt_test_values


@pytest.mark.asyncio
async def test_arrow_cache(mp_logger: MPLogger, test_values: dt_test_values) -> None:
    prov = MemoryArrowProvider()
    await prov.init()
    site_visit = test_values[0][TableName("site_visits")]
    for j in range(5):  # Testing that the cache works repeatedly
        d: Dict[VisitId, Awaitable[None]] = {}
        for i in range(CACHE_SIZE + 1):
            visit_id = VisitId(i + j * 1000)
            site_visit["visit_id"] = visit_id
            await prov.store_record(TableName("site_visits"), visit_id, site_visit)
            d[visit_id] = await prov.finalize_visit_id(visit_id)

        for visit_id in d:
            await d[visit_id]

        await asyncio.sleep(1)
        handle = prov.handle
        # The queue should not be empty at this point
        handle.poll_queue(block=False)

        assert len(handle.storage["site_visits"]) == j + 1
        table = handle.storage["site_visits"][j]

        df: DataFrame = table.to_pandas()
        for row in df.itertuples(index=False):
            del d[row.visit_id]

        assert len(d) == 0
    await prov.shutdown()


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_flush_can_be_retried_after_failed_write() -> None:
    written = []

    class FlakyProvider(MemoryArrowProvider):
        fail = True

        async def write_table(
            self, table_name: TableName, table: Table, basename_template: str
        ) -> None:
            if table_name == "callstacks" and self.fail:
                self.fail = False
                raise OSError("503 SlowDown")
            written.append((table_name, table.num_rows))

    prov = FlakyProvider()
    await prov.init()
    visit_id = VisitId(1)
    for table in ("crawl_history", "callstacks"):
        row = {"visit_id": visit_id, "browser_id": 1, "request_id": 1}
        await prov.store_record(TableName(table), visit_id, row)
    token = await prov.finalize_visit_id(visit_id)
    with pytest.raises(OSError):
        await prov.flush_cache()
    await asyncio.sleep(0)
    assert not token.done()

    await asyncio.wait_for(prov.flush_cache(), timeout=5)
    await asyncio.wait_for(token, timeout=5)
    assert written == [("crawl_history", 1), ("callstacks", 1)]


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_failed_flush_of_a_full_cache_is_repeated_at_the_next_visit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(arrow_storage, "CACHE_SIZE", 2)
    written = []

    class FlakyProvider(MemoryArrowProvider):
        fail = True

        async def write_table(
            self, table_name: TableName, table: Table, basename_template: str
        ) -> None:
            if self.fail:
                self.fail = False
                raise OSError("503 SlowDown")
            written.append(table["visit_id"].to_pylist())

    prov = FlakyProvider()
    await prov.init()
    for visit_id in map(VisitId, range(4)):
        assert written == []
        row = {"visit_id": visit_id, "browser_id": 1}
        await prov.store_record(TableName("crawl_history"), visit_id, row)
        await prov.finalize_visit_id(visit_id)
    assert written == [[0, 1, 2], [3]]


@pytest.mark.pyonly
def test_outdated_write_table_is_refused_at_the_start() -> None:
    class OutdatedProvider(MemoryArrowProvider):
        async def write_table(  # type: ignore[override]
            self, table_name: TableName, table: Table
        ) -> None:
            pass

    with pytest.raises(TypeError, match="too many positional arguments"):
        OutdatedProvider()


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_finalize_survives_failed_cache_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(arrow_storage, "CACHE_SIZE", 0)
    written = []

    class FlakyProvider(MemoryArrowProvider):
        fail = True

        async def write_table(
            self, table_name: TableName, table: Table, basename_template: str
        ) -> None:
            if self.fail:
                self.fail = False
                raise OSError("503 SlowDown")
            written.extend(table["visit_id"].to_pylist())

    prov = FlakyProvider()
    await prov.init()
    tokens = []
    for visit_id in (VisitId(1), VisitId(2)):
        row = {"visit_id": visit_id, "browser_id": 1}
        await prov.store_record(TableName("crawl_history"), visit_id, row)
        tokens.append(await prov.finalize_visit_id(visit_id))
    await asyncio.wait_for(asyncio.gather(*tokens), timeout=5)
    assert written == [1, 2]
