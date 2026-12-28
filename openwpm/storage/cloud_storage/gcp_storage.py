import asyncio
import logging
from typing import Optional, Set

import pyarrow.parquet as pq
from aiohttp import ClientConnectorCertificateError, ClientTimeout
from gcsfs import GCSFileSystem
from gcsfs.retry import HttpError, is_retriable
from google.auth.exceptions import GoogleAuthError, TransportError
from pyarrow.lib import Table

from ..arrow_storage import ArrowProvider
from ..storage_providers import TableName, UnstructuredStorageProvider

CHUNK_SIZE = 2**20  # A multiple of 256 kB
# Per chunk, as gcsfs has none. So 8 at once need 140 kB/s. Not sock_read, after which
# gcsfs repeats the request five times
TIMEOUT = ClientTimeout(total=60, sock_connect=5)


class GcsStructuredProvider(ArrowProvider):
    """This class allows you to upload Parquet files to GCS.
    This might not actually be the thing that we want to do
    long term but seeing as GCS is the S3 equivalent of GCP
    it is the easiest way forward.

    Inspired by the old S3Aggregator structure the GcsStructuredProvider
    will by default store into
    base_path/visits/table_name in the given bucket.

    Pass a different sub_dir to change this.
    """

    file_system: GCSFileSystem

    def __init__(
        self,
        project: str,
        bucket_name: str,
        base_path: str,
        token: Optional[str] = None,
        sub_dir: str = "visits",
        compression: str = "zstd",
    ) -> None:
        super().__init__(compression)
        self.project = project
        self.token = token
        self.base_path = f"{bucket_name}/{base_path}/{sub_dir}/{{table_name}}"

    def __str__(self) -> str:
        return f"GCS:{self.base_path.removesuffix('/{table_name}')}"

    async def init(self) -> None:
        await super(GcsStructuredProvider, self).init()
        self.file_system = GCSFileSystem(
            project=self.project,
            token=self.token,
            access="read_write",
            # Not shared, as a transaction applies to every user of the object
            skip_instance_cache=True,
        )

    async def write_table(
        self, table_name: TableName, table: Table, basename_template: str
    ) -> None:
        await asyncio.to_thread(self._upload, table_name, table, basename_template)

    def _upload(
        self, table_name: TableName, table: Table, basename_template: str
    ) -> None:
        # Without it, gcsfs completes a failed upload once its file is garbage
        # collected, and so replaces the file of the retry by a truncated one
        with self.file_system.transaction:
            pq.write_to_dataset(
                table,
                self.base_path.format(table_name=table_name),
                filesystem=self.file_system,
                compression=self.compression,
                basename_template=basename_template,
            )

    async def shutdown(self) -> None:
        pass


class GcsUnstructuredProvider(UnstructuredStorageProvider):
    """This class allows you to upload arbitrary bytes to GCS.
    They will be stored under bucket_name/base_path/filename
    """

    file_system: GCSFileSystem

    def __init__(
        self,
        project: str,
        bucket_name: str,
        base_path: str,
        token: Optional[str] = None,
    ) -> None:
        super().__init__()
        self.project = project
        self.bucket_name = bucket_name
        self.base_path = base_path
        self.token = token
        self.base_path = f"{bucket_name}/{base_path}/{{filename}}"

        self.file_name_cache: Set[str] = set()
        """The set of all filenames ever uploaded, checked before uploading"""
        self.logger = logging.getLogger("openwpm")

    async def init(self) -> None:
        self.file_system = GCSFileSystem(
            project=self.project,
            token=self.token,
            access="read_write",
            requests_timeout=TIMEOUT,
        )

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

        # gcsfs puts data smaller than a chunk between "--==0==" lines. A page with
        # such a line in its content would be stored truncated.
        chunk_size = min(len(blob) or 1, CHUNK_SIZE)
        self.file_system.pipe_file(target_path, blob, chunksize=chunk_size)

        self.file_name_cache.add(filename)

    def may_recover(self, error: Exception) -> bool:
        is_401 = isinstance(error, HttpError) and error.code == 401
        cause = error.__cause__ if is_401 else error  # gcsfs hides a failed refresh
        if isinstance(cause, GoogleAuthError):
            if "CERTIFICATE_VERIFY_FAILED" in str(cause):
                return False
            return cause.retryable or isinstance(cause, TransportError)
        if is_401:
            return False  # gcsfs has already tried to get a new token
        if isinstance(error, ClientConnectorCertificateError):
            return False
        return is_retriable(error) or isinstance(error, TimeoutError)

    async def flush_cache(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass
