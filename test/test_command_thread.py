import json
import os
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Generator, List, Tuple, Type
from unittest.mock import MagicMock, Mock

import pytest
from multiprocess import Queue
from selenium.common.exceptions import WebDriverException
from selenium.webdriver import Firefox

from openwpm.browser_manager import BrowserManager, BrowserManagerHandle
from openwpm.command_sequence import CommandSequence
from openwpm.commands.types import BaseCommand
from openwpm.config import BrowserParamsInternal, ManagerParamsInternal
from openwpm.errors import BrowserConfigError, InstrumentBlockedError
from openwpm.socket_interface import ClientSocket
from openwpm.task_manager import TaskManager
from openwpm.types import BrowserId, VisitId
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


class Browser:
    """A BrowserManagerHandle whose real BrowserManager process has no Firefox"""

    def __init__(self, profile_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.profile_dir = profile_dir
        self.deploy_error = threading.Event()
        monkeypatch.setattr(
            "openwpm.browser_manager.deploy_firefox.deploy_firefox", self.deploy
        )
        monkeypatch.setattr(BrowserManager, "_start_extension", Mock())
        monkeypatch.setattr("openwpm.browser_manager.time.sleep", Mock())
        self.sock = Mock()
        self.handle = BrowserManagerHandle(
            ManagerParamsInternal(),
            BrowserParamsInternal(browser_id=BrowserId(1)),
            self.sock,
        )
        # A graceful close waits 30 s for an answer when the process is dead
        monkeypatch.setattr(
            self.handle, "close_browser_manager", self.handle.kill_browser_manager
        )
        self.task_manager = Mock(
            closing=False,
            failure_count=0,
            failure_limit=5,
            failure_status=None,
            threadlock=threading.Lock(),
        )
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
        return MagicMock(), profile, None

    def run(self, *commands: BaseCommand, reset: bool = False) -> None:
        command_sequence = CommandSequence("https://example.com", reset=reset)
        for command in commands:
            command_sequence.append_command(command, timeout=10)
        manager = self.task_manager
        manager.storage_controller_handle.get_next_visit_id.return_value = VisitId(7)
        TaskManager._start_thread(manager, self.handle, command_sequence).join(30)
        assert self.handle.ready()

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


def test_critical_error_reaches_the_user(browser: Browser) -> None:
    browser.run(RaiseCommand(TwoArgumentConfigError))
    assert browser.crawl_history()[-1]["command_status"] == "critical"
    with pytest.raises(BrowserConfigError, match="the message"):
        TaskManager._check_failure_status(browser.task_manager)


def test_blocked_instrument_does_not_restart_the_browser(browser: Browser) -> None:
    process = browser.handle.browser_manager
    browser.run(RaiseCommand(InstrumentBlockedError))
    blocked, finalize = browser.crawl_history()[-2:]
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
    status = failing_thread.task_manager.failure_status
    assert status["ErrorType"] == "ExceedLaunchFailureLimit"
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


def test_memory_limit_does_not_fail_a_finished_visit(browser: Browser) -> None:
    process = browser.handle.browser_manager
    store_record = browser.sock.store_record

    def exceed_limit(table: str, _: VisitId, row: Dict[str, Any]) -> None:
        if row.get("command") == "FinalizeCommand":
            browser.handle.restart_required = True

    store_record.side_effect = exceed_limit
    browser.run()
    browser.sock.finalize_visit_id.assert_not_called()
    assert browser.handle.browser_manager is not process


def test_crawl_stops_after_too_many_unexpected_errors(failing_thread: Browser) -> None:
    failing_thread.task_manager.failure_limit = 0
    failing_thread.run()
    status = failing_thread.task_manager.failure_status
    assert status["ErrorType"] == "ExceedCommandFailureLimit"


def test_repeated_unexpected_errors_stop_the_crawl(failing_thread: Browser) -> None:
    failing_thread.task_manager.failure_limit = 1
    failing_thread.run()
    assert failing_thread.task_manager.failure_count == 1
    failing_thread.run()
    status = failing_thread.task_manager.failure_status
    assert status["ErrorType"] == "ExceedCommandFailureLimit"


def test_success_resets_the_failure_count(browser: Browser) -> None:
    browser.task_manager.failure_count = 3
    browser.run()
    assert browser.task_manager.failure_count == 0
