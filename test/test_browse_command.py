import logging
from unittest.mock import Mock

import domain_utils as du
import pytest
from selenium.common.exceptions import (
    StaleElementReferenceException,
    WebDriverException,
)

from openwpm.commands import browser_commands
from openwpm.commands.browser_commands import BrowseCommand
from openwpm.commands.utils import webdriver_utils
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


@pytest.mark.parametrize(
    "url, href, is_internal",
    [
        ("https://github.io/", "https://blogspot.com/", False),
        ("https://github.io/", "https://user.github.io/", False),
        ("https://github.io/", "/about", True),
        ("https://example.com/", "https://www.example.com/", True),
        ("https://example.com/", "https://example.org/", False),
        ("https://EXAMPLE.com/", "https://example.com/about", True),
        ("https://GitHub.IO/", "https://github.io/about", True),
        ("http://localhost:8000/", "/about", True),
        ("http://127.0.0.1/", "http://127.0.0.2/", False),
    ],
)
def test_internal_links(
    monkeypatch: pytest.MonkeyPatch, url: str, href: str, is_internal: bool
) -> None:
    get_ps_plus_1 = du.get_ps_plus_1

    def without_public_suffixes(url: str) -> str:
        """Before 0.9.0, domain-utils returns ".github.io" instead of "" """
        ps1: str = get_ps_plus_1(url)
        return "" if ps1.startswith(".") else ps1

    monkeypatch.setattr(du, "get_ps_plus_1", without_public_suffixes)
    link = Mock(**{"get_attribute.return_value": href})
    webdriver = Mock(**{"find_elements.return_value": [link]})
    links = webdriver_utils.get_intra_links(webdriver, url)
    assert links == ([link] if is_internal else [])


@pytest.mark.parametrize("malformed", ["http://[bad/", "//[bad/x", "mailto://[x"])
def test_malformed_link_is_skipped(malformed: str) -> None:
    hrefs = [malformed, "https://example.com/about"]
    elements = [Mock(**{"get_attribute.return_value": href}) for href in hrefs]
    webdriver = Mock(**{"find_elements.return_value": elements})
    links = webdriver_utils.get_intra_links(webdriver, "https://example.com/")
    assert links == elements[1:]
