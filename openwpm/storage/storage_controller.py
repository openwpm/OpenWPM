import asyncio
import base64
import contextlib
import json
import logging
import queue
import random
import re
import signal
import socket
import struct
import threading
import time
import traceback
from asyncio import IncompleteReadError, Task
from asyncio.base_events import Server
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import Enum
from types import TracebackType
from typing import (
    Any,
    ContextManager,
    DefaultDict,
    Dict,
    Iterator,
    List,
    NoReturn,
    Optional,
    Set,
    Tuple,
    Type,
)

from multiprocess import Event, Queue

from openwpm.utilities.multiprocess_utils import Process

from ..config import BrowserParamsInternal, ManagerParamsInternal
from ..errors import StorageConnectionError
from ..socket_interface import (
    ClientSocket,
    get_message_from_reader,
    read_body,
    read_header,
)
from ..types import BrowserId, VisitId
from .parquet_schema import PQ_SCHEMAS
from .storage_providers import (
    VISIT_EVENTS,
    StructuredStorageProvider,
    TableName,
    UnstructuredStorageProvider,
)

RECORD_TYPE_CONTENT = "page_content"
RECORD_TYPE_META = "meta_information"
ACTION_TYPE_FINALIZE = "Finalize"
ACTION_TYPE_INITIALIZE = "Initialize"
ACTION_TYPE_CONFIRM = "Confirm"

RECORD_TYPE_CREATE = "create_table"
STATUS_TIMEOUT = 120  # seconds
SHUTDOWN_SIGNAL = "SHUTDOWN"
BATCH_COMMIT_TIMEOUT = 30  # commit a batch if no new records for N seconds
# Seconds of shutdown without a file stored until the storage process is killed
SHUTDOWN_TIMEOUT = 300
ACCEPT_TIMEOUT = 60  # seconds to accept the clients still waiting at shutdown
MAX_UPLOADS = 8  # files stored at once. botocore opens at most 10 connections
MAX_UNSAVED_BYTES = 64 * 2**20  # of files per client. Above that, it isn't read
CLOSE_TIMEOUT = 10  # seconds until a client gives up on an answer when closing
# Seconds without an answer or progress after which a question whether a visit is
# saved goes unanswered
CONFIRM_TIMEOUT = 300
# Seconds a failing upload is repeated, from its first failed attempt. A visit whose file
# cannot be stored then usually fails before the manager gives up, and two attempts that
# time out after 120 s fit in
UPLOAD_TIMEOUT = CONFIRM_TIMEOUT - 50
MAX_UPLOAD_PAUSE = 10  # seconds between two attempts
# A browser from which nothing came during so many checks in a row hangs. Counted,
# as the clock also runs while a slow disk blocks this process.
SILENT_CHECKS = 3
SILENT_CHECK_INTERVAL = 5  # seconds


STATUS_UPDATE_INTERVAL = 5  # seconds
INVALID_VISIT_ID = VisitId(-1)
VISIT_TABLES = {t for t, schema in PQ_SCHEMAS.items() if "visit_id" in schema.names}
"""Tables that keep INVALID_VISIT_ID. The others, i.e. task, crawl and custom
SQLite tables, may have no visit_id column."""
# Finalizes and records of one visit arrive on two sockets, the storage
# handle's and the extension's, so records or a second finalize can follow the first.
# They do so within seconds, so a bounded memory suffices.
FINALIZED_VISIT_MEMORY = 10_000

# Unpaired surrogates (JSON allows "\ud800"; Python keeps them) cannot be
# encoded as UTF-8, so a provider would lose the record.
LONE_SURROGATE = re.compile("[\ud800-\udfff]")


class VisitState(str, Enum):
    """The answers to DataSocket.confirm_visit"""

    SAVED = "all its records are written, or in a batch that will be"
    LOST = "storage lost records, its log says which"
    DISCONNECTED = "the browser is not connected to report the end of the visit"
    SILENT = "the extension did not report the end of the visit"
    UNKNOWN = "storage did not answer in time"


@dataclass(frozen=True)
class VisitReport:
    """The answer to DataSocket.confirm_visit. All but state is None if there was
    no answer"""

    state: VisitState
    records: Optional[Dict[str, int]] = None
    """received, by table"""
    files: Optional[int] = None
    file_bytes: Optional[int] = None
    lost: Optional[List[str]] = None
    storage_finalize_ms: Optional[int] = None
    """waiting for the visit's records and files to be stored"""
    unfinished_handlers: Optional[List[str]] = None
    """events whose handlers still ran when the extension ended the visit"""


@dataclass
class _Received:
    """Of a visit, or from a client since it last finalized one"""

    records: Counter[str] = field(default_factory=Counter)
    files: int = 0
    file_bytes: int = 0
    lost: Set[str] = field(default_factory=set)
    finalize_ms: Optional[int] = None
    unfinished_handlers: List[str] = field(default_factory=list)

    def add(self, sent: Optional["_Received"]) -> None:
        """Files carry no visit_id, so they belong to what their client ends next"""
        if sent:
            self.files += sent.files
            self.file_bytes += sent.file_bytes
            self.lost |= sent.lost


@dataclass
class _Upload:
    task: Task[bool]
    """whether the file is stored in the end"""
    give_up_at: float = 0
    """in the event loop's time, once an attempt has failed"""
    waiting_records: Set[Optional[Task[None]]] = field(default_factory=set)
    """tasks of records that refer to it"""
    visits: Set[VisitId] = field(default_factory=set)
    """that wait for it"""
    running: bool = False
    """whether it has an upload slot"""


@dataclass(eq=False)
class _Waiter:
    """A BrowserManagerHandle that waits for storage, to be told of progress"""

    visit_id: VisitId
    writer: asyncio.StreamWriter
    browser: str
    """the name of the browser whose visit it is"""


@dataclass
class _Client:
    writer: asyncio.StreamWriter
    name: str = ""
    answers: Set[Task[None]] = field(default_factory=set)
    """the ones it still waits for"""
    messages: int = 0
    visit_id: Optional[VisitId] = None
    """the unfinalized visit it last sent something of"""
    busy: bool = False
    """whether a message of it is being read or processed"""
    lost_message: bool = False
    """whether one was unreadable, or a file of it lost, since it last finalized a
    visit"""
    uploads: Set[Task[bool]] = field(default_factory=set)
    """of the files it has sent"""
    unsaved_bytes: int = 0
    """in these uploads"""


