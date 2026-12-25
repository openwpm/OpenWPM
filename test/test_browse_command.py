import logging
from unittest.mock import Mock

import pytest
from selenium.common.exceptions import (
    StaleElementReferenceException,
    WebDriverException,
)

from openwpm.commands import browser_commands
from openwpm.commands.browser_commands import BrowseCommand
from openwpm.types import BrowserId, VisitId

pytestmark = pytest.mark.pyonly


class Link:
    """Goes stale on click, as the click leaves the page"""

    def __init__(self) -> None:
        self.stale = False

    def is_displayed(self) -> bool:
        return True

    def get_attribute(self, _: str) -> str:
        if self.stale:
            raise StaleElementReferenceException("stale")
        return "https://example.com/link"

    def click(self) -> None:
        self.stale = True


def test_failed_link_visit_does_not_fail_the_command(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(browser_commands.GetCommand, "execute", Mock())
    monkeypatch.setattr(browser_commands, "get_intra_links", lambda *_: [Link()])
    failure = WebDriverException("page crashed")
    monkeypatch.setattr(
        browser_commands, "wait_until_loaded", Mock(side_effect=[failure, True])
    )
    caplog.set_level(logging.ERROR, logger="openwpm")
    webdriver = Mock()
    command = BrowseCommand("https://example.com", num_links=1, sleep=0)
    command.set_visit_browser_id(VisitId(1), BrowserId(1))

    command.execute(webdriver, Mock(browser_id=1), Mock(), Mock())

    webdriver.get.assert_called_once_with("https://example.com")
    (record,) = caplog.records
    assert "https://example.com/link" in record.getMessage()
    assert record.exc_info and record.exc_info[1] is failure
