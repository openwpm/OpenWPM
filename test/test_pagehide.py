"""Records and beacons from pagehide handlers whose process shuts down."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Generator, List, Set, Tuple
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from selenium.common.exceptions import NoSuchWindowException, WebDriverException
from selenium.webdriver import Firefox
from selenium.webdriver.support.expected_conditions import title_is
from selenium.webdriver.support.ui import WebDriverWait

from openwpm.command_sequence import CommandSequence
from openwpm.commands import browser_commands
from openwpm.commands.types import BaseCommand
from openwpm.utilities import db_utils

from .conftest import FullConfig, TaskManagerCreator
from .utilities import ServerUrls


class WaitForReturnCommand(BaseCommand):
    def execute(self, webdriver, browser_params, manager_params, extension_socket):
        WebDriverWait(webdriver, 10).until(title_is("returned"))


class OpenTabsCommand(BaseCommand):
    """Opens tabs on sites of their own; GetCommand would close those of the page."""

    def __init__(self, urls: List[str]) -> None:
        self.urls = urls

    def execute(self, webdriver, browser_params, manager_params, extension_socket):
        main_window = webdriver.current_window_handle
        for url in self.urls:
            webdriver.switch_to.new_window("tab")
            webdriver.get(url)
        webdriver.switch_to.window(main_window)


class ExpectOneWindowCommand(BaseCommand):
    def execute(self, webdriver, browser_params, manager_params, extension_socket):
        assert len(webdriver.window_handles) == 1


def _fail_to_close(webdriver: Firefox, _log_step: Callable[[str], None]) -> None:
    # Firefox would do this itself a moment later.
    with webdriver.context(webdriver.CONTEXT_CHROME):
        webdriver.execute_script("Services.prefs.savePrefFile(null);")
    raise WebDriverException("closing failed")


class FailWhileClosingCommand(BaseCommand):
    def execute(self, webdriver, browser_params, manager_params, extension_socket):
        command = browser_commands.CloseWindowsCommand(sleep=0)
        command.set_visit_browser_id(self.visit_id, self.browser_id)
        with patch.object(browser_commands, "tab_restart_browser", _fail_to_close):
            command.execute(webdriver, browser_params, manager_params, extension_socket)


def _statuses(db: Path) -> Set[str]:
    query = "SELECT DISTINCT command_status FROM crawl_history"
    return {status for status, in db_utils.query_db(db, query, as_tuple=True)}


@pytest.fixture(params=["js_instrument", "stealth_js_instrument"])
def params(request: pytest.FixtureRequest, default_params: FullConfig) -> FullConfig:
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    setattr(browser_params[0], request.param, True)
    browser_params[0].http_instrument = True
    return manager_params, browser_params[:1]


def _query_strings(db: Path, query: str) -> List[Tuple[str, ...]]:
    rows = db_utils.query_db(db, query, as_tuple=True)
    return sorted(tuple(url.partition("?")[2] for url in row) for row in rows)


def _cookie_reads(db: Path) -> List[Tuple[str, ...]]:
    """The visit and the document of each record, by their query strings."""
    return _query_strings(
        db,
        "SELECT site_url, document_url FROM javascript JOIN site_visits"
        " USING (visit_id) WHERE symbol = 'window.document.cookie'",
    )


def _beacons(db: Path) -> List[Tuple[str, ...]]:
    return _query_strings(
        db,
        "SELECT site_url, url FROM http_responses JOIN site_visits"
        " USING (visit_id) WHERE url LIKE '%/pagehide_beacon?%'",
    )


def test_next_visit(
    params: FullConfig, task_manager_creator: TaskManagerCreator, server: ServerUrls
) -> None:
    manager, db = task_manager_creator(params)
    with manager:
        for i in range(2):
            cs = CommandSequence(
                f"http://pagehide{i}.localhost:{server.port}"
                f"/test_pages/pagehide_handler.html?{i}"
            )
            cs.get()
            manager.execute_command_sequence(cs)
    assert _cookie_reads(db) == [("0", "0"), ("1", "1")]
    assert _beacons(db) == [("0", "0"), ("1", "1")]


def test_endless_handlers(
    params: FullConfig, task_manager_creator: TaskManagerCreator, server: ServerUrls
) -> None:
    """Handlers in several windows are ended one by one without failing the visit."""
    urls = [
        f"http://pagehide{i}.localhost:{server.port}"
        f"/test_pages/pagehide_handler.html?endless{i}"
        for i in range(6)
    ]
    manager, db = task_manager_creator(params)
    with manager:
        cs = CommandSequence(urls[0])
        cs.get()
        cs.append_command(OpenTabsCommand(urls[1:]), timeout=60)
        manager.execute_command_sequence(cs)
    expected = [("endless0", f"endless{i}") for i in range(6)]
    assert _cookie_reads(db) == expected
    assert _beacons(db) == expected
    assert db_utils.query_db(
        db,
        "SELECT command_status FROM crawl_history WHERE command = 'CloseWindowsCommand'",
        as_tuple=True,
    ) == [("ok",)]


def test_return_during_visit(
    params: FullConfig, task_manager_creator: TaskManagerCreator, server: ServerUrls
) -> None:
    """The delay is off during a visit, also after a visit that failed with it on."""
    manager, db = task_manager_creator(params)
    with manager:
        for fail in (False, True, False):
            cs = CommandSequence(
                f"http://pagehide.localhost:{server.port}"
                "/test_pages/pagehide_return.html"
            )
            cs.get(timeout=30)
            cs.append_command(WaitForReturnCommand(), timeout=20)
            if fail:
                cs.append_command(FailWhileClosingCommand(), timeout=20)
            manager.execute_command_sequence(cs)
    assert (
        db_utils.query_db(
            db,
            "SELECT command_status FROM crawl_history"
            " WHERE command = 'WaitForReturnCommand'",
            as_tuple=True,
        )
        == [("ok",)] * 3
    )
    [(error,)] = db_utils.query_db(
        db,
        "SELECT error FROM crawl_history WHERE command = 'FailWhileClosingCommand'",
        as_tuple=True,
    )
    assert "closing failed" in error


class SlowHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        threading.Event().wait(0.5)
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        if self.path == "/late":
            self.wfile.write(b"<script>document.cookie; fetch('/fetched')</script>")


@pytest.fixture
def slow_server() -> Generator[str, None, None]:
    with ThreadingHTTPServer(("localhost", 0), SlowHandler) as httpd:
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        yield f"http://localhost:{httpd.server_port}"
        httpd.shutdown()


def test_window_opened_while_closing(
    params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
    slow_server: str,
) -> None:
    """It has time for its records and is closed before the next visit."""
    late = f"{slow_server}/late"
    manager, db = task_manager_creator(params)
    with manager:
        manager.get(f"{server.base}/pagehide_open.html?{late}")
        cs = CommandSequence(f"{server.base}/simple_a.html")
        cs.append_command(ExpectOneWindowCommand())
        manager.execute_command_sequence(cs)
    assert _statuses(db) == {"ok"}
    for query in (
        f"javascript USING (visit_id) WHERE document_url = '{late}'",
        f"http_requests USING (visit_id) WHERE url = '{slow_server}/fetched'",
    ):
        rows = db_utils.query_db(
            db, f"SELECT DISTINCT site_url FROM site_visits JOIN {query}", as_tuple=True
        )
        assert rows == [(f"{server.base}/pagehide_open.html?{late}",)]


def test_page_prints_itself(
    params: FullConfig, task_manager_creator: TaskManagerCreator, server: ServerUrls
) -> None:
    """The print preview does not keep the page open, nor hide it from a popup."""
    manager, db = task_manager_creator(params)
    with manager:
        for page in ("print.html", "print.html?popup"):
            manager.get(f"{server.base}/{page}", sleep=1)
        cs = CommandSequence(f"{server.base}/simple_a.html")
        cs.append_command(ExpectOneWindowCommand())
        manager.execute_command_sequence(cs)
    assert _statuses(db) == {"ok"}
    assert "Pages keep opening windows" not in params[0].log_path.read_text()


def test_late_window_closes_itself(
    params: FullConfig, task_manager_creator: TaskManagerCreator, server: ServerUrls
) -> None:
    manager, db = task_manager_creator(params)
    with manager:
        for page in ("pagehide_open.html?closing", "simple_a.html"):
            manager.get(f"{server.base}/{page}")
    assert _statuses(db) == {"ok"}


@pytest.mark.pyonly
@pytest.mark.parametrize("still_listed", [False, True])
def test_window_vanishes_while_others_are_closed(still_listed: bool) -> None:
    webdriver = MagicMock(current_window_handle="own")
    after = ["own", "lost", "open"] if still_listed else ["own", "open"]
    type(webdriver).window_handles = PropertyMock(
        side_effect=[["own", "lost", "open"], after]
    )
    lost = NoSuchWindowException()
    webdriver.switch_to.window.side_effect = [lost, lost, None, None]
    if still_listed:
        with pytest.raises(NoSuchWindowException):
            browser_commands.close_other_windows(webdriver)
        return
    browser_commands.close_other_windows(webdriver)
    webdriver.close.assert_called_once_with()
    webdriver.switch_to.window.assert_called_with("own")


def test_windows_opened_without_end(
    params: FullConfig, task_manager_creator: TaskManagerCreator, server: ServerUrls
) -> None:
    """The visit still counts, and the next one has a new browser."""
    manager, db = task_manager_creator(params)
    with manager:
        for page in ("pagehide_open.html?endless", "simple_a.html"):
            manager.get(f"{server.base}/{page}")
    assert _statuses(db) == {"ok"}
    log = params[0].log_path.read_text()
    assert "Pages keep opening windows" in log
    assert log.count("BrowserManager restart initiated") == 1