def _browser_of(handle: str) -> str:
    return handle.replace("BrowserManagerHandle-", "Browser-")


class StorageController:
    """
    Manages incoming data and it's saving to disk

    Provides it's status to the task manager via the completion and status queue.
    Can be shut down via a shutdown signal in the shutdown queue
    """

    def __init__(
        self,
        structured_storage: StructuredStorageProvider,
        unstructured_storage: Optional[UnstructuredStorageProvider],
        status_queue: Queue,
        completion_queue: Queue,
        shutdown_queue: Queue,
    ) -> None:
        """
        Parameters
        ----------
        status_queue
            queue through which the StorageControllerHandler
            receives updates on the current amount of records to be processed.
            Also used for initialization
        completion_queue
            queue containing the visit_ids of saved records
        shutdown_queue
            queue that the main process can use to shut down the StorageController
        """
        self.status_queue = status_queue
        self.completion_queue = completion_queue
        self.shutdown_queue = shutdown_queue
        self.progress = Event()
        """Set when a file is stored, and cleared by the handle at shutdown"""
        self.logger = logging.getLogger("openwpm")
        self.store_record_tasks: DefaultDict[VisitId, list[Task[None]]] = defaultdict(
            list
        )
        """Contains all store_record tasks for a given visit_id"""
        self.finalize_tasks: list[tuple[VisitId, Optional[Task[None]], bool]] = []
        """Contains all information required for update_completion_queue to work
            Tuple structure is: VisitId, optional completion token, success
        """
        self._finalized_visits: Dict[VisitId, bool] = {}
        """Recently finalized visit_ids, oldest first, and whether that is done"""
        self._clients: Dict[str, _Client] = {}
        """Connected clients by name"""
        self._gone: Dict[str, Optional[VisitId]] = {}
        """The visit_id of disconnected clients, by name"""
        self._visits: DefaultDict[VisitId, _Received] = defaultdict(_Received)
        """Kept as long as _finalized_visits"""
        self._unassigned: DefaultDict[str, _Received] = defaultdict(_Received)
        """By client name, which outlives a disconnect"""
        self._handlers: Set[Task[None]] = set()
        """Of connections. They go on after a reset, e.g. to store a visit"""
        self._confirming: Dict[VisitId, asyncio.Event] = {}
        """Visits somebody waits for. Set once they are finalized"""
        self._late_flush_tasks: Dict[Task[None], Optional[VisitId]] = {}
        """Flushes of records that arrived after their visit's finalize. The
        visit_id is None if nothing waits for the flush"""
        self._orphan_tables: Set[TableName] = set()
        """Tables for which a record outside any visit was already logged"""
        self._lost_files: Set[str] = set()
        """Hashes of files that could not be stored. The extension may not send
        a file again, so any later record can refer to one."""
        self._uploads: Dict[str, _Upload] = {}
        """Files being stored, by hash"""
        self._waiting: Set[_Waiter] = set()
        self._flushing: Counter[VisitId] = Counter()
        """Finalizes of a visit that the structured storage is working on"""
        self._closing = asyncio.Event()
        """Set at shutdown. Failed uploads are not repeated from then on"""
        self._upload_slots = asyncio.Semaphore(MAX_UPLOADS)
        self._incomplete_visits: Set[VisitId] = {INVALID_VISIT_ID}
        """Failed visits, which are not marked as incomplete again. One without any
        records never gets marked, and neither does INVALID_VISIT_ID."""
        self.structured_storage = structured_storage
        self.unstructured_storage = unstructured_storage
        self._last_record_received: Optional[float] = None

    async def _handler(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """This is a dirty hack around the fact that exceptions get swallowed by the asyncio.Server
        and the coroutine just dies without any message.
        By having this function be a wrapper we at least get a log message
        """
        task = asyncio.current_task()
        assert task is not None
        self._handlers.add(task)
        try:
            await self.handler(reader, writer)
        except Exception as e:
            self.logger.error(
                "An exception occurred while processing records", exc_info=e
            )
        writer.close()
        self._handlers.discard(task)
        with contextlib.suppress(ConnectionError):  # Reported by handler()
            await writer.wait_closed()

    async def handler(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Created for every new connection to the Server"""
        client_name = await get_message_from_reader(reader)
        self.logger.info(f"Initializing new handler for {client_name}")
        client = self._clients[client_name] = _Client(writer, client_name)
        while reader.exception() is None:
            try:
                await self._handle_messages(reader, client)
                break
            except Exception:
                # Clients do not reconnect, so ending the handler would lose
                # everything they still send.
                client.lost_message = True
                self._unassigned[client_name].lost.add("message")
                self.logger.error("Lost a message from %s", client_name, exc_info=True)
        for answer in client.answers:
            answer.cancel()
        if self._clients.get(client_name) is client:  # Not a restarted browser
            del self._clients[client_name]
            self._gone[client_name] = client.visit_id
        if reader.exception() is None:
            self.logger.info(
                "Terminating handler for %s, because the underlying socket closed",
                client_name,
            )
        else:
            # asyncio discards what it has received but not handed over yet
            self.logger.warning(
                "The socket of %s was reset. Its last messages may be lost", client_name
            )

    async def _read_message(
        self, reader: asyncio.StreamReader, client: _Client
    ) -> Tuple[str, Any]:
        client.busy = False
        header = await read_header(reader)
        client.busy = True  # A large body can take long to read
        client.messages += 1
        record = await read_body(reader, header)
        if len(record) != 2:
            raise ValueError(f"Query is not the correct length: {record!r}")
        return record[0], record[1]

    async def _handle_messages(
        self, reader: asyncio.StreamReader, client: _Client
    ) -> None:
        while True:
            try:
                record_type, data = await self._read_message(reader, client)
            except (IncompleteReadError, ConnectionError):
                break

            self._last_record_received = time.time()

            if record_type == RECORD_TYPE_CREATE:
                raise RuntimeError(f"""{RECORD_TYPE_CREATE} is no longer supported.
                    Please change the schema before starting the StorageController.
                    For an example of that see test/test_custom_function.py
                    """)

            if record_type == RECORD_TYPE_CONTENT:
                assert len(data) == 2
                if self.unstructured_storage is None:
                    self.logger.error("""Tried to save content while not having
                        provided any unstructured storage provider.""")
                    continue
                content, content_hash = data
                try:
                    content = base64.b64decode(content)
                except Exception:
                    self._lost_files.add(content_hash)
                    sent = self._unassigned[client.name]
                    sent.files += 1
                    sent.lost.add("file")
                    client.lost_message = True
                    self.logger.error("Lost a file of %s", client.name, exc_info=True)
                    continue
                await self._receive_file(content_hash, content, client)
                continue

            if "visit_id" not in data:
                client.lost_message = True
                self._unassigned[client.name].lost.add("message")
                self.logger.error(
                    "Skipping record: No visit_id contained in record %r",
                    (record_type, data),
                )
                continue

            visit_id = VisitId(data["visit_id"])
            # Not the late records of an earlier visit
            if visit_id != INVALID_VISIT_ID and visit_id not in self._finalized_visits:
                client.visit_id = visit_id

            if record_type == RECORD_TYPE_META:
                await self._handle_meta(visit_id, data, client)
                continue

            table_name = TableName(record_type)
            await self.store_record(table_name, visit_id, data)

    async def _receive_file(self, name: str, content: bytes, client: _Client) -> None:
        """Returns before the file is stored"""
        while (
            client.uploads and client.unsaved_bytes + len(content) > MAX_UNSAVED_BYTES
        ):
            await asyncio.wait(client.uploads, return_when=asyncio.FIRST_COMPLETED)
        size = 0
        upload = self._uploads.get(name)
        if upload is None:
            size = len(content)
            task = asyncio.create_task(self._store_file(name, content))
            self._uploads[name] = _Upload(task)
        else:
            task = upload.task
        client.uploads.add(task)
        client.unsaved_bytes += size
        # After the wait above: an answer may have taken the entry meanwhile
        sent = self._unassigned[client.name]
        sent.files += 1
        sent.file_bytes += len(content)

        def ended(task: Task[bool]) -> None:
            client.uploads.discard(task)
            client.unsaved_bytes -= size
            if not task.result():
                client.lost_message = True
                sent.lost.add("file")

        task.add_done_callback(ended)

    async def _store_file(self, name: str, content: bytes) -> bool:
        try:
            await self._repeat_upload(name, content)
        except Exception:
            self._lost_files.add(name)
            self.logger.error("Lost the file %s", name, exc_info=True)
            return False
        else:
            self._report_upload(self._uploads[name])
        finally:
            del self._uploads[name]
        self._lost_files.discard(name)
        return True

    async def _repeat_upload(self, name: str, content: bytes) -> None:
        """Until the file is stored. Raises if that cannot be expected in time"""
        assert self.unstructured_storage is not None
        upload = self._uploads[name]
        loop = asyncio.get_running_loop()
        error: Optional[Exception] = None
        duration = 0.0
        pause = 1
        retried = False
        while True:
            async with self._upload_slots:
                start = loop.time()
                if error and (
                    self._closing.is_set()
                    or start + duration > upload.give_up_at
                    # A quick failure gets one retry: the wait for a slot may
                    # have used up the time
                    and (retried or duration > MAX_UPLOAD_PAUSE)
                ):
                    raise error
                retried = error is not None
                upload.running = True
                try:
                    await self.unstructured_storage.store_blob(
                        filename=name, blob=content
                    )
                    return
                except Exception as e:
                    if not self.unstructured_storage.may_recover(e):
                        raise
                    error = e
                    duration = loop.time() - start
                    if not upload.give_up_at:
                        upload.give_up_at = start + UPLOAD_TIMEOUT
                        self.logger.warning(
                            "Could not store the file %s, trying again: %r", name, e
                        )
                finally:
                    upload.running = False
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(pause):
                    await self._closing.wait()
            pause = min(2 * pause, MAX_UPLOAD_PAUSE)

    @contextlib.contextmanager
    def _reporting(
        self, visit_id: VisitId, writer: asyncio.StreamWriter, browser: str
    ) -> Iterator[None]:
        """Sends progress on the visit to the writer meanwhile"""
        waiter = _Waiter(visit_id, writer, browser)
        self._waiting.add(waiter)
        try:
            yield
        finally:
            self._waiting.remove(waiter)

    def _report_upload(self, stored: _Upload) -> None:
        """An upload is progress for who waits for it, or has no upload of its own
        running yet. Anything more would hide an upload that hangs."""
        self.progress.set()
        for waiter in self._waiting:
            browser = self._clients.get(waiter.browser)
            # What the browser sends before it ends the visit delays that
            sending: Set[Task[bool]] = set()
            if browser and waiter.visit_id not in self._finalized_visits:
                sending = browser.uploads
            if waiter.visit_id in stored.visits or stored.task in sending:
                self._send_progress(waiter)  # Without looking at all the others
                continue
            awaited = [
                u
                for u in self._uploads.values()
                if waiter.visit_id in u.visits or u.task in sending
            ]
            if awaited and not any(u.running for u in awaited):
                self._send_progress(waiter)

    def _report_file(self) -> None:
        """A file of records is written, which those who wait for a flush follow"""
        self.progress.set()
        for waiter in self._waiting:
            if waiter.visit_id in self._flushing:
                self._send_progress(waiter)

    @staticmethod
    def _send_progress(waiter: _Waiter) -> None:
        if not waiter.writer.is_closing():
            msg = json.dumps({"visit_id": waiter.visit_id, "progress": True}).encode()
            waiter.writer.write(struct.pack(">Lc", len(msg), b"j") + msg)

    async def store_record(
        self, table_name: TableName, visit_id: VisitId, data: Dict[str, Any]
    ) -> None:
        if visit_id == INVALID_VISIT_ID:
            if table_name not in VISIT_TABLES:
                del data["visit_id"]
            elif table_name not in self._orphan_tables:
                self._orphan_tables.add(table_name)
                self.logger.warning(
                    "Table %s has records from outside any visit, usually late "
                    "traffic of the previous one. They are kept with visit_id %d; "
                    "filter with visit_id != %d or join on site_visits.",
                    table_name,
                    INVALID_VISIT_ID,
                    INVALID_VISIT_ID,
                )
        if table_name != VISIT_EVENTS:
            self._visits[visit_id].records[table_name] += 1
        for key, value in data.items():
            if isinstance(value, str) and not value.isascii():
                data[key] = LONE_SURROGATE.sub("\ufffd", value)
        # An entry of a finalized visit already has a flush scheduled.
        # Covers INVALID_VISIT_ID too, which save_configuration finalizes.
        needs_flush = (
            visit_id in self._finalized_visits
            and visit_id not in self.store_record_tasks
        )
        # Turning these into task to be able to have them complete without blocking the socket
        self.store_record_tasks[visit_id].append(
            asyncio.create_task(
                self._store_record(table=table_name, visit_id=visit_id, record=data),
                name=table_name,
            )
        )
        if needs_flush:
            # Flush soon rather than at shutdown, which would mark the visit
            # interrupted. The task runs once the handler yields, so a burst
            # of late records is flushed together.
            task = asyncio.create_task(self._flush_late_records(visit_id))
            self._late_flush_tasks[task] = visit_id
            task.add_done_callback(self._late_flush_tasks.pop)

    async def _store_record(
        self, table: TableName, visit_id: VisitId, record: Dict[str, Any]
    ) -> None:
        try:
            await self.structured_storage.store_record(table, visit_id, record)
        except Exception as e:
            e.add_note(f"Lost 1 record for table {table}")
            raise
        for key, value in list(record.items()):
            if not key.endswith("_hash") or not isinstance(value, str):
                continue
            if upload := self._uploads.get(value):
                upload.waiting_records.add(asyncio.current_task())
                upload.visits.add(visit_id)
                await asyncio.wait([upload.task])
            if value in self._lost_files:
                raise RuntimeError(f"{key} refers to the lost file {value}")

    async def _flush_late_records(self, visit_id: VisitId) -> None:
        only_event = all(
            t.get_name() == VISIT_EVENTS
            for t in self.store_record_tasks.get(visit_id, [])
        )
        if only_event:  # Waiting for it could cost a saved visit its report
            task = asyncio.current_task()
            assert task is not None
            self._late_flush_tasks[task] = None
        token = await self.finalize_visit_id(visit_id, success=True)
        if token is None or only_event:
            return
        # The visit's first finalize owns its outcome and completion entry;
        # hold that completion until the late records are stored too. Flushes
        # resolve tokens in order, so the later token implies the earlier one.
        for i, (v, _, success) in enumerate(self.finalize_tasks):
            if v == visit_id:
                self.finalize_tasks[i] = (v, token, success)

    @staticmethod
    async def _has_lost_messages(client: Optional[_Client]) -> bool:
        """Whether anything was lost since the last call, once the client's files
        are stored or lost"""
        if client is None:
            return False
        if client.uploads:
            await asyncio.wait(client.uploads)
        lost, client.lost_message = client.lost_message, False
        return lost

    def _take_from_its_browser(
        self, received: _Received, handle: Optional[_Client], success: bool
    ) -> None:
        """A handle finalizes a failed visit, and what its browser has sent by then
        was of it. Running uploads are not awaited: the next visit of the handle
        would wait with them"""
        if handle and not success and handle.name.startswith("BrowserManagerHandle-"):
            received.add(self._unassigned.pop(_browser_of(handle.name), None))

    def _take_sent(self, visit_id: VisitId, client: Optional[_Client]) -> _Received:
        """Counts what the client sent since its last finalize to this visit"""
        received = self._visits[visit_id]
        if client is not None:
            received.add(self._unassigned.pop(client.name, None))
        return received

    def _finalizing(
        self, visit_id: VisitId, client: Optional[_Client], success: bool
    ) -> ContextManager[None]:
        """Has to be entered before anything of the finalize is awaited"""
        if client is None:
            return contextlib.nullcontext()
        for upload in self._uploads.values():
            if upload.task in client.uploads:
                upload.visits.add(visit_id)
        # A handle reads its socket only for answers. Until this is done, its
        # next question is not read
        if success or not client.name.startswith("BrowserManagerHandle-"):
            return contextlib.nullcontext()
        return self._reporting(visit_id, client.writer, _browser_of(client.name))

    async def _handle_meta(
        self, visit_id: VisitId, data: Dict[str, Any], client: Optional[_Client] = None
    ) -> None:
        """
        Messages for the table RECORD_TYPE_SPECIAL are meta information
        communicated to the storage controller
        Supported message types:
        - finalize: A message sent by the extension to
                    signal that a visit_id is complete.
        - confirm: Asks whether all records of a visit are stored. The only message
                   with an answer.
        - initialize: TODO: Start complaining if we receive data for a visit_id
                      before the initialize event happened.
                      See also https://github.com/openwpm/OpenWPM/issues/846
        """
        action: str = data["action"]
        if action == ACTION_TYPE_INITIALIZE:
            return
        elif action == ACTION_TYPE_CONFIRM:
            assert client is not None
            # Not awaited: the client may give up and send on
            answer = asyncio.create_task(
                self._confirm_visit(visit_id, data["browser_id"], client.writer)
            )
            client.answers.add(answer)
            answer.add_done_callback(client.answers.discard)
        elif action == ACTION_TYPE_FINALIZE:
            success: bool = data["success"]
            # No await before the bookkeeping: a concurrent handler must see it.
            if visit_id in self._finalized_visits:
                self.logger.warning(
                    "Ignoring duplicate finalize (success=%s) for visit_id %d",
                    success,
                    visit_id,
                )
                await self._has_lost_messages(client)  # Not to blame the next visit
                self._take_sent(visit_id, client)
                return
            self._finalized_visits[visit_id] = False
            if len(self._finalized_visits) > FINALIZED_VISIT_MEMORY:
                # INVALID_VISIT_ID keeps receiving records for the whole crawl.
                oldest = next(
                    v for v in self._finalized_visits if v != INVALID_VISIT_ID
                )
                del self._finalized_visits[oldest]
                self._visits.pop(oldest, None)
            with self._finalizing(visit_id, client, success):
                start = time.monotonic()
                # The entry keeps a record that arrives meanwhile from being flushed as
                # a late one, before this finalize has its token
                self.store_record_tasks[visit_id]
                # A browser has one visit at a time, so they were of this one
                if await self._has_lost_messages(client):
                    success = False
                if not self.store_record_tasks[visit_id]:
                    del self.store_record_tasks[visit_id]
                received = self._take_sent(visit_id, client)
                self._take_from_its_browser(received, client, data["success"])
                received.unfinished_handlers = data.get("unfinished_handlers", [])
                completion_token = await self.finalize_visit_id(visit_id, success)
                received.finalize_ms = int((time.monotonic() - start) * 1000)
                self.finalize_tasks.append((visit_id, completion_token, success))
                self._finalized_visits[visit_id] = True
                if visit_id in self._confirming:
                    self._confirming[visit_id].set()
        else:
            raise ValueError("Unexpected action: %s", action)

    async def _confirm_visit(
        self, visit_id: VisitId, browser_id: BrowserId, writer: asyncio.StreamWriter
    ) -> None:
        """Answers once the browser has finalized the visit and all records
        received by then are stored, or once that cannot happen any more"""
        finalized = self._confirming[visit_id] = asyncio.Event()
        try:
            with self._reporting(visit_id, writer, f"Browser-{browser_id}"):
                state = await self._wait_for_visit(visit_id, browser_id, finalized)
        finally:
            del self._confirming[visit_id]
        received = self._visits[visit_id]
        msg = json.dumps(
            {
                "visit_id": visit_id,
                "state": state.name,
                "records": received.records,
                "files": received.files,
                "file_bytes": received.file_bytes,
                "lost": sorted(received.lost),
                "storage_finalize_ms": received.finalize_ms,
                "unfinished_handlers": received.unfinished_handlers,
            }
        ).encode()
        writer.write(struct.pack(">Lc", len(msg), b"j") + msg)

    async def _wait_for_visit(
        self, visit_id: VisitId, browser_id: BrowserId, finalized: asyncio.Event
    ) -> VisitState:
        name = f"Browser-{browser_id}"
        silent_checks = 0
        while not self._finalized_visits.get(visit_id):
            browser = self._clients.get(name)
            if visit_id not in self._finalized_visits:
                # A new or restarted browser may not be registered yet
                if browser is None and self._gone.get(name) == visit_id:
                    return VisitState.DISCONNECTED
                if silent_checks == SILENT_CHECKS:
                    return VisitState.SILENT if browser else VisitState.DISCONNECTED
            messages = browser.messages if browser else 0
            try:
                async with asyncio.timeout(SILENT_CHECK_INTERVAL):
                    await finalized.wait()
            except TimeoutError:
                current = self._clients.get(name)
                if current and (
                    current is not browser
                    or current.busy
                    or current.uploads
                    or current.messages != messages
                ):
                    silent_checks = 0
                else:
                    silent_checks += 1
        while late := [t for t, v in self._late_flush_tasks.items() if v == visit_id]:
            await asyncio.wait(late)
        if visit_id in self._incomplete_visits:
            return VisitState.LOST
        return VisitState.SAVED

    @contextlib.contextmanager
    def _flush_of(self, visit_id: VisitId) -> Iterator[None]:
        """Counted, as a late record flushes a visit again meanwhile"""
        # Only meanwhile: the cycle would leave both to the garbage collector
        self.structured_storage.on_file_written = self._report_file
        self._flushing[visit_id] += 1
        try:
            yield
        finally:
            self._flushing[visit_id] -= 1
            if not self._flushing[visit_id]:
                del self._flushing[visit_id]
            if not self._flushing:
                self.structured_storage.on_file_written = None

    async def finalize_visit_id(
        self, visit_id: VisitId, success: bool
    ) -> Optional[Task[None]]:
        """Makes sure all records for a given visit_id
        have been processed before we invoke finalize_visit_id
        on the structured_storage

        See StructuredStorageProvider::finalize_visit_id for additional
        documentation
        """

        # If the following critical section contains any await statement
        # we can run into race conditions as reported by https://github.com/openwpm/OpenWPM/issues/1068
        # By popping the tasks off we won't try to await them again in self.shutdown

        # THIS IS A CRITITCAL SECTION
        if visit_id not in self.store_record_tasks:
            self.logger.error(
                "There are no records to be stored for visit_id %d, skipping...",
                visit_id,
            )
            if not success:
                self._incomplete_visits.add(visit_id)
            return None

        store_record_tasks = self.store_record_tasks.pop(visit_id)
        # END OF CRITICAL SECTION
        # The visit_events row, which follows the visit, must not change its outcome
        asked = success
        only_event = all(t.get_name() == VISIT_EVENTS for t in store_record_tasks)

        self.logger.info("Awaiting all tasks for visit_id %d", visit_id)
        received = self._visits[visit_id]
        for task in store_record_tasks:
            try:
                await task
            except Exception:
                # Raising would lose the visit's other records and, during
                # shutdown, everything still cached.
                success = success and task.get_name() == VISIT_EVENTS
                received.lost.add(f"record:{task.get_name()}")
                self.logger.error(
                    "Lost a record for visit_id %d", visit_id, exc_info=True
                )

        self.logger.debug(
            "Awaited all tasks for visit_id %d while finalizing", visit_id
        )

        if self.unstructured_storage:
            # Before the records, as those can be saved, and reported, at once
            try:
                await self.unstructured_storage.flush_cache()
            except Exception:
                success = False
                received.lost.add("files_flush")
                self.logger.error(
                    "Could not save files that visit_id %d may refer to",
                    visit_id,
                    exc_info=True,
                )

        with self._flush_of(visit_id):
            # A failed attempt still keeps what it could convert. The second returns
            # the token for that.
            for _ in range(2):
                interrupted = (
                    not (asked if only_event else success)
                    and visit_id not in self._incomplete_visits
                )
                if interrupted:
                    self._incomplete_visits.add(visit_id)
                try:
                    completion_token = await self.structured_storage.finalize_visit_id(
                        visit_id, interrupted=interrupted
                    )
                    return completion_token
                except Exception:
                    success = False
                    received.lost.add("finalize")
                    self.logger.error(
                        "Lost data of visit_id %d", visit_id, exc_info=True
                    )
            return None

    async def update_status_queue(self) -> NoReturn:
        """Send manager process a status update.

        This coroutine will get cancelled with an exception
        so there is no need for an orderly return
        """
        while True:
            await asyncio.sleep(STATUS_UPDATE_INTERVAL)
            visit_id_count = len(self.store_record_tasks.keys())
            task_count = self.structured_storage.waiting_records
            # Not counted, as a crawl goes on while its store is away
            now = asyncio.get_running_loop().time()
            waiting = [
                u.waiting_records
                for u in self._uploads.values()
                if now < u.give_up_at  # Failed, and no attempt hangs since
            ]
            uncounted = set().union(*waiting)
            for task_list in self.store_record_tasks.values():
                for task in task_list:
                    if not task.done() and task not in uncounted:
                        task_count += 1
            self.status_queue.put(task_count)
            self.logger.debug(
                (
                    "StorageController status: There are currently %d scheduled tasks "
                    "for %d visit_ids"
                ),
                task_count,
                visit_id_count,
            )

    async def shutdown(self, completion_queue_task: Task[None]) -> None:
        self.logger.info("Entering self.shutdown")
        self.structured_storage.defer_optional_writes()
        completion_tokens = {}
        await asyncio.gather(
            *(t for t, v in self._late_flush_tasks.items() if v is not None)
        )
        # What is saved stays saved, even if the steps below fail
        self._report_completed_visits()
        await asyncio.gather(*self._late_flush_tasks)
        visit_ids = list(self.store_record_tasks.keys())
        for visit_id in visit_ids:
            # Even if the token is None, we still want to put the visit_id
            # in the completion queue
            completion_tokens[visit_id] = await self.finalize_visit_id(
                visit_id, success=visit_id == INVALID_VISIT_ID
            )

        # Also for the files that no finalize writes
        self.structured_storage.on_file_written = self._report_file
        await self.structured_storage.flush_at_shutdown()
        completion_queue_task.cancel()
        pending = [token for _, token, _ in self.finalize_tasks if token]
        if pending:
            await asyncio.wait(pending)
        self._report_completed_visits()
        for visit_id, token in completion_tokens.items():
            if token:
                await token
            self.completion_queue.put((visit_id, False))

        await self.structured_storage.shutdown()
        self.logger.info("structured_storage is shut down")

        if self.unstructured_storage is not None:
            if self._uploads:
                await asyncio.wait([u.task for u in self._uploads.values()])
            await self.unstructured_storage.flush_cache()
            await self.unstructured_storage.shutdown()
        # Last, as a store that hangs on it can get this process killed
        await self.structured_storage.flush_optional()

    async def should_shutdown(self) -> None:
        """Returns when we should shut down"""

        loop = asyncio.get_running_loop()
        received = asyncio.Event()

        def wait() -> None:
            self.shutdown_queue.get()
            loop.call_soon_threadsafe(received.set)

        threading.Thread(target=wait, daemon=True).start()
        await received.wait()
        self.logger.info("Received shutdown signal!")

    async def _accept_waiting_clients(self, address: Tuple[str, int]) -> None:
        """Closing the server drops clients that it has not accepted yet. They are
        accepted in order, so once it has served this one, none are left."""
        try:
            # Never served if it takes the last free file descriptor
            async with asyncio.timeout(ACCEPT_TIMEOUT):
                reader, writer = await asyncio.open_connection(*address)
                with contextlib.closing(writer):
                    name = b"StorageController"
                    writer.write(struct.pack(">Lc", len(name), b"u") + name)
                    writer.write_eof()
                    await reader.read()
        except OSError:  # Includes TimeoutError
            self.logger.error(
                "Clients may have been dropped, and their visits lost", exc_info=True
            )

    async def save_batch_if_past_timeout(self) -> NoReturn:
        """Save the current batch of records if no new data has been received.

        If we aren't receiving new data for this batch we commit early
        regardless of the current batch size.

        This coroutine will get cancelled with an exception
        so there is no need for an orderly return
        """
        while True:
            if self._last_record_received is None:
                await asyncio.sleep(BATCH_COMMIT_TIMEOUT)
                continue

            diff = time.time() - self._last_record_received
            if diff < BATCH_COMMIT_TIMEOUT:
                time_until_timeout = BATCH_COMMIT_TIMEOUT - diff
                await asyncio.sleep(time_until_timeout)
                continue

            self.logger.debug(
                "Saving current records since no new data has "
                "been written for %d seconds." % diff
            )
            # Before the flush, during which more records can arrive
            last_record, self._last_record_received = self._last_record_received, None
            try:
                await self.structured_storage.flush_cache()
                if self.unstructured_storage:
                    await self.unstructured_storage.flush_cache()
            except Exception:
                self.logger.error(
                    "Failed to save current records, retrying in %d seconds",
                    BATCH_COMMIT_TIMEOUT,
                    exc_info=True,
                )
                self._last_record_received = self._last_record_received or last_record
                await asyncio.sleep(BATCH_COMMIT_TIMEOUT)

    def _report_completed_visits(self) -> None:
        """All completed finalize_visit_id tasks get put into the completion_queue here"""
        # This list is needed because iterating over a list and changing it at the same time
        # is forbidden
        new_finalize_tasks: List[Tuple[VisitId, Optional[Task[None]], bool]] = []
        # Their tokens are about to be replaced, see _flush_late_records
        late_visits = set(self._late_flush_tasks.values())
        for visit_id, token, success in self.finalize_tasks:
            if visit_id not in late_visits and (
                not token or token.done()
            ):  # Either way all data for the visit_id was saved out
                saved = visit_id not in self._incomplete_visits
                self.completion_queue.put((visit_id, success and saved))
            else:
                new_finalize_tasks.append((visit_id, token, success))
        self.finalize_tasks = new_finalize_tasks

    async def update_completion_queue(self) -> NoReturn:
        """This coroutine gets cancelled by shutdown, which reports the rest"""
        while True:
            self._report_completed_visits()
            await asyncio.sleep(5)

    async def _start(self) -> Server:
        await self.structured_storage.init()
        if self.unstructured_storage:
            await self.unstructured_storage.init()
        return await asyncio.start_server(
            self._handler, "localhost", 0, family=socket.AF_INET
        )

    async def _run(self) -> None:
        # Hanging uploads must leave threads for commits and batches
        asyncio.get_running_loop().set_default_executor(
            ThreadPoolExecutor(2 * MAX_UPLOADS)
        )
        try:
            server = await self._start()
        except Exception:
            # As text, since not every exception can be unpickled
            self.status_queue.put(traceback.format_exc())
            raise
        address = server.sockets[0].getsockname()
        self.status_queue.put(address)
        # The manager reads statuses only when it submits commands. Unread ones
        # must not keep this process from exiting.
        self.status_queue.cancel_join_thread()
        status_queue_update = asyncio.create_task(
            self.update_status_queue(), name="StatusQueue"
        )
        timeout_check = asyncio.create_task(
            self.save_batch_if_past_timeout(), name="TimeoutCheck"
        )

        update_completion_queue = asyncio.create_task(
            self.update_completion_queue(), name="CompletionQueueFeeder"
        )
        # Blocks until we should shut down
        await self.should_shutdown()
        self._closing.set()
        await self._accept_waiting_clients(address)
        self.logger.info("Closing Server")
        server.close()
        self.logger.info("Closed Server")
        self.logger.info("Cancelling status_queue_update")
        status_queue_update.cancel()
        self.logger.info("Cancelled status_queue_update")
        self.logger.info("Cancelling timeout_check")
        timeout_check.cancel()
        self.logger.info("Cancelled timeout_check")
        self.logger.info("Starting wait_closed")
        await server.wait_closed()
        self.logger.info("Completed wait_closed")
        if self._handlers:  # It does not wait for those of reset connections
            await asyncio.wait(self._handlers)

        await self.shutdown(update_completion_queue)

    def run(self) -> None:
        # Ctrl-C reaches the whole process group. The parent shuts this one down
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        logging.getLogger("asyncio").setLevel(logging.WARNING)
        asyncio.run(self._run())


class DataSocket:
    """Wrapper around ClientSocket to make sending records to the StorageController more convenient"""

    def __init__(self, listener_address: Tuple[str, int], client_name: str) -> None:
        self.socket = ClientSocket(serialization="dill")
        self.socket.connect(*listener_address)
        self.logger = logging.getLogger("openwpm")
        self._send_lock = threading.Lock()
        self._unanswered = 0
        self._failed_visits: Set[VisitId] = set()
        """Finalized as failed since the last answer"""
        self._send(client_name)

    def _send(self, msg: Any) -> None:
        # Threads share this socket, and send() may write a message in parts
        with self._send_lock:
            try:
                self.socket.send(msg)
            except OSError as e:
                raise StorageConnectionError("The storage controller is gone") from e

    def store_record(
        self, table_name: TableName, visit_id: VisitId, data: Dict[str, Any]
    ) -> None:
        data["visit_id"] = visit_id
        self._send(
            (
                table_name,
                data,
            )
        )

    def finalize_visit_id(self, visit_id: VisitId, success: bool) -> None:
        if not success:
            self._failed_visits.add(visit_id)
        self._send(
            (
                RECORD_TYPE_META,
                {
                    "action": ACTION_TYPE_FINALIZE,
                    "visit_id": visit_id,
                    "success": success,
                },
            )
        )

    def confirm_visit(
        self, visit_id: VisitId, browser_id: BrowserId, timeout: Optional[float] = None
    ) -> VisitReport:
        """Waits until all records of a visit that browser and this socket have
        sent are stored. Not for a socket that threads share, and only one
        question at a time for a visit.

        Gives up after timeout seconds. Without one, after CONFIRM_TIMEOUT seconds
        in which storage reported no progress."""
        self._unanswered += 1
        self._send(
            (
                RECORD_TYPE_META,
                {
                    "action": ACTION_TYPE_CONFIRM,
                    "visit_id": visit_id,
                    "browser_id": browser_id,
                },
            )
        )
        limit = timeout or CONFIRM_TIMEOUT
        start = time.monotonic()
        deadline = start + limit
        slow = False
        while True:
            try:
                answer = self.socket.receive(deadline - time.monotonic())
            except TimeoutError:
                answer = None
            except OSError as e:
                raise StorageConnectionError("The storage controller is gone") from e
            # Not after nothing but silence
            heard = answer is not None or deadline > start + limit
            if not slow and heard and time.monotonic() - start > CONFIRM_TIMEOUT:
                slow = True
                self.logger.info(
                    "Storage is slow: visit_id %d has waited over %d s to be saved",
                    visit_id,
                    CONFIRM_TIMEOUT,
                )
            if answer is None:
                return VisitReport(VisitState.UNKNOWN)
            if answer.pop("progress", False):
                # Of this visit, or of what storage has to do before it reads on
                about = answer["visit_id"]
                if timeout is None and (
                    about == visit_id or about in self._failed_visits
                ):
                    deadline = time.monotonic() + limit
                # Buffered progress is received even after the deadline
                if time.monotonic() >= deadline:
                    return VisitReport(VisitState.UNKNOWN)
                continue
            self._unanswered -= 1
            if answer.pop("visit_id") == visit_id:  # Not a late one
                self._failed_visits.clear()  # Storage has read past them
                return VisitReport(VisitState[answer.pop("state")], **answer)

    def close(self) -> None:
        # Unread progress of a finalize would reset the connection just as well
        if self._unanswered or self._failed_visits:
            self.socket.close_after_answers(CLOSE_TIMEOUT)
        else:
            self.socket.close()


class StorageControllerHandle:
    """This class contains all methods relevant for the TaskManager
    to interact with the StorageController
    """

    sock: DataSocket
    """Open from launch() to shutdown()"""

    def __init__(
        self,
        structured_storage: StructuredStorageProvider,
        unstructured_storage: Optional[UnstructuredStorageProvider],
    ) -> None:
        self.listener_address: Optional[Tuple[str, int]] = None
        self.listener_process: Optional[Process] = None
        self.status_queue = Queue()
        self.completion_queue = Queue()
        self.shutdown_queue = Queue()
        self._last_status = None
        self._last_status_received: Optional[float] = None
        self.logger = logging.getLogger("openwpm")
        self.storage_controller = StorageController(
            structured_storage,
            unstructured_storage,
            status_queue=self.status_queue,
            completion_queue=self.completion_queue,
            shutdown_queue=self.shutdown_queue,
        )
        self.progress = self.storage_controller.progress

    def __enter__(self) -> "StorageControllerHandle":
        self.launch()
        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_val: Optional[BaseException],
        exc_tb: Optional[TracebackType],
    ) -> None:
        self.shutdown()

    def get_next_visit_id(self) -> VisitId:
        """Generate visit id as randomly generated positive integer less than 2^53.

        Parquet can support integers up to 64 bits, but Javascript can only
        represent integers up to 53 bits:
        https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/Number/MAX_SAFE_INTEGER
        Thus, we cap these values at 53 bits.
        """
        return VisitId(random.getrandbits(53))

    def save_configuration(
        self,
        manager_params: ManagerParamsInternal,
        browser_params: List[BrowserParamsInternal],
        openwpm_version: str,
        browser_version: str,
    ) -> None:
        task_id = random.getrandbits(32)
        self.sock.store_record(
            TableName("task"),
            INVALID_VISIT_ID,
            {
                "task_id": task_id,
                "manager_params": manager_params.to_json(),
                "openwpm_version": openwpm_version,
                "browser_version": browser_version,
            },
        )
        # Record browser details for each browser
        for browser_param in browser_params:
            self.sock.store_record(
                TableName("crawl"),
                INVALID_VISIT_ID,
                {
                    "browser_id": browser_param.browser_id,
                    "task_id": task_id,
                    "browser_params": browser_param.to_json(),
                },
            )
        self.sock.finalize_visit_id(INVALID_VISIT_ID, success=True)

    def launch(self) -> None:
        """Starts the storage controller"""
        self.storage_controller = Process(
            name="StorageController",
            target=StorageController.run,
            args=(self.storage_controller,),
        )
        self.storage_controller.daemon = True
        self.storage_controller.start()

        self.listener_address = self._wait_for_start()
        self.sock = DataSocket(self.listener_address, "StorageControllerHandle")

    def _wait_for_start(self) -> Tuple[str, int]:
        assert isinstance(self.storage_controller, Process)
        alive = True
        while alive:
            # Checked before reading, so that the last read sees all that was sent
            alive = self.storage_controller.is_alive()
            try:
                result = self.status_queue.get(timeout=1)
            except queue.Empty:
                continue
            if isinstance(result, str):
                raise RuntimeError(f"The storage controller failed to start:\n{result}")
            address: Tuple[str, int] = result
            return address
        raise RuntimeError(
            "The storage controller died during startup with exit code "
            f"{self.storage_controller.exitcode}"
        )

    def get_new_completed_visits(self) -> List[Tuple[int, bool]]:
        """
        Returns a list of all visit ids that have been processed since
        the last time the method was called and whether or not they
        ran successfully.

        This method will return an empty list in case no visit ids have
        been processed since the last time this method was called
        """
        finished_visit_ids = list()
        while not self.completion_queue.empty():
            finished_visit_ids.append(self.completion_queue.get())
        return finished_visit_ids

    def shutdown(self) -> Optional[int]:
        """Let the storage controller process finish, or kill it once it has
        stored nothing for SHUTDOWN_TIMEOUT. Either way nothing is stored or reported
        afterwards.

        Returns its exit code. Unless that is 0, data may be missing.
        """
        assert isinstance(self.storage_controller, Process)
        if hasattr(self, "sock"):  # Missing if launch() failed
            self.sock.close()  # The storage controller waits for its clients
        self.logger.debug("Sending the shutdown signal to the Storage Controller...")
        self.shutdown_queue.put(SHUTDOWN_SIGNAL)
        start_time = time.time()
        deadline = time.monotonic() + SHUTDOWN_TIMEOUT
        while self.storage_controller.is_alive():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.storage_controller.join(min(remaining, 1))
            if self.progress.is_set():
                self.progress.clear()
                deadline = time.monotonic() + SHUTDOWN_TIMEOUT
        if self.storage_controller.is_alive():
            self.logger.critical(
                "Killing the storage controller, which stored nothing for %d "
                "seconds. Data may be missing.",
                SHUTDOWN_TIMEOUT,
            )
            self.storage_controller.kill()
            self.storage_controller.join()
        elif self.storage_controller.exitcode != 0:
            self.logger.critical(
                "The storage controller died with exit code %s. Data may be missing.",
                self.storage_controller.exitcode,
            )
        self.logger.debug(
            "%s took %s seconds to close."
            % (type(self).__name__, str(time.time() - start_time))
        )
        exit_code: Optional[int] = self.storage_controller.exitcode
        return exit_code

    def get_most_recent_status(self) -> int:
        """Return the most recent queue size sent from the Storage Controller process"""

        # Block until we receive the first status update
        if self._last_status is None:
            return self.get_status()

        # Drain status queue until we receive most recent update
        while not self.status_queue.empty():
            self._last_status = self.status_queue.get()
            self._last_status_received = time.time()

        # Check last status signal
        if (time.time() - self._last_status_received) > STATUS_TIMEOUT:
            raise RuntimeError(
                "No status update from the storage controller process "
                "for %d seconds." % (time.time() - self._last_status_received)
            )

        return self._last_status

    def get_status(self) -> int:
        """Get listener process status. If the status queue is empty, block."""
        try:
            self._last_status = self.status_queue.get(
                block=True, timeout=STATUS_TIMEOUT
            )
            self._last_status_received = time.time()
        except queue.Empty:
            assert self._last_status_received is not None
            raise RuntimeError(
                "No status update from the storage controller process "
                "for %d seconds." % (time.time() - self._last_status_received)
            )
        assert isinstance(self._last_status, int)
        return self._last_status
