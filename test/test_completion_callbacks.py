import fcntl
import logging
import sys
import threading
import time
from collections import defaultdict
from functools import partial
from pathlib import Path
from typing import DefaultDict, Dict, List, Optional
from unittest.mock import Mock

import pytest
from pyarrow import Table

from openwpm.browser_manager import BrowserManagerHandle
from openwpm.command_sequence import CommandSequence
from openwpm.config import BrowserParamsInternal, ManagerParamsInternal
from openwpm.errors import CommandExecutionError, StorageConnectionError
from openwpm.storage import storage_controller
from openwpm.storage.local_storage import LocalArrowProvider
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.storage.storage_controller import StorageControllerHandle
from openwpm.storage.storage_providers import StructuredStorageProvider, TableName
from openwpm.task_manager import TaskManager
from openwpm.types import BrowserId, VisitId
from openwpm.utilities.multiprocess_utils import Process

pytestmark = pytest.mark.pyonly

NUM_VISITS = 450  # Few enough for the Parquet provider to report them all at shutdown
# Their size is that of real visit ids
VISIT_IDS = [VisitId(2**52 + i) for i in range(NUM_VISITS)]


class Crawl:
    """A TaskManager without browsers, and the callback invocations per visit"""

    def __init__(self, provider: StructuredStorageProvider) -> None:
        self.calls: DefaultDict[VisitId, List[bool]] = defaultdict(list)
        handle = StorageControllerHandle(provider, None)
        pipe = handle.completion_queue._writer.fileno()
        fcntl.fcntl(pipe, fcntl.F_SETPIPE_SZ, 4096)
        handle.launch()
        assert isinstance(handle.storage_controller, Process)
        self.process = handle.storage_controller

        self.manager = manager = TaskManager.__new__(TaskManager)
        manager.tracing = None
        manager.closing = False
        manager._storage_closed = threading.Event()
        manager._lost_visits = 0
        manager.browsers = []
        manager.logger = logging.getLogger("openwpm")
        manager.logging_server = self.logging_server = Mock()
        manager.storage_controller_handle = handle
        manager.unsaved_command_sequences = {}
        manager.callback_thread = threading.Thread(
            target=manager._mark_command_sequences_complete, daemon=True
        )
        manager.callback_thread.start()

    def callback(self, visit_id: VisitId, success: bool) -> None:
        self.calls[visit_id].append(success)
        if visit_id == VISIT_IDS[0]:
            raise ValueError("raised by the first callback")
        if visit_id == VISIT_IDS[1]:
            sys.exit("raised by the second callback")

    def add_callbacks(self, visit_ids: List[VisitId]) -> None:
        for visit_id in visit_ids:
            self.manager.unsaved_command_sequences[visit_id] = CommandSequence(
                "https://example.com", callback=partial(self.callback, visit_id)
            )

    def store_visits(self, visit_ids: List[VisitId]) -> None:
        sock = self.manager.storage_controller_handle.sock
        for visit_id in visit_ids:
            data = {"browser_id": 1, "site_url": "https://example.com"}
            sock.store_record(TableName("site_visits"), visit_id, data)
            sock.finalize_visit_id(visit_id, True)

    def close(self) -> None:
        errors = []

        def close() -> None:
            try:
                self.manager.close()
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        closer = threading.Thread(target=close, daemon=True)
        closer.start()
        closer.join(40)
        assert not closer.is_alive(), "close() hangs"
        if errors:
            raise errors[0]


@pytest.mark.parametrize(
    "with_callback",
    [[], VISIT_IDS[:200], VISIT_IDS],
    ids=["none", "some", "all"],
)
def test_visits_reported_at_shutdown(
    tmp_path: Path, with_callback: List[VisitId]
) -> None:
    crawl = Crawl(LocalArrowProvider(tmp_path))
    crawl.add_callbacks(with_callback)
    crawl.store_visits(VISIT_IDS)
    crawl.close()
    assert crawl.process.exitcode == 0
    expected: Dict[VisitId, List[bool]] = {v: [True] for v in with_callback}
    assert crawl.calls == expected


def test_unreported_visits_fail(tmp_path: Path) -> None:
    crawl = Crawl(LocalArrowProvider(tmp_path))
    crawl.add_callbacks(VISIT_IDS[:2])
    crawl.process.kill()
    with pytest.raises(StorageConnectionError, match=r"code -9, .* for it: 2\."):
        crawl.close()
    assert crawl.calls == {v: [False] for v in VISIT_IDS[:2]}


@pytest.mark.parametrize("callbacks", [0, 3])
@pytest.mark.parametrize(
    "error, hides_loss",
    [
        (None, False),
        (SystemExit(0), False),
        (SystemExit(), False),
        (SystemExit(2), True),
        (KeyError("raised by the crawl"), True),
    ],
    ids=repr,
)
def test_failed_last_flush_is_raised(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    error: Optional[BaseException],
    hides_loss: bool,
    callbacks: int,
) -> None:
    class FailingProvider(LocalArrowProvider):
        async def write_table(
            self, table_name: TableName, table: Table, basename_template: str
        ) -> None:
            raise OSError("Could not connect")

    crawl = Crawl(FailingProvider(tmp_path))
    crawl.add_callbacks(VISIT_IDS[:callbacks])
    crawl.store_visits(VISIT_IDS[:3])
    with pytest.raises(BaseException) as raised:
        with crawl.manager:
            if error:
                raise error
    if hides_loss:
        assert raised.value is error
    else:
        assert isinstance(raised.value, StorageConnectionError)
        assert ("for it: 3." in str(raised.value)) == bool(callbacks)
    assert "ended with exit code 1, so data may be missing" in caplog.text
    assert crawl.calls == {v: [False] for v in VISIT_IDS[:callbacks]}
    assert not crawl.process.is_alive()
    crawl.logging_server.close.assert_called_once()


