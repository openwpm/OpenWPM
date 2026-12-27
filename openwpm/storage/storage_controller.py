import asyncio
import base64
import contextlib
import logging
import queue
import random
import re
import socket
import struct
import threading
import time
import traceback
from asyncio import IncompleteReadError, Task
from asyncio.base_events import Server
from collections import defaultdict
from types import TracebackType
from typing import Any, DefaultDict, Dict, List, NoReturn, Optional, Set, Tuple, Type

from multiprocess import Queue

from openwpm.utilities.multiprocess_utils import Process

from ..config import BrowserParamsInternal, ManagerParamsInternal
from ..errors import StorageConnectionError
from ..socket_interface import ClientSocket, get_message_from_reader
from ..types import VisitId
from .parquet_schema import PQ_SCHEMAS
from .storage_providers import (
    StructuredStorageProvider,
    TableName,
    UnstructuredStorageProvider,
)

RECORD_TYPE_CONTENT = "page_content"
RECORD_TYPE_META = "meta_information"
ACTION_TYPE_FINALIZE = "Finalize"
ACTION_TYPE_INITIALIZE = "Initialize"

RECORD_TYPE_CREATE = "create_table"
STATUS_TIMEOUT = 120  # seconds
SHUTDOWN_SIGNAL = "SHUTDOWN"
BATCH_COMMIT_TIMEOUT = 30  # commit a batch if no new records for N seconds
SHUTDOWN_TIMEOUT = 300  # seconds until an unresponsive storage process is killed
ACCEPT_TIMEOUT = 60  # seconds to accept the clients still waiting at shutdown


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
        self.logger = logging.getLogger("openwpm")
        self.store_record_tasks: DefaultDict[VisitId, list[Task[None]]] = defaultdict(
            list
        )
        """Contains all store_record tasks for a given visit_id"""
        self.finalize_tasks: list[tuple[VisitId, Optional[Task[None]], bool]] = []
        """Contains all information required for update_completion_queue to work
            Tuple structure is: VisitId, optional completion token, success
        """
        self._finalized_visits: Dict[VisitId, None] = {}
        """Recently finalized visit_ids, oldest first"""
        self._late_flush_tasks: Dict[Task[None], VisitId] = {}
        """Flushes of records that arrived after their visit's finalize"""
        self._orphan_tables: Set[TableName] = set()
        """Tables for which a record outside any visit was already logged"""
        self._lost_files: Set[str] = set()
        """Hashes of files that could not be stored. The extension may not send
        a file again, so any later record can refer to one."""
        self._incomplete_visits: Set[VisitId] = {INVALID_VISIT_ID}
        """Visits already marked as incomplete. INVALID_VISIT_ID is in it so that it
        never gets marked."""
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
        try:
            await self.handler(reader, writer)
        except Exception as e:
            self.logger.error(
                "An exception occurred while processing records", exc_info=e
            )
        writer.close()
        with contextlib.suppress(ConnectionError):  # Reported by handler()
            await writer.wait_closed()

    async def handler(
        self, reader: asyncio.StreamReader, _: asyncio.StreamWriter
    ) -> None:
        """Created for every new connection to the Server"""
        client_name = await get_message_from_reader(reader)
        self.logger.info(f"Initializing new handler for {client_name}")
        while reader.exception() is None:
            try:
                await self._handle_messages(reader)
                break
            except Exception:
                # Clients do not reconnect, so ending the handler would lose
                # everything they still send.
                self.logger.error("Lost a message from %s", client_name, exc_info=True)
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

    async def _handle_messages(self, reader: asyncio.StreamReader) -> None:
        while True:
            try:
                record: Tuple[str, Any] = await get_message_from_reader(reader)
            except (IncompleteReadError, ConnectionError):
                break
            if len(record) != 2:
                self.logger.error("Query is not the correct length %s", repr(record))
                continue

            self._last_record_received = time.time()
            record_type, data = record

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
                    await self.unstructured_storage.store_blob(
                        filename=content_hash, blob=content
                    )
                except Exception:
                    self._lost_files.add(content_hash)
                    raise
                self._lost_files.discard(content_hash)
                continue

            if "visit_id" not in data:
                self.logger.error(
                    "Skipping record: No visit_id contained in record %r", record
                )
                continue

            visit_id = VisitId(data["visit_id"])

            if record_type == RECORD_TYPE_META:
                await self._handle_meta(visit_id, data)
                continue

            table_name = TableName(record_type)
            await self.store_record(table_name, visit_id, data)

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
                self._store_record(table=table_name, visit_id=visit_id, record=data)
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
        for key, value in record.items():
            if (
                key.endswith("_hash")
                and isinstance(value, str)
                and value in self._lost_files
            ):
                raise RuntimeError(f"{key} refers to the lost file {value}")

    async def _flush_late_records(self, visit_id: VisitId) -> None:
        token = await self.finalize_visit_id(visit_id, success=True)
        if token is None:
            return
        # The visit's first finalize owns its outcome and completion entry;
        # hold that completion until the late records are stored too. Flushes
        # resolve tokens in order, so the later token implies the earlier one.
        for i, (v, _, success) in enumerate(self.finalize_tasks):
            if v == visit_id:
                self.finalize_tasks[i] = (v, token, success)

    async def _handle_meta(self, visit_id: VisitId, data: Dict[str, Any]) -> None:
        """
        Messages for the table RECORD_TYPE_SPECIAL are meta information
        communicated to the storage controller
        Supported message types:
        - finalize: A message sent by the extension to
                    signal that a visit_id is complete.
        - initialize: TODO: Start complaining if we receive data for a visit_id
                      before the initialize event happened.
                      See also https://github.com/openwpm/OpenWPM/issues/846
        """
        action: str = data["action"]
        if action == ACTION_TYPE_INITIALIZE:
            return
        elif action == ACTION_TYPE_FINALIZE:
            success: bool = data["success"]
            # No await before the bookkeeping: a concurrent handler must see it.
            if visit_id in self._finalized_visits:
                self.logger.warning(
                    "Ignoring duplicate finalize (success=%s) for visit_id %d",
                    success,
                    visit_id,
                )
                return
            self._finalized_visits[visit_id] = None
            if len(self._finalized_visits) > FINALIZED_VISIT_MEMORY:
                # INVALID_VISIT_ID keeps receiving records for the whole crawl.
                oldest = next(
                    v for v in self._finalized_visits if v != INVALID_VISIT_ID
                )
                del self._finalized_visits[oldest]
            completion_token = await self.finalize_visit_id(visit_id, success)
            self.finalize_tasks.append((visit_id, completion_token, success))
        else:
            raise ValueError("Unexpected action: %s", action)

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
            return None

        store_record_tasks = self.store_record_tasks.pop(visit_id)
        # END OF CRITICAL SECTION

        self.logger.info("Awaiting all tasks for visit_id %d", visit_id)
        for task in store_record_tasks:
            try:
                await task
            except Exception:
                # Raising would lose the visit's other records and, during
                # shutdown, everything still cached.
                success = False
                self.logger.error(
                    "Lost a record for visit_id %d", visit_id, exc_info=True
                )

        self.logger.debug(
            "Awaited all tasks for visit_id %d while finalizing", visit_id
        )

        # A failed attempt still keeps what it could convert. The second returns
        # the token for that.
        for _ in range(2):
            interrupted = not success and visit_id not in self._incomplete_visits
            if interrupted:
                self._incomplete_visits.add(visit_id)
            try:
                completion_token = await self.structured_storage.finalize_visit_id(
                    visit_id, interrupted=interrupted
                )
                return completion_token
            except Exception:
                success = False
                self.logger.error("Lost data of visit_id %d", visit_id, exc_info=True)
        return None

    async def update_status_queue(self) -> NoReturn:
        """Send manager process a status update.

        This coroutine will get cancelled with an exception
        so there is no need for an orderly return
        """
        while True:
            await asyncio.sleep(STATUS_UPDATE_INTERVAL)
            visit_id_count = len(self.store_record_tasks.keys())
            task_count = 0
            for task_list in self.store_record_tasks.values():
                for task in task_list:
                    if not task.done():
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
        completion_tokens = {}
        await asyncio.gather(*self._late_flush_tasks)
        # What is saved stays saved, even if the steps below fail
        self._report_completed_visits()
        visit_ids = list(self.store_record_tasks.keys())
        for visit_id in visit_ids:
            # Even if the token is None, we still want to put the visit_id
            # in the completion queue
            completion_tokens[visit_id] = await self.finalize_visit_id(
                visit_id, success=visit_id == INVALID_VISIT_ID
            )

        await self.structured_storage.flush_cache()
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
            await self.unstructured_storage.flush_cache()
            await self.unstructured_storage.shutdown()

    async def should_shutdown(self) -> None:
        """Returns when we should shut down"""

        loop = asyncio.get_running_loop()
        received = asyncio.Event()

        def wait() -> None:
            self.shutdown_queue.get()
            loop.call_soon_threadsafe(received.set)

        # Unlike an executor's thread, a daemon does not block the exit on Ctrl-C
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
                await asyncio.sleep(BATCH_COMMIT_TIMEOUT)
                continue
            self._last_record_received = None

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

        await self.shutdown(update_completion_queue)

    def run(self) -> None:
        logging.getLogger("asyncio").setLevel(logging.WARNING)
        asyncio.run(self._run())


class DataSocket:
    """Wrapper around ClientSocket to make sending records to the StorageController more convenient"""

    def __init__(self, listener_address: Tuple[str, int], client_name: str) -> None:
        self.socket = ClientSocket(serialization="dill")
        self.socket.connect(*listener_address)
        self.logger = logging.getLogger("openwpm")
        self._send_lock = threading.Lock()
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

    def close(self) -> None:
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

    def shutdown(self) -> None:
        """Let the storage controller process finish, or kill it after
        SHUTDOWN_TIMEOUT. Either way nothing is stored or reported afterwards."""
        assert isinstance(self.storage_controller, Process)
        if hasattr(self, "sock"):  # Missing if launch() failed
            self.sock.close()  # The storage controller waits for its clients
        self.logger.debug("Sending the shutdown signal to the Storage Controller...")
        self.shutdown_queue.put(SHUTDOWN_SIGNAL)
        start_time = time.time()
        self.storage_controller.join(SHUTDOWN_TIMEOUT)
        if self.storage_controller.is_alive():
            self.logger.critical(
                "Killing the storage controller, which did not finish within %d "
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
