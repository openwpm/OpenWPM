import asyncio
import inspect
import logging
import random
import uuid
from abc import abstractmethod
from asyncio import Task
from collections import defaultdict
from typing import Any, DefaultDict, Dict, Iterator, List, Optional, Set, Tuple

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from pyarrow import Table

from openwpm.types import VisitId

from .parquet_schema import PQ_SCHEMAS
from .storage_providers import (
    INCOMPLETE_VISITS,
    VISIT_EVENTS,
    StructuredStorageProvider,
    TableName,
)

CACHE_SIZE = 500
LAST_FLUSH_PAUSES = (1, 3)  # seconds between the attempts at shutdown
# Seconds. If a file fails after a longer time, another attempt could reach
# SHUTDOWN_TIMEOUT
MAX_REPEATED_WRITE = 30

# A string column of a batch holds at most 2 GiB, and a character has up to 4 bytes.
MAX_BATCH_CHARACTERS = 2**29


def _split(records: List[Dict[str, Any]]) -> Iterator[List[Dict[str, Any]]]:
    """Splits records so that each part fits into one batch."""
    start = characters = 0
    for i, record in enumerate(records):
        length = sum(len(value) for value in record.values() if isinstance(value, str))
        if characters + length > MAX_BATCH_CHARACTERS and i > start:
            yield records[start:i]
            start, characters = i, 0
        characters += length
    yield records[start:]


