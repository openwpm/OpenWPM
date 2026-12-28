import copy
import itertools
import json
import logging
import os
import signal
import socket
import sqlite3
import threading
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, Generator, List, Optional, Tuple, Type
from unittest.mock import MagicMock, Mock, call

import pytest
from multiprocess import Queue
from selenium.common.exceptions import WebDriverException
from selenium.webdriver import Firefox

from openwpm import task_manager, visit_event
from openwpm.browser_manager import (
    BrowserManager,
    BrowserManagerHandle,
    CommandSequenceOutcome,
    _command_data,
)
from openwpm.command_sequence import CommandSequence
from openwpm.commands import browser_commands
from openwpm.commands.browser_commands import (
    CloseWindowsCommand,
    EndServiceWorkersCommand,
    FinalizeCommand,
)
from openwpm.commands.profile_commands import DumpProfileCommand
from openwpm.commands.types import BaseCommand
from openwpm.config import BrowserParamsInternal, ManagerParamsInternal
from openwpm.errors import (
    BrowserConfigError,
    CommandExecutionError,
    InstrumentBlockedError,
    StorageConnectionError,
)
from openwpm.socket_interface import ClientSocket
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.storage.storage_controller import (
    DataSocket,
    StorageControllerHandle,
    VisitReport,
    VisitState,
)
from openwpm.storage.storage_providers import TableName
from openwpm.task_manager import TaskManager
from openwpm.types import BrowserId, VisitId
from openwpm.visit_event import VisitEvent
from test.utilities import TwoArgumentError

pytestmark = pytest.mark.pyonly


class TwoArgumentWebDriverError(TwoArgumentError, WebDriverException):
    pass


class TwoArgumentConfigError(BrowserConfigError):
    def __init__(self, message: str, detail: str) -> None:
        super().__init__(message)
        self.detail = detail


class LockError(Exception):
    """pickle.dumps rejects it"""

    def __init__(self, message: str, detail: str) -> None:
        super().__init__(message, detail)
        self.lock = threading.Lock()


def dns_error(*_: str) -> WebDriverException:
    return WebDriverException("Reached error page: about:neterror?e=dnsNotFound&u=x.")


class RaiseCommand(BaseCommand):
    def __init__(self, error: Callable[[str, str], Exception]) -> None:
        self.error = error

    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParamsInternal,
        manager_params: ManagerParamsInternal,
        extension_socket: ClientSocket,
    ) -> None:
        raise self.error("the message", "the detail")


class UnstorableCommand(RaiseCommand):
    def __init__(self, error: Callable[[str, str], Exception]) -> None:
        super().__init__(error)
        self.data = {(1, 2): 3}  # json.dumps rejects the key


class ExitingRepr:
    def __repr__(self) -> str:
        raise SystemExit


class ExitingCommand(RaiseCommand):
    def __init__(self, error: Callable[[str, str], Exception]) -> None:
        super().__init__(error)
        self.data = ExitingRepr()


class SleepCommand(RaiseCommand):
    def __init__(self) -> None:
        pass

    def execute(self, *_: Any) -> None:
        threading.Event().wait()


class OwnFinalizeCommand(FinalizeCommand):
    pass


class OwnCommandSequence(CommandSequence):
    def get_commands_with_timeout(self) -> List[Tuple[BaseCommand, int]]:
        commands = super().get_commands_with_timeout()
        return [*commands[:-1], (OwnFinalizeCommand(), 10)]