def test_storage_is_killed_after_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Nothing may be stored after its visit was reported as failed"""
    monkeypatch.setattr(storage_controller, "SHUTDOWN_TIMEOUT", 10)

    class StuckProvider(LocalArrowProvider):
        async def write_table(
            self, table_name: TableName, table: Table, basename_template: str
        ) -> None:
            time.sleep(1000)

    crawl = Crawl(StuckProvider(tmp_path))
    crawl.add_callbacks(VISIT_IDS[:3])
    crawl.store_visits(VISIT_IDS[:3])
    with pytest.raises(StorageConnectionError, match=r"code -9, .* for it: 3\."):
        crawl.close()
    assert not crawl.process.is_alive()
    assert crawl.calls == {v: [False] for v in VISIT_IDS[:3]}


def test_visits_are_saved_if_a_browser_cannot_be_closed(tmp_path: Path) -> None:
    crawl = Crawl(LocalArrowProvider(tmp_path))
    broken = BrowserManagerHandle(
        ManagerParamsInternal(),
        BrowserParamsInternal(
            browser_id=BrowserId(1), profile_archive_dir=tmp_path / "archive"
        ),
        Mock(),
    )
    # Lacks the files that dump_profile requires
    broken.current_profile_path = tmp_path / "profile"
    broken.current_profile_path.mkdir()
    other = Mock(command_thread=None)
    crawl.manager.browsers = [broken, other]
    crawl.add_callbacks(VISIT_IDS[:3])
    crawl.store_visits(VISIT_IDS[:3])
    with pytest.raises(RuntimeError, match="Profile dump not successful"):
        crawl.manager.close()
    other.shutdown_browser.assert_called_once()
    assert crawl.process.exitcode == 0
    assert crawl.calls == {v: [True] for v in VISIT_IDS[:3]}


def test_failure_is_raised_if_a_browser_cannot_be_closed(tmp_path: Path) -> None:
    crawl = Crawl(LocalArrowProvider(tmp_path))
    crawl.manager.browsers = [
        Mock(
            browser_id=1,
            command_thread=None,
            shutdown_browser=Mock(side_effect=AssertionError),
        )
    ]
    crawl.manager.failure_status = {
        "ErrorType": "ExceedLaunchFailureLimit",
        "CommandSequence": CommandSequence("https://example.com"),
    }
    with pytest.raises(CommandExecutionError, match="could not restart a browser"):
        crawl.manager._check_failure_status()


def test_close_from_callback_is_refused(tmp_path: Path) -> None:
    crawl = Crawl(SQLiteStorageProvider(tmp_path / "crawl.sqlite"))
    errors = []
    called = threading.Event()

    def callback(success: bool) -> None:
        try:
            crawl.manager.close()
        except RuntimeError as e:
            errors.append(str(e))
        called.set()

    crawl.manager.unsaved_command_sequences[VISIT_IDS[2]] = CommandSequence(
        "https://example.com", callback=callback
    )
    crawl.store_visits([VISIT_IDS[2]])
    assert called.wait(20)
    assert errors == ["Cannot close the TaskManager from a callback"]
    crawl.close()
    assert crawl.process.exitcode == 0


def test_tracing_is_closed_if_the_storage_controller_cannot_be_shut_down(
    tmp_path: Path,
) -> None:
    crawl = Crawl(SQLiteStorageProvider(tmp_path / "crawl-data.sqlite"))
    crawl.manager.tracing = Mock()
    handle = crawl.manager.storage_controller_handle
    shutdown = handle.shutdown
    handle.shutdown = Mock(  # type: ignore[method-assign]
        side_effect=RuntimeError("the message")
    )
    try:
        with pytest.raises(RuntimeError, match="the message"):
            crawl.manager.close()
        crawl.manager.tracing.close.assert_called_once_with()
    finally:
        shutdown()
        crawl.manager.callback_thread.join(40)
    assert not crawl.manager.callback_thread.is_alive()
    assert crawl.process.exitcode == 0


def test_tracing_is_closed_if_the_storage_controller_does_not_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        StorageControllerHandle,
        "launch",
        Mock(side_effect=RuntimeError("the message")),
    )
    manager = TaskManager.__new__(TaskManager)
    manager.tracing = tracing = Mock()
    manager.logging_server = Mock()
    provider = SQLiteStorageProvider(tmp_path / "crawl-data.sqlite")
    with pytest.raises(RuntimeError, match="the message"):
        manager._launch_storage_controller(provider, None)
    tracing.close.assert_called_once_with()