class ArrowProvider(StructuredStorageProvider):
    """This class implements a StructuredStorage provider that
    serializes records into the arrow format

    compression is any codec pyarrow can write to Parquet, or "none".
    """

    storing_lock: asyncio.Lock

    def __init__(self, compression: str = "zstd") -> None:
        super().__init__()
        # Fail here on an unsupported codec, not at the first flush of a crawl
        pq.write_table(
            pa.table({"probe": [0]}), pa.BufferOutputStream(), compression=compression
        )
        # Likewise on a write_table() that lacks a parameter
        inspect.signature(self.write_table).bind("table_name", None, "template")
        self.compression = compression
        self.logger = logging.getLogger("openwpm")

        def factory_function() -> DefaultDict[TableName, List[Dict[str, Any]]]:
            return defaultdict(list)

        # Raw records per VisitId and Table
        self._records: DefaultDict[
            VisitId, DefaultDict[TableName, List[Dict[str, Any]]]
        ] = defaultdict(factory_function)

        # Record batches by TableName
        self._batches: DefaultDict[TableName, List[pa.RecordBatch]] = defaultdict(list)

        # The arguments of a write_table() that has not returned. A failed attempt
        # may have stored the file, or still may, so all attempts have to be equal.
        self._unwritten_file: Optional[Tuple[TableName, Table, str]] = None
        self._instance_id = random.getrandbits(32)

        self._waiting_records = 0
        self._write_began_at = 0.0
        """in the event loop's time"""

        self.flush_events: List[asyncio.Event] = list()
        self._reported_fields: Set[Tuple[TableName, str]] = set()

    async def init(self) -> None:
        # Used to synchronize the finalizing and the flushing
        self.storing_lock = asyncio.Lock()

    async def store_record(
        self, table: TableName, visit_id: VisitId, record: Dict[str, Any]
    ) -> None:
        records = self._records[visit_id]
        schema = PQ_SCHEMAS[table]
        for field in record.keys() - schema.names:
            if (table, field) not in self._reported_fields:
                self._reported_fields.add((table, field))
                self.logger.warning(
                    "Table %s has no column %s; dropping the field."
                    " Further occurrences are not logged.",
                    table,
                    field,
                )
        # Add nulls
        for item in schema.names:
            if item not in record:
                record[item] = None
        # Add instance_id (for partitioning)
        record["instance_id"] = self._instance_id
        records[table].append(record)
        if self.storing_lock.locked():
            self._waiting_records += 1

    @property
    def waiting_records(self) -> int:
        """Those received since the file being written was begun. Per file, as
        writing a whole batch may take longer than STATUS_TIMEOUT."""
        return self._waiting_records

    def _create_batch(self, visit_id: VisitId) -> None:
        """Create record batches for all records from `visit_id`

        :raises ExceptionGroup: if tables could not be converted, after the others were
        """
        if visit_id not in self._records:
            # A concurrent finalize of the same visit already took its records,
            # e.g. a late record racing the visit's first finalize.
            self.logger.debug("No new records for visit_id %d", visit_id)
            return
        # Take the records first: any left behind would be batched again by the
        # visit's next finalize.
        errors = []
        for table_name, data in self._records.pop(visit_id).items():
            try:
                batches = [
                    pa.RecordBatch.from_pandas(
                        pd.DataFrame(part),
                        schema=PQ_SCHEMAS[table_name],
                        preserve_index=False,
                    )
                    for part in _split(data)
                ]
                # Not in one step: a failure would leave an empty entry, on
                # which every flush fails.
                self._batches[table_name] += batches
                self.logger.debug(
                    "Successfully created batch for table %s and "
                    "visit_id %s" % (table_name, visit_id)
                )
            except Exception as e:
                # Bad values raise ArrowInvalid, ValueError or OverflowError,
                # depending on the value.
                e.add_note(f"Lost {len(data)} records for table {table_name}")
                if table_name == VISIT_EVENTS:  # Must not fail the visit
                    self.logger.error(
                        "Lost the event of visit_id %d", visit_id, exc_info=True
                    )
                else:
                    errors.append(e)
        if errors:
            raise ExceptionGroup("Could not create all record batches", errors)

    def _is_cache_full(self) -> bool:
        if self._unwritten_file:  # Its batches are not in _batches any more
            return True
        for batches in self._batches.values():
            if len(batches) > CACHE_SIZE:
                return True
        return False

    async def finalize_visit_id(
        self, visit_id: VisitId, interrupted: bool = False
    ) -> Task[None]:
        """This method is the reason the finalize_visit_id interface returns a task.
        This was necessary as we needed to enable the following pattern.

        .. code-block:: Python

            token = await structured_storage.finalize_visit_id(1)
            structured_storage.flush_cache()
            await token

        If there was no task returned and the method would just block/yield after turning the
        record into a batch, there would be no way to know, when it's safe to flush_cache as
        I couldn't find a way to run a coroutine until it yields and then run a different one.

        With the current setup `token` aka a `wait_on_condition` coroutine will only return once
        it's respective event has been set.
        """
        if interrupted:
            await self.store_record(INCOMPLETE_VISITS, visit_id, {"visit_id": visit_id})
        # This code is pretty tricky as there are a number of things going on
        # 1. The awaitable returned by finalize_visit_id should only
        #    resolve once the data is saved to persistent storage
        # 2. No new batches should be created while saving out all the batches
        async with self.storing_lock:
            self._create_batch(visit_id)

            event = asyncio.Event()
            self.flush_events.append(event)

            if self._is_cache_full():
                try:
                    await self.flush_cache(self.storing_lock)
                except Exception:
                    # The batches and events are kept, so the next flush retries.
                    # Raising would cost the caller this visit's token.
                    self.logger.error("Failed to flush the full cache", exc_info=True)

            async def wait_on_condition(e: asyncio.Event) -> None:
                await e.wait()

            return asyncio.create_task(wait_on_condition(event))

    @abstractmethod
    async def write_table(
        self, table_name: TableName, table: Table, basename_template: str
    ) -> None:
        """Write out the table to persistent storage

        This should only return once it's actually saved out. If it raises, it is
        called again with the same arguments, and has to replace what it wrote.
        What can take long belongs into a thread: storage reads nothing meanwhile.
        """

    async def flush_cache(self, lock: Optional[asyncio.Lock] = None) -> None:
        """We need to hack around the fact that asyncio has no reentrant lock
        So we either grab the storing_lock ourselves or the caller needs
        to pass us the locked storing_lock
        """
        if lock is None:
            # Shielded: a thread goes on after a cancellation, so the lock must be kept
            await asyncio.shield(self._lock_and_flush())
            return

        assert lock == self.storing_lock and lock.locked()

        while self._unwritten_file or self._batches:
            if self._unwritten_file is None:
                table_name = next(iter(self._batches))
                self._unwritten_file = (
                    table_name,
                    pa.Table.from_batches(self._batches[table_name]),
                    f"{uuid.uuid4().hex}-{{i}}.parquet",
                )
                del self._batches[table_name]
            self._write_began_at = asyncio.get_running_loop().time()
            try:
                await self.write_table(*self._unwritten_file)
            except Exception:
                table_name, table, _ = self._unwritten_file
                if table_name != VISIT_EVENTS:
                    self.logger.warning(
                        "Could not store a file. %d records wait in memory",
                        self._count_records(),
                    )
                    raise
                # Kept, it would hold up all other records and completions
                self.logger.error("Lost %d visit events", table.num_rows, exc_info=True)
            finally:
                # Also after a failure: a crawl goes on while its store is away
                self._waiting_records = 0
            self._unwritten_file = None

        for event in self.flush_events:
            event.set()
        self.flush_events.clear()

    async def flush_at_shutdown(self) -> None:
        # Any error may pass: a 503 can appear as a refusal to create the bucket
        now = asyncio.get_running_loop().time
        for pause in LAST_FLUSH_PAUSES:
            try:
                return await self.flush_cache()
            except Exception:
                if now() - self._write_began_at > MAX_REPEATED_WRITE:
                    raise
                self.logger.warning(
                    "Failed to store the last records, trying again", exc_info=True
                )
            await asyncio.sleep(pause)
        await self.flush_cache()

    def _count_records(self) -> int:
        count = self._unwritten_file[1].num_rows if self._unwritten_file else 0
        count += sum(b.num_rows for batches in self._batches.values() for b in batches)
        for tables in self._records.values():
            count += sum(map(len, tables.values()))
        return count

    async def _lock_and_flush(self) -> None:
        async with self.storing_lock:
            await self.flush_cache(self.storing_lock)

    async def shutdown(self) -> None:
        if self._unwritten_file:
            self.logger.error(
                "While shutting down a file for table %s was not written",
                self._unwritten_file[0],
            )
        for table_name, batches in self._batches.items():
            if len(batches) != 0:
                self.logger.error(
                    "While shutting down there were %d cached entries for table %s",
                    len(batches),
                    table_name,
                )