class Browser:
    """A BrowserManagerHandle whose real BrowserManager process has no Firefox"""

    def __init__(self, profile_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.profile_dir = profile_dir
        self.deploy_error = threading.Event()
        monkeypatch.setattr(
            "openwpm.browser_manager.deploy_firefox.deploy_firefox", self.deploy
        )
        monkeypatch.setattr(BrowserManager, "_start_extension", Mock())
        monkeypatch.setattr(
            browser_commands, "wait_until_settled", Mock(return_value=[])
        )
        monkeypatch.setattr("openwpm.browser_manager.time.sleep", Mock())
        self.sock = Mock()
        self.sock.confirm_visit.return_value = VisitReport(VisitState.SAVED)
        self.handle = BrowserManagerHandle(
            ManagerParamsInternal(),
            BrowserParamsInternal(browser_id=BrowserId(1)),
            self.sock,
        )
        # A graceful close waits 30 s for an answer when the process is dead
        monkeypatch.setattr(
            self.handle,
            "close_browser_manager",
            lambda force=False: self.handle.kill_browser_manager(),
        )
        self.task_manager = manager = TaskManager.__new__(TaskManager)
        manager.closing = False
        manager.tracing = None
        manager.failure_count = 0
        manager.failure_limit = 5
        manager.failure_status = None
        manager.threadlock = threading.Lock()
        manager.logger = logging.getLogger("openwpm")
        manager.browsers = [self.handle]
        manager.storage_controller_handle = storage = Mock()
        storage.shutdown.return_value = 0
        storage.get_next_visit_id.return_value = VisitId(7)
        storage.get_most_recent_status.return_value = 0
        self.restarts = Mock(wraps=self.handle.restart_browser_manager)
        monkeypatch.setattr(self.handle, "restart_browser_manager", self.restarts)
        assert self.handle.launch_browser_manager()

    def deploy(
        self, status_queue: Queue, *_: Any
    ) -> Tuple[MagicMock, Path, None]:  # Runs in the BrowserManager process
        profile = self.profile_dir / str(os.getpid())
        profile.mkdir()
        for name in ["cookies.sqlite", "places.sqlite", "storage.sqlite"]:
            (profile / name).touch()
        status_queue.put(("STATUS", "Profile Created", profile))
        if self.deploy_error.is_set():
            raise TwoArgumentConfigError("the message", "the detail")
        status_queue.put(("STATUS", "Profile Tar", None))
        status_queue.put(("STATUS", "Display", (None, None)))
        status_queue.put(("STATUS", "Launch Attempted", None))
        status_queue.put(("STATUS", "Browser Launched", os.getpid()))
        webdriver = MagicMock()
        webdriver.execute_script.return_value = []  # No service worker
        return webdriver, profile, None

    def run(self, *commands: BaseCommand, reset: bool = False) -> None:
        command_sequence = CommandSequence("https://example.com", reset=reset)
        for command in commands:
            command_sequence.append_command(command, timeout=10)
        self.task_manager._start_thread(self.handle, command_sequence).join(30)
        assert self.handle.ready()

    def failure_type(self) -> Optional[str]:
        status = self.task_manager.failure_status
        return status["ErrorType"] if status else None

    def crawl_history(self) -> List[Dict[str, Any]]:
        return [
            call.args[2]
            for call in self.sock.store_record.call_args_list
            if call.args[0] == "crawl_history"
        ]


@pytest.fixture
def browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[Browser, None, None]:
    browser = Browser(tmp_path, monkeypatch)
    yield browser
    browser.handle.kill_browser_manager()


@pytest.mark.parametrize(
    "error", [ValueError, TwoArgumentError, TwoArgumentWebDriverError, LockError]
)
def test_command_error_is_recorded(browser: Browser, error: Type[Exception]) -> None:
    dead = browser.handle.browser_manager
    browser.run(RaiseCommand(error))

    row = browser.crawl_history()[-1]
    assert row["command_status"] == "error"
    assert error.__name__ in row["error"]
    assert "the message" in row["error"]
    assert json.loads(row["traceback"])["tb_frame"]["f_code"]["co_name"] == "run_impl"
    finalize = browser.sock.finalize_visit_id
    finalize.assert_called_once_with(success=False, visit_id=7)
    assert browser.task_manager.failure_count == 1
    assert browser.handle.browser_manager is not dead

    browser.run()
    assert browser.crawl_history()[-1]["command"] == "FinalizeCommand"
    assert browser.crawl_history()[-1]["command_status"] == "ok"


@pytest.mark.parametrize("command", [RaiseCommand, UnstorableCommand, ExitingCommand])
def test_critical_error_reaches_the_user(
    browser: Browser, command: Type[RaiseCommand]
) -> None:
    browser.run(command(TwoArgumentConfigError))
    statuses = [row["command_status"] for row in browser.crawl_history()]
    assert statuses == (["ok", "critical"] if command is RaiseCommand else ["ok"])
    finalize = browser.sock.finalize_visit_id
    finalize.assert_called_once_with(success=False, visit_id=7)
    browser.restarts.assert_not_called()
    with pytest.raises(BrowserConfigError, match="the message"):
        browser.task_manager._check_failure_status()


def test_blocked_instrument_does_not_restart_the_browser(browser: Browser) -> None:
    process = browser.handle.browser_manager
    browser.run(RaiseCommand(InstrumentBlockedError))
    blocked, *_, finalize = browser.crawl_history()[-4:]
    assert blocked["command_status"] == "error"
    assert "the message" in blocked["error"]
    assert finalize["command_status"] == "ok"
    assert browser.task_manager.failure_count == 0
    assert browser.handle.browser_manager is process


def raise_file_not_found(*_: Any) -> bool:
    raise FileNotFoundError("deleted by Firefox")


@pytest.fixture
def failing_thread(browser: Browser, monkeypatch: pytest.MonkeyPatch) -> Browser:
    browser.handle.browser_params.maximum_profile_size = 1
    monkeypatch.setattr(
        "openwpm.browser_manager.profile_size_exceeds_max_size", raise_file_not_found
    )
    return browser


@pytest.mark.parametrize("reset", [True, False])
def test_browser_restarts_after_unexpected_error(browser: Browser, reset: bool) -> None:
    handle, manager = browser.handle, browser.task_manager
    dead = handle.browser_manager
    # Stores site_visits, then fails on the first crawl_history row
    browser.sock.store_record.side_effect = [None, ValueError("not serializable")]
    browser.run(reset=reset)
    browser.sock.finalize_visit_id.assert_called_once_with(success=False, visit_id=7)
    assert handle.browser_manager is not dead
    assert handle.is_fresh is reset, "only a reset may drop the profile"
    assert not handle.restart_required
    assert manager.failure_count == 1
    assert manager.failure_status is None


def test_crawl_stops_if_the_browser_cannot_restart(failing_thread: Browser) -> None:
    failing_thread.deploy_error.set()
    failing_thread.run()
    assert failing_thread.failure_type() == "ExceedLaunchFailureLimit"
    assert failing_thread.handle.restart_required


def test_closing_crawl_does_not_restart_the_browser(
    failing_thread: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = failing_thread.handle.browser_manager

    def close_then_fail(*_: Any) -> bool:
        failing_thread.task_manager.closing = True
        return raise_file_not_found()

    monkeypatch.setattr(
        "openwpm.browser_manager.profile_size_exceeds_max_size", close_then_fail
    )
    failing_thread.run()
    assert failing_thread.handle.browser_manager is process


@pytest.mark.parametrize(
    "command", ["CloseWindowsCommand", "EndServiceWorkersCommand", "FinalizeCommand"]
)
def test_memory_limit_does_not_fail_a_finished_visit(
    browser: Browser, command: str
) -> None:
    process = browser.handle.browser_manager
    store_record = browser.sock.store_record

    def exceed_limit(table: str, _: VisitId, row: Dict[str, Any]) -> None:
        if row.get("command") == command:
            browser.handle.require_restart("memory")

    store_record.side_effect = exceed_limit
    browser.run()
    browser.sock.finalize_visit_id.assert_not_called()
    assert browser.crawl_history()[-1]["command"] == "FinalizeCommand"
    assert browser.handle.browser_manager is not process


def test_failure_at_the_end_of_a_visit_fails_it(
    browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    fail = Mock(side_effect=ValueError)
    monkeypatch.setattr(EndServiceWorkersCommand, "execute", fail)
    browser.handle.kill_browser_manager()
    assert browser.handle.launch_browser_manager()
    browser.run()
    assert browser.crawl_history()[-1]["command"] == "EndServiceWorkersCommand"
    browser.sock.finalize_visit_id.assert_called_once_with(success=False, visit_id=7)


def test_crawl_stops_after_too_many_unexpected_errors(failing_thread: Browser) -> None:
    failing_thread.task_manager.failure_limit = 0
    failing_thread.run()
    assert failing_thread.failure_type() == "ExceedCommandFailureLimit"


def test_repeated_unexpected_errors_stop_the_crawl(failing_thread: Browser) -> None:
    failing_thread.task_manager.failure_limit = 1
    failing_thread.run()
    assert failing_thread.task_manager.failure_count == 1
    failing_thread.run()
    assert failing_thread.failure_type() == "ExceedCommandFailureLimit"


def test_success_resets_the_failure_count(browser: Browser) -> None:
    browser.task_manager.failure_count = 3
    browser.run()
    assert browser.task_manager.failure_count == 0


def test_dns_error_restarts_the_browser_without_counting(browser: Browser) -> None:
    browser.task_manager.failure_count = 3
    browser.run(RaiseCommand(dns_error))
    assert browser.crawl_history()[-1]["command_status"] == "neterror"
    browser.sock.finalize_visit_id.assert_called_once_with(success=False, visit_id=7)
    browser.restarts.assert_called_once_with(clear_profile=False)
    assert browser.task_manager.failure_count == 3


def test_exceeded_limit_leaves_the_visit_to_the_shutdown(browser: Browser) -> None:
    browser.task_manager.failure_limit = 0
    browser.run(RaiseCommand(ValueError))
    assert browser.failure_type() == "ExceedCommandFailureLimit"
    browser.sock.finalize_visit_id.assert_not_called()
    browser.restarts.assert_not_called()


def test_failure_is_counted_before_the_visit_is_finalized(browser: Browser) -> None:
    manager = browser.task_manager
    counts = []

    def finalize(**_: Any) -> None:
        counts.append(manager.failure_count)
        if len(counts) == 1:
            raise OSError("broken socket")

    browser.sock.finalize_visit_id.side_effect = finalize
    browser.run(RaiseCommand(ValueError))
    assert counts == [1, 1], "finalized again after the error"
    assert manager.failure_count == 2
    browser.restarts.assert_called_once_with(clear_profile=False)


def test_failed_restart_stops_the_crawl(browser: Browser) -> None:
    browser.restarts.side_effect = [False]
    browser.task_manager.failure_count = 3
    browser.run(reset=True)
    browser.restarts.assert_called_once_with(clear_profile=True)
    assert browser.failure_type() == "ExceedLaunchFailureLimit"
    assert browser.task_manager.failure_count == 3


def test_memory_limit_ends_a_running_visit(browser: Browser) -> None:
    def exceed_limit(table: str, *_: Any) -> None:
        if table == "crawl_history":
            browser.handle.require_restart("memory")

    browser.task_manager.failure_count = 3
    browser.sock.store_record.side_effect = exceed_limit
    browser.run()
    assert len(browser.crawl_history()) == 1
    (event,) = visit_events(browser)
    assert (event["failure_phase"], event["failure_detail"]) == (
        "task_manager",
        "memory",
    )
    browser.sock.finalize_visit_id.assert_called_once_with(success=False, visit_id=7)
    browser.restarts.assert_called_once_with(clear_profile=False)
    assert browser.task_manager.failure_count == 3


def test_memory_limit_of_an_idle_browser_does_not_fail_the_next_visit(
    browser: Browser,
) -> None:
    browser.run()
    browser.handle.require_restart("memory")
    browser.run()
    browser.sock.finalize_visit_id.assert_not_called()
    browser.restarts.assert_called_once_with(when="before")
    assert browser.crawl_history()[-1]["command"] == "FinalizeCommand"
    assert not browser.handle.restart_required


def test_failed_restart_of_an_idle_browser_fails_the_visit(browser: Browser) -> None:
    browser.run()
    browser.handle.require_restart("memory")
    browser.restarts.side_effect = [False, False]
    browser.run()
    browser.sock.finalize_visit_id.assert_called_once_with(success=False, visit_id=7)
    assert browser.failure_type() == "ExceedLaunchFailureLimit"


def test_failure_after_an_idle_restart_fails_the_visit(browser: Browser) -> None:
    browser.run()
    browser.handle.require_restart("memory")
    browser.run(RaiseCommand(ValueError))
    browser.sock.finalize_visit_id.assert_called_once_with(success=False, visit_id=7)
    assert browser.restarts.call_count == 2


class RestartCommand(BaseCommand):
    def execute(self, *_: Any) -> None:
        self.restart_browser = True


@pytest.mark.parametrize("reset", [True, False])
def test_command_asks_for_a_restart_after_the_visit(
    browser: Browser, reset: bool
) -> None:
    process = browser.handle.browser_manager
    browser.task_manager.failure_count = 3
    browser.run(RestartCommand(), reset=reset)
    statuses = [row["command_status"] for row in browser.crawl_history()]
    assert statuses == ["ok"] * 5
    browser.sock.finalize_visit_id.assert_not_called()
    browser.restarts.assert_called_once_with(clear_profile=reset)
    assert browser.handle.browser_manager is not process
    assert browser.task_manager.failure_count == 0

    browser.run()
    browser.restarts.assert_called_once()


@pytest.mark.parametrize("left", [True, False])
@pytest.mark.parametrize(
    "command", [CloseWindowsCommand(sleep=0), EndServiceWorkersCommand(timeout=0)]
)
def test_what_is_left_of_a_visit_asks_for_a_restart(
    command: BaseCommand, left: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(browser_commands, "wait_until_settled", Mock(return_value=[]))
    webdriver = MagicMock(
        current_window_handle="own", window_handles=["own", "left"] if left else ["own"]
    )
    webdriver.execute_script.return_value = ["https://a.test"] if left else []
    command = copy.copy(command)
    command.set_visit_browser_id(VisitId(7), BrowserId(1))
    command.execute(webdriver, MagicMock(browser_id=1), MagicMock(), MagicMock())
    assert command.restart_browser is left
    still_open = (command._event_data or {}).get("still_open", {})
    workers = isinstance(command, EndServiceWorkersCommand) and left
    assert still_open.get("service_workers") == (
        ["https://a.test"] if workers else None
    )


class FakeDumpCommand(DumpProfileCommand):
    def __init__(self, error: Optional[Type[Exception]]) -> None:
        super().__init__(Path("profile.tar"), close_webdriver=True)
        self.error = error

    def execute(self, *_: Any) -> None:
        if self.error:
            raise self.error("the message")


@pytest.mark.parametrize("over_memory_limit", [True, False])
def test_dump_that_quits_firefox_runs_after_the_visit(
    browser: Browser, over_memory_limit: bool
) -> None:
    rows_when_confirmed = []

    def confirm_visit(*_: int) -> VisitReport:
        rows_when_confirmed.append(browser.crawl_history()[-1]["command"])
        return VisitReport(VisitState.SAVED)

    def exceed_limit(_: str, __: VisitId, row: Dict[str, Any]) -> None:
        if over_memory_limit and row.get("command") == "FinalizeCommand":
            browser.handle.require_restart("memory")

    browser.sock.confirm_visit = confirm_visit
    browser.sock.store_record.side_effect = exceed_limit
    browser.task_manager.failure_count = 3
    browser.run(FakeDumpCommand(None))
    rows = [(row["command"], row["command_status"]) for row in browser.crawl_history()]
    assert rows == [
        ("InitializeCommand", "ok"),
        ("CloseWindowsCommand", "ok"),
        ("EndServiceWorkersCommand", "ok"),
        ("FinalizeCommand", "ok"),
        ("FakeDumpCommand", "ok"),
    ]
    assert rows_when_confirmed == ["FinalizeCommand"]
    browser.sock.finalize_visit_id.assert_not_called()
    browser.restarts.assert_called_once_with(clear_profile=False)
    assert browser.task_manager.failure_count == 0


def test_failed_dump_does_not_fail_the_visit(browser: Browser) -> None:
    browser.task_manager.failure_limit = 1
    browser.run(FakeDumpCommand(ValueError))
    assert browser.crawl_history()[-1]["command_status"] == "error"
    browser.sock.finalize_visit_id.assert_not_called()
    browser.restarts.assert_called_once_with(clear_profile=False)
    assert browser.failure_type() is None

    browser.run(FakeDumpCommand(ValueError))
    browser.sock.finalize_visit_id.assert_not_called()
    assert browser.failure_type() == "ExceedCommandFailureLimit"


def test_visit_with_lost_records_fails_without_a_restart(browser: Browser) -> None:
    process = browser.handle.browser_manager
    browser.sock.confirm_visit.return_value = VisitReport(VisitState.LOST)
    browser.run(FakeDumpCommand(None))
    assert browser.crawl_history()[-1]["command"] == "FinalizeCommand"
    assert browser.task_manager.failure_count == 1
    browser.sock.finalize_visit_id.assert_not_called()
    assert browser.handle.browser_manager is process

    browser.sock.confirm_visit.return_value = VisitReport(VisitState.SAVED)
    browser.run()
    browser.restarts.assert_not_called()
    assert browser.task_manager.failure_count == 0


@pytest.mark.parametrize(
    "state", [VisitState.DISCONNECTED, VisitState.SILENT, VisitState.UNKNOWN]
)
def test_unconfirmed_visit_fails_with_a_restart(
    browser: Browser, state: VisitState
) -> None:
    browser.sock.confirm_visit.return_value = VisitReport(state)
    browser.run()
    browser.sock.finalize_visit_id.assert_called_once_with(success=False, visit_id=7)
    browser.restarts.assert_called_once_with(clear_profile=False)
    assert browser.task_manager.failure_count == 1


@pytest.mark.parametrize("method", ["store_record", "confirm_visit"])
def test_dead_storage_is_one_error(
    browser: Browser, caplog: pytest.LogCaptureFixture, method: str
) -> None:
    getattr(browser.sock, method).side_effect = StorageConnectionError
    browser.run()
    waiting, recovering = Mock(browser_id=2), Mock(browser_id=3)
    waiting.execute_command_sequence.side_effect = StorageConnectionError
    recovering.execute_command_sequence.side_effect = ValueError
    recovering.finalize_failed_visit.side_effect = StorageConnectionError
    sequence = CommandSequence("https://example.com")
    for other in (waiting, recovering):
        browser.task_manager._run_command_sequence(other, sequence, VisitId(8))
        other.restart_browser_manager.assert_not_called()
    critical = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(critical) == 1
    browser.restarts.assert_not_called()
    assert browser.task_manager.failure_count == 0
    browser.task_manager._shutdown_manager = Mock()  # type: ignore[method-assign]
    with pytest.raises(CommandExecutionError, match="storage controller is gone"):
        browser.task_manager._check_failure_status()


def test_closing_crawl_still_finalizes_a_failed_visit(browser: Browser) -> None:
    def close(**_: Any) -> None:
        browser.task_manager.closing = True

    browser.sock.finalize_visit_id.side_effect = close
    browser.run(RaiseCommand(ValueError))
    browser.sock.finalize_visit_id.assert_called_once_with(success=False, visit_id=7)
    browser.restarts.assert_not_called()


def test_browser_works_without_a_task_manager(browser: Browser) -> None:
    handle, finalize = browser.handle, browser.sock.finalize_visit_id
    failing = CommandSequence("https://example.com")
    failing.append_command(RaiseCommand(ValueError), timeout=10)
    outcome = handle.execute_command_sequence(failing, VisitId(1))
    assert (outcome.completed, outcome.failed_status) == (False, "error")
    assert outcome.error == browser.crawl_history()[-1]["error"]
    assert handle.restart_if_required()
    finalize.assert_called_once_with(success=False, visit_id=1)
    browser.restarts.assert_called_once_with(clear_profile=False)

    sequence = CommandSequence("https://example.com")
    outcome = handle.execute_command_sequence(sequence, VisitId(2))
    assert outcome == CommandSequenceOutcome(completed=True)
    assert handle.restart_if_required()
    finalize.assert_called_once()
    browser.restarts.assert_called_once()


@pytest.mark.parametrize("fails", ["row", "status"])
def test_browser_restarts_after_an_exception(browser: Browser, fails: str) -> None:
    handle, finalize = browser.handle, browser.sock.finalize_visit_id
    assert handle.status_queue is not None
    failing = CommandSequence("https://example.com")
    if fails == "row":
        failing.append_command(UnstorableCommand(ValueError), timeout=10)
    else:
        handle.status_queue.put(("UNKNOWN",))
    with pytest.raises((TypeError, ValueError)):
        handle.execute_command_sequence(failing, VisitId(1))
    assert handle.restart_if_required()
    finalize.assert_called_once_with(success=False, visit_id=1)
    browser.restarts.assert_called_once_with(clear_profile=False)

    sequence = CommandSequence("https://example.com")
    assert handle.execute_command_sequence(sequence, VisitId(2)).completed


def test_failed_browser_has_to_be_restarted_first(
    browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    handle, finalize = browser.handle, browser.sock.finalize_visit_id
    failing = CommandSequence("https://example.com")
    failing.append_command(RaiseCommand(ValueError), timeout=10)
    handle.execute_command_sequence(failing, VisitId(1))
    rows = browser.sock.store_record.call_count

    sequence = CommandSequence("https://example.com")

    def assert_refused() -> None:
        with pytest.raises(RuntimeError, match="restart_if_required"):
            handle.execute_command_sequence(sequence, VisitId(2))

    assert_refused()
    handle.drain()
    assert_refused()
    with monkeypatch.context() as patch:
        patch.setattr(handle, "launch_browser_manager", Mock(return_value=False))
        assert not handle.restart_if_required()
    assert_refused()
    assert browser.sock.store_record.call_count == rows
    assert handle.restart_if_required()
    finalize.assert_called_once_with(success=False, visit_id=1)
    assert handle.execute_command_sequence(sequence, VisitId(2)).completed


def test_own_finalize_command_completes_the_visit(browser: Browser) -> None:
    sequence = OwnCommandSequence("https://example.com")
    browser.task_manager._start_thread(browser.handle, sequence).join(30)
    assert browser.crawl_history()[-1]["command"] == "OwnFinalizeCommand"
    browser.sock.finalize_visit_id.assert_not_called()
    browser.restarts.assert_not_called()


def test_exit_in_the_command_thread_counts_as_a_failure(browser: Browser) -> None:
    browser.sock.store_record.side_effect = [None, SystemExit]
    browser.run()
    browser.sock.finalize_visit_id.assert_called_once_with(success=False, visit_id=7)
    browser.restarts.assert_called_once_with(clear_profile=False)
    assert browser.task_manager.failure_count == 1
    browser.sock.store_record.side_effect = None
    browser.run()
    assert browser.crawl_history()[-1]["command"] == "FinalizeCommand"


@pytest.mark.parametrize("state", VisitState)
def test_only_an_unconfirmed_visit_waits_for_late_records(
    browser: Browser, monkeypatch: pytest.MonkeyPatch, state: VisitState
) -> None:
    drained = Mock()
    monkeypatch.setattr("openwpm.browser_manager.time.sleep", drained)
    browser.sock.confirm_visit.return_value = VisitReport(state)
    browser.run()
    confirmed = state in (VisitState.SAVED, VisitState.LOST)
    assert drained.mock_calls == ([] if confirmed else [call(2)])


def test_interrupted_crawl_finishes_the_visit(
    browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = browser.task_manager
    manager._storage_closed = threading.Event()
    manager.logging_server = Mock()

    def interrupt(_: float) -> None:
        main_thread = threading.main_thread().ident
        assert main_thread is not None
        signal.pthread_kill(main_thread, signal.SIGINT)
        poll = threading.Event()
        for _attempt in range(1000):
            if manager.closing:
                break
            poll.wait(0.01)

    monkeypatch.setattr("openwpm.browser_manager.time.sleep", interrupt)
    command_sequence = CommandSequence("https://example.com", blocking=True)
    command_sequence.append_command(RaiseCommand(ValueError), timeout=10)
    with pytest.raises(KeyboardInterrupt):
        manager.execute_command_sequence(command_sequence)
    manager.close()
    assert browser.handle.ready()
    browser.sock.finalize_visit_id.assert_called_once_with(success=False, visit_id=7)
    browser.restarts.assert_not_called()


def wait_and_return(
    barrier: threading.Barrier, outcome: CommandSequenceOutcome, *_: Any
) -> CommandSequenceOutcome:
    barrier.wait(10)
    return outcome


@pytest.mark.parametrize("other_status", ["error", "critical"])
def test_two_browsers_fail_together(browser: Browser, other_status: str) -> None:
    manager = browser.task_manager
    manager.failure_limit = 1 if other_status == "error" else 0
    barrier = threading.Barrier(2)
    handles, threads = [], []
    for browser_id, status in enumerate(["error", other_status]):
        outcome = CommandSequenceOutcome(completed=False, failed_status=status)
        handle = Mock(browser_id=browser_id)
        handle.execute_command_sequence.side_effect = partial(
            wait_and_return, barrier, outcome
        )
        handles.append(handle)
        sequence = CommandSequence("https://example.com")
        threads.append(manager._start_thread(handle, sequence))
    for thread in threads:
        thread.join(10)

    drained = sum(handle.drain.call_count for handle in handles)
    if other_status == "error":
        assert (manager.failure_count, drained) == (2, 1), "only one is over the limit"
        assert browser.failure_type() == "ExceedCommandFailureLimit"
    else:
        assert (manager.failure_count, drained) == (1, 0)
        handles[1].finalize_failed_visit.assert_called_once_with(7)
        assert browser.failure_type() in (
            "ExceedCommandFailureLimit",
            "CriticalChildException",
        )


def test_log_names_the_step_that_hangs(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logging.getLogger("openwpm"), "propagate", True)
    webdriver = MagicMock(current_window_handle="a", window_handles=["a", "b"])
    webdriver.switch_to.new_window.side_effect = TimeoutError
    command = CloseWindowsCommand(sleep=0)
    command.set_visit_browser_id(VisitId(7), BrowserId(1))
    with caplog.at_level(logging.DEBUG, "openwpm"), pytest.raises(TimeoutError):
        command.execute(webdriver, MagicMock(browser_id=1), MagicMock(), MagicMock())
    assert "close window 2 of 2" in caplog.text
    assert caplog.messages[-1].endswith("open a new tab")


@pytest.mark.parametrize(
    "steps",
    [[0] * 9, [100] * 9, [-100] * 9, [2000] + [-100] * 28],
    ids=["hangs", "grows", "drains", "grows, then drains"],
)
def test_full_queue_must_get_shorter(
    browser: Browser, monkeypatch: pytest.MonkeyPatch, steps: List[int]
) -> None:
    """As it does not while a commit hangs, though storage goes on answering"""
    monkeypatch.setattr(task_manager, "STATUS_TIMEOUT", 3)
    start_length = task_manager.STORAGE_CONTROLLER_JOB_LIMIT + 700
    lengths = itertools.accumulate(steps, initial=start_length)

    clock = Mock(monotonic=Mock(side_effect=itertools.count()))
    monkeypatch.setattr(task_manager, "time", clock)

    storage = browser.task_manager.storage_controller_handle
    monkeypatch.setattr(storage, "get_most_recent_status", lengths.__next__)
    monkeypatch.setattr(storage, "get_status", lengths.__next__)
    start = Mock()
    monkeypatch.setattr(browser.task_manager, "_start_thread", start)
    sequence = CommandSequence("https://example.com")
    if steps[-1] < 0:
        browser.task_manager.execute_command_sequence(sequence)
        start.assert_called_once()
    else:
        with pytest.raises(RuntimeError, match="did not get shorter"):
            browser.task_manager.execute_command_sequence(sequence)


def test_failure_ends_the_wait_for_a_full_queue(
    browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    sequence = CommandSequence("https://example.com")
    storage = browser.task_manager.storage_controller_handle
    full = Mock(return_value=task_manager.STORAGE_CONTROLLER_JOB_LIMIT)
    monkeypatch.setattr(storage, "get_most_recent_status", full)
    monkeypatch.setattr(storage, "get_status", full)
    monkeypatch.setattr(browser.task_manager, "_shutdown_manager", Mock())
    monkeypatch.setattr(task_manager, "STATUS_TIMEOUT", 1)
    browser.task_manager.failure_status = {
        "ErrorType": "ExceedCommandFailureLimit",
        "CommandSequence": sequence,
    }
    with pytest.raises(CommandExecutionError):
        browser.task_manager.execute_command_sequence(sequence)


@pytest.mark.parametrize(
    "still_open",
    [
        [],
        ["window", "window", "beacon request"],
        ["window", "window", "beacon request", "content process"],
    ],
)
def test_visit_goes_on_without_pages_that_do_not_settle(
    still_open: List[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(logging.getLogger("openwpm"), "propagate", True)
    settle = Mock(return_value=still_open)
    monkeypatch.setattr(browser_commands, "wait_until_settled", settle)
    webdriver = MagicMock(current_window_handle="a", window_handles=["a"])
    webdriver.execute_script.return_value = []  # no service workers
    command = CloseWindowsCommand(sleep=5)
    command.set_visit_browser_id(VisitId(7), BrowserId(1))
    extension = MagicMock()
    with caplog.at_level(logging.INFO, "openwpm"):
        command.execute(webdriver, MagicMock(browser_id=1), MagicMock(), extension)
    settle.assert_called_once_with(extension, 7, 5)
    assert command.restart_browser == ("content process" in still_open)
    assert ("'window': 2, 'beacon request': 1" in caplog.text) == bool(still_open)


def test_service_workers_get_no_more_than_the_given_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(browser_commands, "wait_until_settled", Mock(return_value=[]))
    webdriver = MagicMock(current_window_handle="a", window_handles=["a"])
    webdriver.execute_script.return_value = ["https://a.test"]
    command = CloseWindowsCommand(sleep=0)
    command.set_visit_browser_id(VisitId(7), BrowserId(1))
    clock = Mock(monotonic=Mock(side_effect=itertools.count()))
    monkeypatch.setattr(browser_commands, "time", clock)
    command.execute(webdriver, MagicMock(browser_id=1), MagicMock(), MagicMock())
    clock.sleep.assert_not_called()


def test_later_answer_does_not_undo_the_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The extension misses the first answer, and a window opens meanwhile."""
    windows = ["a"]

    def miss_answer(*_: Any) -> List[str]:
        if settle.call_count > 1:
            return []
        windows.append("b")
        raise TimeoutError

    settle = Mock(side_effect=miss_answer)
    monkeypatch.setattr(browser_commands, "wait_until_settled", settle)
    webdriver = MagicMock(
        current_url="about:blank", current_window_handle="a", window_handles=windows
    )
    webdriver.close.side_effect = windows.pop
    webdriver.execute_script.return_value = []  # no service workers
    command = CloseWindowsCommand(sleep=7)
    command.set_visit_browser_id(VisitId(7), BrowserId(1))
    clock = Mock(monotonic=Mock(side_effect=itertools.count()))
    monkeypatch.setattr(browser_commands, "time", clock)
    command.execute(webdriver, MagicMock(browser_id=1), MagicMock(), MagicMock())
    assert (settle.call_count, windows) == (2, ["a"])
    assert command.restart_browser
    # One tick each, the missed answer included
    assert command._event_data and command._event_data["settle_ms"] == 2000


def test_missed_answer_drops_what_an_earlier_wait_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settle = Mock(side_effect=[["window"], TimeoutError])
    monkeypatch.setattr(browser_commands, "wait_until_settled", settle)
    command = CloseWindowsCommand(sleep=7)
    command.set_visit_browser_id(VisitId(7), BrowserId(1))
    for _ in range(2):
        browser_commands._settle(command, BrowserParamsInternal(), MagicMock(), 5)
    assert command._event_data and command._event_data["still_open"] == {"close": {}}


@pytest.mark.parametrize(
    "sleep, workers, waits, restarts",
    [(0, [], 1, False), (7, [], 1, True), (7, ["https://a.test"], 2, True)],
)
def test_process_left_by_a_page_restarts_the_browser(
    sleep: int,
    workers: List[str],
    waits: int,
    restarts: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not after a short wait, in which it has no time to end"""
    clock = Mock(monotonic=Mock(side_effect=itertools.count()))
    monkeypatch.setattr(browser_commands, "time", clock)
    settle = Mock(return_value=["content process"])
    monkeypatch.setattr(browser_commands, "wait_until_settled", settle)
    webdriver = MagicMock(current_window_handle="a", window_handles=["a"])
    webdriver.execute_script.return_value = workers
    command = CloseWindowsCommand(sleep=sleep)
    command.set_visit_browser_id(VisitId(7), BrowserId(1))
    command.execute(webdriver, MagicMock(browser_id=1), MagicMock(), MagicMock())
    assert settle.call_count == waits
    assert command.restart_browser == restarts


@pytest.mark.parametrize("fission", [True, False])
def test_unseen_service_workers_get_time_for_their_last_records(
    fission: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    settle = Mock(return_value=[])
    monkeypatch.setattr(browser_commands, "wait_until_settled", settle)
    webdriver = MagicMock()
    webdriver.execute_script.return_value = []
    params = MagicMock(browser_id=1, prefs={"fission.autostart": fission})
    command = EndServiceWorkersCommand(timeout=65)
    command.set_visit_browser_id(VisitId(7), BrowserId(1))
    command.execute(webdriver, params, MagicMock(), MagicMock())
    assert settle.called != fission


def test_log_names_the_service_worker_that_hangs(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logging.getLogger("openwpm"), "propagate", True)
    webdriver = MagicMock()
    workers = ["https://a.test"]
    webdriver.execute_script.side_effect = [workers, workers, TimeoutError]
    command = EndServiceWorkersCommand(timeout=1)
    command.set_visit_browser_id(VisitId(7), BrowserId(1))
    with caplog.at_level(logging.DEBUG, "openwpm"), pytest.raises(TimeoutError):
        command.execute(webdriver, MagicMock(browser_id=1), MagicMock(), MagicMock())
    assert caplog.messages[-1].endswith(
        "wait for service workers of ['https://a.test']"
    )


@pytest.mark.parametrize(
    "before, after", [([], []), (["a"], []), (["a"], ["a"]), ([], ["a"])]
)
def test_last_records_of_service_workers_come_before_finalize(
    before: List[str], after: List[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also of one that exits before it can be seen to still run"""
    calls = Mock()
    calls.execute_script.side_effect = [before, after, []]
    calls.wait_until_settled.return_value = []
    monkeypatch.setattr(
        browser_commands, "wait_until_settled", calls.wait_until_settled
    )
    webdriver = MagicMock(execute_script=calls.execute_script)
    command = EndServiceWorkersCommand(timeout=65)
    command.set_visit_browser_id(VisitId(7), BrowserId(1))
    command.execute(webdriver, MagicMock(browser_id=1), MagicMock(), MagicMock())
    settled = [name for name, *_ in calls.mock_calls].count("wait_until_settled")
    assert settled == bool(before or after)
    assert not settled or calls.mock_calls[-1][0] == "wait_until_settled"


@pytest.mark.parametrize("workers", [[], ["https://a.test"]])
def test_log_names_only_service_workers_seen(
    workers: List[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(logging.getLogger("openwpm"), "propagate", True)
    clock = MagicMock(monotonic=Mock(side_effect=itertools.count(step=3)))
    monkeypatch.setattr(browser_commands, "time", clock)
    webdriver = MagicMock()
    webdriver.execute_script.side_effect = [workers, workers, []]
    monkeypatch.setattr(browser_commands, "wait_until_settled", Mock(return_value=[]))
    command = EndServiceWorkersCommand(timeout=65)
    command.set_visit_browser_id(VisitId(7), BrowserId(1))
    with caplog.at_level(logging.INFO, "openwpm"):
        command.execute(webdriver, MagicMock(browser_id=1), MagicMock(), MagicMock())
    assert ("Visit 7 waited" in caplog.text) == bool(workers)


def visit_events(browser: Browser) -> List[Dict[str, Any]]:
    return [
        call.args[2]
        for call in browser.sock.store_record.call_args_list
        if call.args[0] == "visit_events"
    ]


@pytest.mark.parametrize(
    "case, phase, detail",
    [
        ("good", None, None),
        ("command", "command", "RaiseCommand"),
        ("timeout", "command", "SleepCommand"),
        ("launch", "launch", "BrowserConfigError: the message"),
        ("no_launch", "launch", "BrowserCrashError: Failed to restart the browser"),
        ("storage", "storage", "SILENT"),
        ("thread", "task_manager", "TypeError: "),
    ],
)
def test_one_event_per_visit(
    browser: Browser,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    phase: Optional[str],
    detail: Optional[str],
) -> None:
    command_sequence = CommandSequence("https://example.com")
    if case == "command":
        command_sequence.append_command(RaiseCommand(ValueError), timeout=10)
    elif case == "timeout":
        command_sequence.append_command(SleepCommand(), timeout=0)
    elif case == "launch":
        browser.handle.require_restart("memory")
        browser.handle.is_fresh = False
        browser.deploy_error.set()
    elif case == "no_launch":
        browser.handle.require_restart("memory")
        browser.handle.is_fresh = False
        failing = Mock(return_value=False)
        monkeypatch.setattr(browser.handle, "launch_browser_manager", failing)
    elif case == "storage":
        browser.sock.confirm_visit.return_value = VisitReport(VisitState.SILENT)
    elif case == "thread":
        command_sequence.append_command(UnstorableCommand(ValueError), timeout=10)
    browser.task_manager._start_thread(browser.handle, command_sequence).join(30)

    (event,) = visit_events(browser)
    assert (event["visit_id"], event["browser_id"]) == (7, 1)
    assert event["failure_phase"] == phase
    assert (detail or "") in (event["failure_detail"] or "")
    assert event["started_at"].endswith("Z")
    assert (event["confirm_ms"] is None) == (case not in ("good", "storage"))
    drained = case in ("command", "timeout", "storage")  # The others skip drain()
    assert (event["drain_ms"] is not None) == drained
    assert event["duration_ms"] >= 0


def test_event_is_logged_if_storage_is_gone(
    browser: Browser, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logging.getLogger("openwpm"), "propagate", True)
    browser.sock.store_record.side_effect = StorageConnectionError
    browser.run()
    assert '"failure_phase": "task_manager"' in caplog.text


def test_event_is_logged_if_storage_only_stops_answering(
    browser: Browser, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logging.getLogger("openwpm"), "propagate", True)
    browser.sock.confirm_visit.side_effect = StorageConnectionError
    browser.run()
    assert "Visit event may be lost" in caplog.text


def test_forced_close_does_not_report_a_lost_event(
    browser: Browser, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logging.getLogger("openwpm"), "propagate", True)
    browser.handle.visit_event = VisitEvent(VisitId(7), BrowserId(1))
    browser.handle.shutdown_browser(during_init=True, force=True)
    browser.sock.store_record.side_effect = StorageConnectionError
    browser.handle.send_visit_event()
    browser.sock.store_record.assert_called_once()
    assert "may be lost" not in caplog.text


class CommandAfterFinalize(CommandSequence):
    def get_commands_with_timeout(self) -> List[Tuple[BaseCommand, int]]:
        commands = super().get_commands_with_timeout()
        return [*commands, (RaiseCommand(ValueError), 10)]


@pytest.mark.parametrize(
    "case, success",
    [
        ("good", True),
        ("command_after_finalize", True),
        ("restart_raises_after", True),
        ("restart_fails_after", True),
        ("command", False),
        ("timeout", False),
        ("critical", False),
        ("thread", False),
        ("memory", False),
        ("launch", False),
        ("launch_raises", False),
        ("lost_record", False),
        ("disconnected", False),
    ],
)
def test_no_failure_phase_exactly_if_the_callback_gets_true(  # noqa: C901
    browser: Browser,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: str,
    success: bool,
) -> None:
    handle = browser.handle
    db = tmp_path / "crawl.sqlite"
    storage = StorageControllerHandle(SQLiteStorageProvider(db), None)
    storage.launch()
    address = storage.listener_address
    assert address is not None

    def finalize(command: FinalizeCommand, *_: Any) -> None:
        """The extension, in the BrowserManager process"""
        if case == "disconnected":
            return
        extension = DataSocket(address, "Extension")
        assert command.visit_id is not None
        if case == "lost_record":
            extension.store_record(TableName("no_table"), command.visit_id, {})
        extension.finalize_visit_id(command.visit_id, success=True)
        extension.close()

    monkeypatch.setattr(FinalizeCommand, "execute", finalize)
    handle.kill_browser_manager()  # The new process has to inherit the patch
    assert handle.launch_browser_manager()
    handle.sock = sock = DataSocket(address, "BrowserManagerHandle-1")

    sequence_type = CommandSequence
    if case == "command_after_finalize":
        sequence_type = CommandAfterFinalize
    command_sequence = sequence_type(
        "https://example.com", reset=case.startswith("restart")
    )
    if case == "command":
        command_sequence.append_command(RaiseCommand(ValueError), timeout=10)
    elif case == "timeout":
        command_sequence.append_command(SleepCommand(), timeout=0)
    elif case == "critical":
        command_sequence.append_command(
            RaiseCommand(TwoArgumentConfigError), timeout=10
        )
    elif case == "thread":
        command_sequence.append_command(UnstorableCommand(ValueError), timeout=10)
    elif case == "memory":
        store_record = sock.store_record

        def exceed_limit(table: TableName, *args: Any) -> None:
            if table == "crawl_history":
                handle.require_restart("memory")
            store_record(table, *args)

        monkeypatch.setattr(sock, "store_record", exceed_limit)
    elif case.startswith("launch"):
        handle.require_restart("memory")
        handle.is_fresh = False
    if case in ("launch_raises", "restart_raises_after"):
        browser.deploy_error.set()
    elif case in ("launch", "restart_fails_after"):
        monkeypatch.setattr(handle, "launch_browser_manager", Mock(return_value=False))
    browser.task_manager._start_thread(handle, command_sequence).join(60)

    handle.kill_browser_manager()  # A restarted one has inherited the sockets
    sock.close()
    storage.shutdown()
    assert storage.get_new_completed_visits() == [(7, success)]
    with sqlite3.connect(db) as con:
        ((phase,),) = con.execute("SELECT failure_phase FROM visit_events")
    assert (phase is None) == success


def test_failing_event_changes_nothing(
    browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VisitEvent, "to_record", Mock(side_effect=SystemExit))
    process = browser.handle.browser_manager
    browser.run()
    assert not visit_events(browser)
    assert browser.task_manager.failure_count == 0
    assert browser.failure_type() is None
    assert browser.handle.browser_manager is process


@pytest.mark.parametrize(
    "case, restarts",
    [
        ("command", [("after", "command_failed", True)]),
        ("asked", [("after", "command_asked", True)]),
        ("reset", [("after", "reset", True)]),
        ("unconfirmed", [("after", "unconfirmed", True)]),
        ("thread", [("after", "thread_error", True)]),
        ("profile_size", [("after", "profile_size", True)]),
        ("idle", [("before", "memory", True)]),
        ("launch", [("before", "memory", False), ("after", "memory", False)]),
    ],
)
def test_event_names_the_restarts(
    browser: Browser,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    restarts: List[Tuple[str, str, bool]],
) -> None:
    commands: List[BaseCommand] = []
    if case == "command":
        commands = [RaiseCommand(ValueError)]
    elif case == "asked":
        commands = [RestartCommand()]
    elif case == "unconfirmed":
        browser.sock.confirm_visit.return_value = VisitReport(VisitState.SILENT)
    elif case == "thread":
        commands = [UnstorableCommand(ValueError)]
    elif case == "profile_size":
        browser.handle.browser_params.maximum_profile_size = 1
        monkeypatch.setattr(
            "openwpm.browser_manager.profile_size_exceeds_max_size",
            Mock(return_value=True),
        )
    elif case in ("idle", "launch"):
        browser.handle.require_restart("memory")
        browser.handle.is_fresh = False
        if case == "launch":
            browser.deploy_error.set()
    browser.run(*commands, reset=case == "reset")

    (event,) = visit_events(browser)
    logged = json.loads(event["restarts"])
    assert [(r["when"], r["reason"], r["ok"]) for r in logged] == restarts
    assert all(r["ms"] >= 0 and r["attempts"] >= 1 for r in logged)


@pytest.mark.parametrize("failed", [False, True])
def test_event_holds_the_report_of_storage(browser: Browser, failed: bool) -> None:
    report = VisitReport(
        VisitState.LOST, {"javascript": 3}, 1, 4, ["file"], 5, ["onCompleted"]
    )
    browser.sock.confirm_visit.return_value = report
    browser.run(*[RaiseCommand(ValueError)] if failed else [])

    asked = browser.sock.confirm_visit
    asked.assert_called_once_with(7, 1, *[visit_event.REPORT_TIMEOUT] if failed else [])
    (event,) = visit_events(browser)
    assert json.loads(event["records"]) == {"javascript": 3}
    assert (event["files"], event["file_bytes"]) == (1, 4)
    assert json.loads(event["lost"]) == ["file"]
    assert event["storage_finalize_ms"] == 5
    assert json.loads(event["unfinished_handlers"]) == ["onCompleted"]
    assert (event["confirm_ms"] is None) == failed


@pytest.mark.parametrize("second", [VisitState.LOST, VisitState.UNKNOWN])
@pytest.mark.parametrize("first", [VisitState.SILENT, VisitState.DISCONNECTED])
def test_storage_is_asked_again_after_an_early_answer(
    browser: Browser, first: VisitState, second: VisitState
) -> None:
    later = VisitReport(second)
    if second is VisitState.LOST:
        later = VisitReport(second, {}, 0, 0, ["record:javascript"], 2)
    browser.sock.confirm_visit.side_effect = [
        VisitReport(first, {}, 0, 0, ["file"]),
        later,
    ]
    browser.run()

    (event,) = visit_events(browser)
    lost = "record:javascript" if second is VisitState.LOST else "file"
    assert json.loads(event["lost"]) == [lost]


def test_event_does_not_wait_for_a_stuck_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(visit_event, "REPORT_TIMEOUT", 0.1)
    with socket.create_server(("127.0.0.1", 0)) as server:  # Never answers
        sock = DataSocket(server.getsockname(), "BrowserManagerHandle-1")
        store_record = Mock(wraps=sock.store_record)
        monkeypatch.setattr(sock, "store_record", store_record)
        event = VisitEvent(VisitId(7), BrowserId(1))
        event.finalized_as_failed()
        event.send(sock, closed_on_purpose=False)
        store_record.assert_called_once()
        sock.socket.close()


class ReportThenFail(RaiseCommand):
    def execute(self, *args: Any) -> None:
        self._event_data = {"settle_ms": 10_000}
        super().execute(*args)


@pytest.mark.parametrize("still_open", [[], ["window", "request", "request"]])
def test_event_holds_what_the_commands_saw(
    browser: Browser, monkeypatch: pytest.MonkeyPatch, still_open: List[str]
) -> None:
    monkeypatch.setattr(
        browser_commands, "wait_until_settled", Mock(return_value=still_open)
    )
    browser.handle.kill_browser_manager()  # The new process has to inherit the patch
    assert browser.handle.launch_browser_manager()
    browser.run(ReportThenFail(InstrumentBlockedError))

    (event,) = visit_events(browser)
    assert event["settle_ms"] >= 10_000, "of a failed and of a closing command"
    expected = {"close": {"window": 1, "request": 2}} if still_open else None
    assert json.loads(event["still_open"] or "null") == expected
    arguments = [json.loads(row["arguments"]) for row in browser.crawl_history()]
    assert sum("_event_data" in a for a in arguments) == 0


@pytest.mark.parametrize(
    "data, sent",
    [
        (None, None),
        ({"settle_ms": 5, "own": 1}, {"settle_ms": 5}),
        ({"still_open": "x"}, None),
        ({"settle_ms": "soon"}, None),
        ({"still_open": {"close": object()}}, None),
    ],
)
def test_wrong_event_data_is_dropped(data: Any, sent: Any) -> None:
    command = RaiseCommand(ValueError)
    command._event_data = data
    assert _command_data(command) == sent
