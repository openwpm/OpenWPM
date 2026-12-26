"""Records and beacons from pagehide handlers whose process shuts down."""

from pathlib import Path
from typing import List, Tuple
from unittest.mock import patch

import pytest
from selenium.common.exceptions import WebDriverException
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


def _fail_to_close(webdriver: Firefox) -> None:
    # Firefox would do this itself a moment later.
    with webdriver.context(webdriver.CONTEXT_CHROME):
        webdriver.execute_script("Services.prefs.savePrefFile(null);")
    raise WebDriverException("closing failed")


class FailWhileClosingCommand(BaseCommand):
    def execute(self, webdriver, browser_params, manager_params, extension_socket):
        with patch.object(browser_commands, "tab_restart_browser", _fail_to_close):
            browser_commands.FinalizeCommand(sleep=0).execute(
                webdriver, browser_params, manager_params, extension_socket
            )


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
        "SELECT command_status FROM crawl_history WHERE command = 'FinalizeCommand'",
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
