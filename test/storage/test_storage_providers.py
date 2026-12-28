import asyncio
import gc
import io
import json
import os
import sqlite3
import threading
from functools import partial
from pathlib import Path
from typing import Any, Callable, Coroutine, Dict, List, Tuple

import gcsfs.core
import pyarrow.dataset as ds
import pyarrow.parquet as pq
import pytest
from fsspec.implementations.local import LocalFileOpener, LocalFileSystem
from fsspec.implementations.memory import MemoryFileSystem
from multiprocess import Process
from pandas import DataFrame
from pyarrow.parquet import ParquetDataset

from openwpm.storage import arrow_storage
from openwpm.storage.arrow_storage import ArrowProvider
from openwpm.storage.cloud_storage import gcp_storage
from openwpm.storage.cloud_storage.gcp_storage import (
    GcsStructuredProvider,
    GcsUnstructuredProvider,
)
from openwpm.storage.cloud_storage.s3_storage import (
    S3StructuredProvider,
    S3UnstructuredProvider,
)
from openwpm.storage.in_memory_storage import (
    MemoryArrowProvider,
    MemoryStructuredProvider,
    MemoryUnstructuredProvider,
)
from openwpm.storage.local_storage import LocalArrowProvider
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.storage.storage_controller import INVALID_VISIT_ID
from openwpm.storage.storage_providers import (
    StructuredStorageProvider,
    TableName,
    UnstructuredStorageProvider,
)
from openwpm.types import VisitId

from .fixtures import (
    memory_arrow,
    memory_structured,
    structured_scenarios,
    unstructured_scenarios,
)
from .test_values import dt_test_values


@pytest.mark.usefixtures("mp_logger")
@pytest.mark.asyncio
async def test_local_arrow_storage_provider(
    tmp_path: Path, test_values: dt_test_values
) -> None:
    test_table, visit_ids = test_values
    structured_provider = LocalArrowProvider(tmp_path)
    await structured_provider.init()
    for table_name, test_data in test_table.items():
        await structured_provider.store_record(
            TableName(table_name), test_data["visit_id"], test_data
        )
    token_list = []
    for i in visit_ids:
        token_list.append(await structured_provider.finalize_visit_id(i))
    await structured_provider.flush_cache()
    await asyncio.gather(*token_list)
    for table_name, test_data in test_table.items():
        dataset = ParquetDataset(tmp_path / table_name)
        df: DataFrame = dataset.read().to_pandas()
        assert df.shape[0] == 1
        for row in df.itertuples(index=False):
            if test_data["visit_id"] == INVALID_VISIT_ID:
                del test_data["visit_id"]
            assert row._asdict() == test_data


@pytest.mark.parametrize("structured_provider", structured_scenarios, indirect=True)
@pytest.mark.asyncio
async def test_basic_access(structured_provider: StructuredStorageProvider) -> None:
    data = {
        "visit_id": 2,
        "browser_id": 3,
        "site_url": "https://example.com",
    }

    await structured_provider.init()

    await structured_provider.store_record(TableName("site_visits"), VisitId(2), data)
    token = await structured_provider.finalize_visit_id(VisitId(2))
    await structured_provider.flush_cache()
    if token is not None:
        await token
    await structured_provider.shutdown()


@pytest.mark.parametrize("unstructured_provider", unstructured_scenarios, indirect=True)
@pytest.mark.asyncio
async def test_basic_unstructured_storing(
    unstructured_provider: UnstructuredStorageProvider,
) -> None:
    test_string = "This is my test string"
    blob = test_string.encode()
    await unstructured_provider.init()
    await unstructured_provider.store_blob("test", blob)
    await unstructured_provider.flush_cache()
    await unstructured_provider.shutdown()


@pytest.mark.pyonly
@pytest.mark.asyncio
async def test_sqlite_adds_receiver_to_old_database(tmp_path: Path) -> None:
    db_path = tmp_path / "crawl-data.sqlite"
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE javascript(id INTEGER PRIMARY KEY, symbol TEXT)")
    con.close()
    provider = SQLiteStorageProvider(db_path)
    await provider.init()
    await provider.store_record(
        TableName("javascript"),
        VisitId(1),
        {"symbol": "AudioNode.connect", "receiver": "GainNode"},
    )
    await provider.shutdown()
    con = sqlite3.connect(db_path)
    rows = con.execute("SELECT symbol, receiver FROM javascript").fetchall()
    con.close()
    assert rows == [("AudioNode.connect", "GainNode")]


