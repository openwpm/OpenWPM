from abc import ABC, abstractmethod
from typing import Any, Dict, Optional

from selenium.webdriver import Firefox

from ..config import BrowserParamsInternal, ManagerParamsInternal
from ..socket_interface import ClientSocket
from ..types import BrowserId, VisitId


class BaseCommand(ABC):
    """
    Base class for all Commands in OpenWPM

    See `custom_command.py` for instructions on how
    to implement your own and `openwpm/commands` for
    all commands that are already implemented
    """

    restart_browser: bool = False
    """Set by execute() to restart the browser after the visit, which still counts.
    Session cookies are lost, the rest of the profile only with reset=True. Ignored
    if execute() raises InstrumentBlockedError."""

    _event_data: Optional[Dict[str, Any]] = None
    """Internal: settle_ms and still_open for the visit_events row"""

    _traceparent: Optional[str] = None
    """Internal: W3C trace context of the visit's span"""

    _command_traceparent: Optional[str] = None
    """Internal: that of the command's span, for what the BrowserManager logs"""

    def set_visit_browser_id(self, visit_id: VisitId, browser_id: BrowserId) -> None:
        self.visit_id = visit_id
        self.browser_id = browser_id

    def set_start_time(self, start_time: float) -> None:
        self.start_time = start_time

    @abstractmethod
    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParamsInternal,
        manager_params: ManagerParamsInternal,
        extension_socket: ClientSocket,
    ) -> None:
        """This method gets called in the Browser process

        It can set self.restart_browser to have the browser restarted after the visit.

        :parameter webdriver: WebDriver is a Selenium class used to control
            browser. You can simulate arbitrary interactions and extract almost
            all browser state with the tools that Selenium gives you
        :parameter browser_params: Contains the per browser configuration
            E.g. which instruments are enabled
        :parameter manager_params: Per crawl parameters E.g. where to store files
        :parameter extension_socket: Communication channel to the storage provider

            TODO: Further document this once the StorageProvider PR has landed
            This allows you to send data to be persisted to storage.
        """
        pass


class ShutdownSignal:
    def __repr__(self) -> str:
        return "ShutdownSignal()"
