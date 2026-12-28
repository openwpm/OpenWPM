import asyncio
from pathlib import Path

import plyvel
from plyvel._plyvel import WriteBatch

from .storage_providers import UnstructuredStorageProvider

LDB_BATCH_SIZE = 100


class LevelDbProvider(UnstructuredStorageProvider):
    ldb: plyvel.DB
    content_batch: WriteBatch

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._ldb_counter = 0
        self._ldb_commit_time = 0

    async def init(self) -> None:
        self._lock = asyncio.Lock()
        self.ldb = plyvel.DB(
            str(self.db_path),
            create_if_missing=True,
            write_buffer_size=128 * 10**6,
            compression="snappy",
        )
        self.content_batch = self.ldb.write_batch()

    async def flush_cache(self) -> None:
        """Write out content batch to LevelDB database"""
        # Shielded: the thread goes on after a cancellation, so the lock must be kept
        await asyncio.shield(self._flush())

    async def _flush(self) -> None:
        async with self._lock:
            batch, self.content_batch = self.content_batch, self.ldb.write_batch()
            count, self._ldb_counter = self._ldb_counter, 0
            try:
                await asyncio.to_thread(batch.write)
            except Exception:
                batch.append(self.content_batch)
                self.content_batch = batch
                self._ldb_counter += count
                raise

    async def shutdown(self) -> None:
        self.ldb.close()

    async def store_blob(
        self,
        filename: str,
        blob: bytes,
        overwrite: bool = False,
    ) -> None:
        content_hash = str(filename).encode("ascii")
        if self.ldb.get(content_hash) is not None and not overwrite:
            return
        self.content_batch.put(content_hash, blob)
        self._ldb_counter += 1

        if self._ldb_counter >= LDB_BATCH_SIZE:
            await self.flush_cache()
