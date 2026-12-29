import contextlib
import logging
import os
import sys
import time
import traceback
from typing import Any

import multiprocess as mp
import psutil

from . import tracing


def parse_traceback_for_sentry(tb: list[str]) -> dict[str, str]:
    """Parse traceback to send Sentry-compatible strings

    Sentry appears to limit each `extra` string to 500 characters. This splits
    the traceback string across N chunks of at most 500 characters each.
    Chunks are split at newlines for readability. Traceback lines over 500
    characters are still truncated.

    Parameters
    ----------
    tb : list of strings
        Traceback formatted such that each list item is a new line.
    """
    out = dict()
    out_str = ""
    counter = 0
    for i in range(len(tb)):
        out_str += tb[i][0 : min(500, len(tb[i]))]
        if i != len(tb) - 1 and len(out_str) + len(tb[i + 1]) < 500:
            continue
        out["traceback-%d" % counter] = out_str
        out_str = ""
        counter += 1
    return out


class Process(mp.Process):
    """Wrapper Process class that includes exception logging"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        mp.Process.__init__(self, *args, **kwargs)
        self.logger = logging.getLogger("openwpm")

    def start(self) -> None:
        while not self._try_start():
            time.sleep(0.001)

    def _try_start(self) -> bool:
        # A console stream that another thread is writing to is locked. In the
        # child it would stay locked forever, unlike the handlers' own locks.
        handlers = [*self.logger.handlers, *logging.getLogger().handlers]
        locks = [h.lock for h in handlers if isinstance(h, logging.StreamHandler)]
        with contextlib.ExitStack() as held:
            # Waiting for one of them while holding another could deadlock. The
            # fork itself takes logging's module lock.
            for lock in filter(None, [*locks, logging._lock]):  # type: ignore[attr-defined]
                if not lock.acquire(False):
                    return False
                held.callback(lock.release)
            super().start()
            return True

    def run(self) -> None:
        # Enable coverage collection in child processes when COVERAGE_PROCESS_START is set
        if "COVERAGE_PROCESS_START" in os.environ:
            import coverage

            coverage.process_startup()

        log_handler = None
        try:
            log_handler = tracing.restart_log_handler(self.name)
            self.run_impl()
        except Exception as e:
            tb = traceback.format_exception(*sys.exc_info())
            extra = parse_traceback_for_sentry(tb)
            extra["exception"] = tb[-1]
            self.logger.error("Exception in child process.", exc_info=True, extra=extra)
            raise e
        finally:
            if log_handler:
                log_handler.finish(time.monotonic() + tracing.CHILD_CLOSE_TIMEOUT)
            # Save coverage data before the process exits, since
            # multiprocess.Process uses os._exit() which skips atexit handlers.
            if "COVERAGE_PROCESS_START" in os.environ:
                import coverage

                cov = coverage.Coverage.current()
                if cov is not None:
                    cov.stop()
                    cov.save()

    def run_impl(self) -> None:
        """Override this method in subclasses instead of run().

        The base implementation calls the target function (if provided),
        matching the default multiprocess.Process behavior.
        """
        mp.Process.run(self)


def kill_process_and_children(
    parent_process: psutil.Process, logger: logging.Logger, timeout: int = 20
) -> None:
    """Kills the whole process tree under, and including, a process"""
    try:
        processes = parent_process.children(recursive=True) + [parent_process]
    except psutil.NoSuchProcess:
        logger.debug("Process %i has already exited", parent_process.pid)
        return
    for process in processes:
        try:
            process.kill()
        except psutil.NoSuchProcess:
            logger.debug("Process %i has already exited", process.pid)
    # Only wait now: a killed child of a living parent that does not reap it
    # (geckodriver) stays a zombie, and waiting for it times out
    _, alive = psutil.wait_procs(processes, timeout=timeout)
    for process in alive:
        logger.debug("Timeout while waiting for process %i to terminate", process.pid)
