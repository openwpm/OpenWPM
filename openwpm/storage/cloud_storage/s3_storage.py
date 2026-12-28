import asyncio
import logging
from typing import Any, Dict, Set

import pyarrow.parquet as pq
from botocore.exceptions import ClientError
from botocore.exceptions import ConnectionError as BotoConnectionError
from botocore.exceptions import SSLError
from pyarrow.lib import Table
from s3fs import S3FileSystem
from s3fs.core import S3_RETRYABLE_ERRORS

from ..arrow_storage import ArrowProvider
from ..storage_providers import TableName, UnstructuredStorageProvider

PASSING_STATUSES = {429, 500, 502, 503, 504, 509}
PASSING_CODES = {"Throttling", "XAmzContentSHA256Mismatch"}  # With status 400
# It also runs during an upload. On a slow line s3fs's 15 s are too short
READ_TIMEOUT = 120  # seconds


def _file_system(kwargs: Dict[str, Any]) -> S3FileSystem:
    # The libraries' own 15 attempts per request would take half an hour if the
    # server is silent
    config = {
        "read_timeout": READ_TIMEOUT,
        "retries": {"total_max_attempts": 1},
        **(kwargs.get("config_kwargs") or {}),
    }
    # Not shared, as a transaction applies to every user of the object
    file_system = S3FileSystem(
        **{**kwargs, "config_kwargs": config, "skip_instance_cache": True}
    )
    file_system.retries = 1
    return file_system


class S3StructuredProvider(ArrowProvider):
    """This class allows you to upload Parquet files to S3.

    S3StructuredProvider will by default store into
    base_path/visits/table_name in the given bucket.
    Pass a different sub_dir to change this.

    **kwargs get passed on to S3FileSystem.__init__
    Please look at https://s3fs.readthedocs.io/en/latest/api.html#s3fs.core.S3FileSystem
    for further information
    """

    file_system: S3FileSystem

    def __init__(
        self,
        bucket_name: str,
        base_path: str,
        sub_dir: str = "visits",
        compression: str = "zstd",
        **kwargs: Any,
    ) -> None:
        super().__init__(compression)
        self.kwargs = kwargs
        self.base_path = f"{bucket_name}/{base_path}/{sub_dir}/{{table_name}}"
        self._bucket_exists = False

    def __str__(self) -> str:
        return f"S3FS:{self.base_path.removesuffix('/{table_name}')}"

    async def init(self) -> None:
        await super(S3StructuredProvider, self).init()
        self.file_system = _file_system(self.kwargs)

    async def write_table(
        self, table_name: TableName, table: Table, basename_template: str
    ) -> None:
        await asyncio.to_thread(self._upload, table_name, table, basename_template)

    def _upload(
        self, table_name: TableName, table: Table, basename_template: str
    ) -> None:
        self.file_system.start_transaction()
        pq.write_to_dataset(
            table,
            self.base_path.format(table_name=table_name),
            filesystem=self.file_system,
            compression=self.compression,
            basename_template=basename_template,
            create_dir=not self._bucket_exists,  # Its check may wait for two timeouts
        )
        self.file_system.end_transaction()
        self._bucket_exists = True


class S3UnstructuredProvider(UnstructuredStorageProvider):
    """This class allows you to upload arbitrary bytes to S3.
    They will be stored under bucket_name/base_path/filename

    **kwargs get passed on to S3FileSystem.__init__
    Please look at https://s3fs.readthedocs.io/en/latest/api.html#s3fs.core.S3FileSystem
    for further information
    """

    file_system: S3FileSystem

    def __init__(self, bucket_name: str, base_path: str, **kwargs: Any) -> None:
        super().__init__()
        self.kwargs = kwargs
        self.bucket_name = bucket_name
        self.base_path = base_path
        self.base_path = f"{bucket_name}/{base_path}/{{filename}}"

        self.file_name_cache: Set[str] = set()
        """The set of all filenames ever uploaded, checked before uploading"""
        self.logger = logging.getLogger("openwpm")

    async def init(self) -> None:
        self.file_system = _file_system(self.kwargs)

    async def store_blob(
        self, filename: str, blob: bytes, overwrite: bool = False
    ) -> None:
        await asyncio.to_thread(self._store_blob, filename, blob, overwrite)

    def _store_blob(self, filename: str, blob: bytes, overwrite: bool) -> None:
        target_path = self.base_path.format(filename=filename)
        if not overwrite and (
            filename in self.file_name_cache or self.file_system.exists(target_path)
        ):
            self.logger.info("Not saving out file %s as it already exists", filename)
            return

        self.file_system.pipe_file(target_path, blob)

        self.file_name_cache.add(filename)

    def may_recover(self, error: Exception) -> bool:
        if isinstance(error, SSLError):  # A ConnectionError. The certificate is wrong
            return False
        if isinstance(error, (*S3_RETRYABLE_ERRORS, BotoConnectionError, TimeoutError)):
            return True
        if not isinstance(error.__cause__, ClientError):
            return False
        answer = error.__cause__.response  # s3fs drops it
        return (
            answer.get("ResponseMetadata", {}).get("HTTPStatusCode") in PASSING_STATUSES
            or answer.get("Error", {}).get("Code") in PASSING_CODES
        )

    async def flush_cache(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass
