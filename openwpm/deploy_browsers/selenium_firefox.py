"""
Workarounds for Selenium headaches.
"""

import errno
import logging
import os
import tempfile
import threading
from typing import Any, Dict, Optional

from openwpm.types import BrowserId

__all__ = ["FirefoxLogInterceptor"]


def mktempfifo(suffix="", prefix="tmp", dir=None):
    """
    Same as 'tempfile.mkdtemp' but creates a fifo instead of a
    directory.
    """
    if dir is None:
        dir = tempfile.gettempdir()
    names = tempfile._get_candidate_names()
    for _ in range(tempfile.TMP_MAX):
        name = next(names)
        file = os.path.join(dir, prefix + name + suffix)
        try:
            os.mkfifo(file, 0o600)
            return file
        except OSError as e:
            if e.errno == errno.EEXIST:
                continue
            raise
    if hasattr(__builtins__, "FileExistsError"):
        exc = FileExistsError
    else:
        exc = IOError
    raise exc(errno.EEXIST, "No usable fifo name found")


class FirefoxLogInterceptor(threading.Thread):
    """
    Intercept logs from Selenium and/or geckodriver, using a named pipe
    and a detached thread, and feed them to the primary logger for this
    instance.
    """

    _traceparent: Optional[str] = None

    @classmethod
    def in_span(cls, traceparent: Optional[str]) -> None:
        """For the command the browser is running, None between commands. Its
        BrowserManager calls this, whose process has only the one browser."""
        cls._traceparent = traceparent

    def __init__(self, browser_id: BrowserId) -> None:
        threading.Thread.__init__(
            self,
            name=f"log-interceptor-{browser_id}",
        )
        self.browser_id = browser_id
        self.daemon = True
        self.logger = logging.getLogger("openwpm")
        fifo = mktempfifo(suffix=".log", prefix="owpm_driver_")
        # Both ends are opened here, so that even the lines of a writer which is
        # gone before the thread runs are read, and the name can go at once.
        reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)  # don't wait for a writer
        # For the Selenium Service; close it once geckodriver runs. O_RDWR:
        # geckodriver inherits a read end with it, so that writing never fails with
        # EPIPE, on which it panics. Its exit still means EOF.
        self.log_output = open(os.open(fifo, os.O_RDWR), "w")  # noqa: SIM115
        os.set_blocking(reader, True)
        self._reader = open(reader, "rt", errors="replace")  # noqa: SIM115
        os.unlink(fifo)

    def run(self) -> None:
        try:
            with self._reader as f:
                for line in f:
                    extra: Dict[str, Any] = {}
                    if self._traceparent:
                        extra["extra"] = {"traceparent": self._traceparent}
                    self.logger.debug(
                        "BROWSER %i: driver: %s" % (self.browser_id, line.strip()),
                        **extra,
                    )
        except Exception:
            self.logger.error("Error in LogInterceptor", exc_info=True)