# Does not fit into a pipe's buffer. Compare only its length: CI stalls for
# minutes on a line this long, and a failed assertion would print it.
LARGE = "x" * 2**20


def run_in_process(function: Callable[[], Coroutine[Any, Any, None]]) -> None:
    process = Process(target=lambda: asyncio.run(function()), daemon=True)
    process.start()
    process.join(10)
    assert process.exitcode == 0


@pytest.mark.pyonly
@pytest.mark.parametrize(
    "structured_provider", [memory_structured, memory_arrow], indirect=True
)
def test_memory_structured_provider_is_readable_after_exit(
    structured_provider: MemoryStructuredProvider | MemoryArrowProvider,
) -> None:
    async def store() -> None:
        visit_id = VisitId(2)
        data = {"visit_id": visit_id, "browser_id": 3, "site_url": LARGE}
        await structured_provider.init()
        await structured_provider.store_record(TableName("site_visits"), visit_id, data)
        await structured_provider.finalize_visit_id(visit_id)
        await structured_provider.flush_cache()

    run_in_process(store)
    structured_provider.handle.poll_queue()
    (stored,) = structured_provider.handle.storage["site_visits"]
    if isinstance(structured_provider, MemoryArrowProvider):
        (stored,) = stored.to_pylist()
    assert len(stored["site_url"]) == len(LARGE)


@pytest.mark.pyonly
def test_memory_unstructured_provider_is_readable_after_exit() -> None:
    provider = MemoryUnstructuredProvider()
    blob = LARGE.encode()
    run_in_process(partial(provider.store_blob, "test", blob, compressed=False))
    provider.handle.poll_queue()
    (stored,) = provider.handle.storage["test"]
    assert len(stored) == len(blob)


