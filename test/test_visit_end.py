"""The extension tells when the closed pages of a visit have settled."""

import itertools
import json
import socket
from pathlib import Path

import pytest
from selenium.webdriver import Firefox

from openwpm.command_sequence import CommandSequence
from openwpm.commands import browser_commands
from openwpm.commands.browser_commands import tab_restart_browser, wait_until_settled
from openwpm.commands.types import BaseCommand
from openwpm.config import BrowserParamsInternal, ManagerParamsInternal
from openwpm.socket_interface import ClientSocket
from openwpm.types import VisitId
from openwpm.utilities import db_utils

from .conftest import FullConfig, TaskManagerCreator
from .utilities import ServerUrls


class SettleCommand(BaseCommand):
    """Closes the page, and writes what is still open after `limit` s to `report`"""

    def __init__(self, limit: float, report: Path) -> None:
        self.limit = limit
        self.report = report

    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParamsInternal,
        manager_params: ManagerParamsInternal,
        extension_socket: ClientSocket,
    ) -> None:
        tab_restart_browser(webdriver)
        # Nobody waits for this answer.
        abandoned = {"action": "Settle", "request": 0, "visit_id": 1, "timeout": 0}
        extension_socket.send(abandoned)
        # As GetCommand sends it
        extension_socket.send(self.visit_id)
        still_open = wait_until_settled(
            extension_socket, VisitId(self.visit_id), self.limit
        )
        self.report.write_text(json.dumps(still_open))


def _config(params: FullConfig, extension_code: str) -> FullConfig:
    manager_params, browser_params = params
    manager_params.num_browsers = 1
    browser_params[0].http_instrument = True
    browser_params[0].custom_params["pre_instrumentation_code"] = extension_code
    return manager_params, browser_params[:1]


SLOW_LOOKUPS = """
const get = browser.tabs.get;
browser.tabs.get = async (tabId) => {
  await new Promise((resolve) => setTimeout(resolve, 8000));
  return get(tabId);
};
"""


def test_answer_waits_for_handlers(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
    tmp_path: Path,
) -> None:
    manager, db = task_manager_creator(_config(default_params, SLOW_LOOKUPS))
    early, late = tmp_path / "early.json", tmp_path / "late.json"
    with manager:
        sequence = CommandSequence(f"{server.base}/simple_a.html")
        sequence.get()
        sequence.append_command(SettleCommand(0.1, early))
        sequence.append_command(SettleCommand(20, late))
        manager.execute_command_sequence(sequence)
    assert set(json.loads(early.read_text())) == {
        "onBeforeSendHeaders handler",
        "onCompleted handler",
    }
    assert json.loads(late.read_text()) == []
    assert not db_utils.query_db(db, "SELECT * FROM incomplete_visits")


@pytest.mark.pyonly
def test_missing_answer_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_commands, "SETTLE_ANSWER_TIMEOUT", 0.1)
    monkeypatch.setattr(browser_commands, "_settle_requests", itertools.count(1))
    client, extension = ClientSocket(), ClientSocket()
    client.sock, extension.sock = socket.socketpair()
    extension.send({"request": 0, "open": []})
    with pytest.raises(TimeoutError):
        wait_until_settled(client, VisitId(2), 0)
    extension.send({"request": 1, "open": []})  # Too late
    extension.send({"request": 2, "open": ["window"]})
    assert wait_until_settled(client, VisitId(2), 0) == ["window"]