@pytest.mark.parametrize(
    "provider",
    [
        S3UnstructuredProvider("bucket", "blobs"),
        GcsUnstructuredProvider("project", "bucket", "blobs"),
    ],
    ids=["s3", "gcs"],
)
@pytest.mark.asyncio
async def test_cloud_providers_upload_a_blob_once(
    provider: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    file_system = MemoryFileSystem()
    uploads = []

    def pipe_file(path: str, value: bytes, **_: Any) -> None:
        uploads.append(path)
        MemoryFileSystem.pipe_file(file_system, path, value)

    monkeypatch.setattr(file_system, "pipe_file", pipe_file)
    provider.file_system = file_system
    for _ in range(3):
        await provider.store_blob("hash", b"value")
    assert uploads == ["bucket/blobs/hash"]
    assert file_system.cat("bucket/blobs/hash") == b"value"
    file_system.rm("bucket", recursive=True)


class CloudFileSystem(LocalFileSystem):
    """Pyarrow would replace a LocalFileSystem by its own"""


@pytest.mark.pyonly
@pytest.mark.parametrize("cloud", ["s3", "gcs"])
@pytest.mark.asyncio
async def test_lost_answer_duplicates_no_rows(
    cloud: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider: S3StructuredProvider | GcsStructuredProvider
    if cloud == "s3":
        provider = S3StructuredProvider(str(tmp_path), "crawl")
    else:
        provider = GcsStructuredProvider("project", str(tmp_path), "crawl")
    store = LocalFileOpener.commit
    contents = []

    def store_and_lose_answer(file: LocalFileOpener) -> None:
        store(file)
        contents.append(Path(file.path).read_bytes())
        if len(contents) == 1:
            raise OSError("Connection reset by peer")

    monkeypatch.setattr(LocalFileOpener, "commit", store_and_lose_answer)
    await ArrowProvider.init(provider)
    provider.file_system = CloudFileSystem(auto_mkdir=True, skip_instance_cache=True)
    table = TableName("crawl_history")

    async def finalize(visit_id: VisitId) -> asyncio.Task[None]:
        row = {"visit_id": visit_id, "browser_id": 1}
        await provider.store_record(table, visit_id, row)
        return await provider.finalize_visit_id(visit_id)

    tokens = [await finalize(VisitId(1))]
    with pytest.raises(OSError, match="Connection reset"):
        await provider.flush_cache()
    tokens.append(await finalize(VisitId(2)))
    await provider.flush_cache()
    await asyncio.wait_for(asyncio.gather(*tokens), timeout=5)

    rows = ds.dataset(tmp_path / "crawl" / "visits" / table).to_table()
    assert sorted(rows["visit_id"].to_pylist()) == [1, 2]
    # Then it does not matter which of the complete uploads the server applies last
    assert contents[0] == contents[1]


class FakeGCS(gcsfs.core.GCSFileSystem):
    """Only the server is fake. One request fails."""

    def __init__(self, failure: str) -> None:
        super().__init__(token="anon", skip_instance_cache=True)
        self.failure = failure
        self.uploads: List[bytes] = []
        self.objects: Dict[str, bytes] = {}

    async def _request(
        self, method: str, path: str, *_: Any, headers: Any = None, **kwargs: Any
    ) -> Tuple[int, Dict[str, str], None, bytes]:
        if method == "GET":
            raise FileNotFoundError(path)
        if method == "DELETE" or path == "b":  # Discard an upload, create a bucket
            return 200, {}, None, b"{}"
        if kwargs.get("uploadType") == "resumable":
            self.uploads.append(b"")
            location = f"{kwargs['json']['name']}#{len(self.uploads) - 1}"
            return 200, {"Location": location}, None, b""
        if kwargs.get("uploadType") == "multipart":
            _, metadata, content, *_ = kwargs["data"].split(b"--==0==")
            name = json.loads(metadata.split(b"\n\n")[1])["name"]
            self.objects[name] = content.split(b"\n\n", 1)[1][:-1]
            return 200, {}, None, b"{}"
        name, upload = path.split("#")
        is_last = not headers["Content-Range"].endswith("/*")
        if self.failure == "chunk refused" and not is_last:
            self.failure = ""
            raise OSError("Connection reset by peer")
        self.uploads[int(upload)] += bytes(kwargs["data"] or b"")
        content = self.uploads[int(upload)]
        if not is_last:
            return 308, {"Range": f"bytes=0-{len(content) - 1}"}, None, b""
        self.objects[name] = content
        if self.failure == "last answer lost":
            self.failure = ""
            raise OSError("Connection reset by peer")
        return 200, {}, None, b"{}"


@pytest.mark.pyonly
@pytest.mark.parametrize(
    "blob",
    [b"<p>\n--==0==--\n</p>", b"", bytes(2**18), bytes(2**18 + 1)],
    ids=["gcsfs's boundary", "empty", "one chunk", "two chunks"],
)
@pytest.mark.asyncio
async def test_gcs_stores_contents_unchanged(
    blob: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gcp_storage, "CHUNK_SIZE", 2**18)
    provider = GcsUnstructuredProvider("project", "bucket", "blobs")
    provider.file_system = file_system = FakeGCS("")
    await provider.store_blob("hash", blob)
    assert file_system.objects == {"blobs/hash": blob}


@pytest.mark.pyonly
@pytest.mark.parametrize("failure", ["chunk refused", "last answer lost"])
@pytest.mark.asyncio
async def test_failed_gcs_upload_does_not_replace_the_retry(failure: str) -> None:
    provider = GcsStructuredProvider("project", "bucket", "crawl")
    await ArrowProvider.init(provider)
    provider.file_system = file_system = FakeGCS(failure)
    for _ in range(14):  # 7 MB compressed, gcsfs starts to upload at 5
        value = os.urandom(500_000).hex()
        row = {"visit_id": 1, "browser_id": 1, "time_stamp": "", "value": value}
        await provider.store_record(TableName("javascript"), VisitId(1), row)
    await provider.finalize_visit_id(VisitId(1))
    with pytest.raises(OSError, match="Connection reset"):
        await provider.flush_cache()
    await provider.flush_cache()

    gc.collect()
    # gcsfs closes collected files in a thread
    closed = threading.Event()
    gcsfs.core._start_deferred_close_worker().put(closed.set)
    assert closed.wait(20)
    (stored,) = file_system.objects.values()
    assert pq.read_table(io.BytesIO(stored)).num_rows == 14


@pytest.mark.asyncio
async def test_arrow_splits_records_that_exceed_a_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(arrow_storage, "MAX_BATCH_CHARACTERS", 1000)
    values = ["x" * length for length in (400, 400, 400, 5000, 10, 10)]
    provider = LocalArrowProvider(tmp_path)
    await provider.init()
    for value in values:
        await provider.store_record(
            TableName("storage_changes"),
            VisitId(1),
            {
                "visit_id": 1,
                "browser_id": 1,
                "storage_type": "local",
                "operation": "set",
                "time_stamp": "now",
                "new_value": value,
            },
        )
    token = await provider.finalize_visit_id(VisitId(1))
    batches = provider._batches[TableName("storage_changes")]
    assert [batch.num_rows for batch in batches] == [2, 1, 1, 2]
    await provider.flush_cache()
    assert token is not None
    await token
    table = ParquetDataset(tmp_path / "storage_changes").read()
    assert sorted(table["new_value"].to_pylist()) == sorted(values)
