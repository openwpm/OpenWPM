import errno
import json
import logging
import os
import pickle
import shutil
import signal
import sys
import tempfile
import threading
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from queue import Empty as EmptyQueue
from typing import Any, Dict, Optional, Tuple, Type, Union

import psutil
from multiprocess import Queue
from selenium.common.exceptions import WebDriverException
from tblib import Traceback, pickling_support

from .command_sequence import CommandSequence
from .commands.browser_commands import (
    CloseWindowsCommand,
    EndServiceWorkersCommand,
    FinalizeCommand,
)
from .commands.profile_commands import dump_profile
from .commands.types import BaseCommand, ShutdownSignal
from .commands.utils.firefox_profile import is_checkpointed
from .commands.utils.webdriver_utils import parse_neterror
from .config import BrowserParamsInternal, ManagerParamsInternal
from .deploy_browsers import deploy_firefox
from .deploy_browsers.selenium_firefox import FirefoxLogInterceptor
from .errors import (
    BrowserConfigError,
    BrowserCrashError,
    InstrumentBlockedError,
    ProfileLoadError,
)
from .socket_interface import ClientSocket
from .storage.storage_controller import DataSocket, VisitState
from .storage.storage_providers import TableName
from .types import BrowserId, VisitId
from .utilities.multiprocess_utils import (
    Process,
    kill_process_and_children,
    parse_traceback_for_sentry,
)
from .utilities.storage_watchdog import profile_size_exceeds_max_size
from .utilities.tracing import Tracing, VisitTrace, current_traceparent
from .visit_event import VisitEvent, describe, ms_since

pickling_support.install()


def is_dns_error(command_status: str, error_text: Optional[str]) -> bool:
    """Return True when the failure is a DNS resolution error (NXDOMAIN).

    DNS resolution errors are expected when crawling large domain lists
    (e.g. Tranco top-100k) and don't indicate a browser or instrumentation
    failure. Only NXDOMAIN is excluded; DNS timeouts and SERVFAIL
    intentionally still count.
    """
    return (
        command_status == "neterror"
        and error_text is not None
        and error_text == "dnsNotFound"
    )


def describe_exception(exc: BaseException) -> Tuple[str, str]:
    """Returns the message and the traceback, as the child process sends them.

    The parent may be unable to unpickle the exception itself.
    """
    message = traceback.format_exception(exc)[-1]
    return message, json.dumps(Traceback(exc.__traceback__).to_dict())


@dataclass(frozen=True)
class CommandSequenceOutcome:
    completed: bool
    """whether the visit ended properly and storage has all its records, though a
    batch may not be written yet"""
    failed_status: Optional[str] = None
    """command_status of the command that failed, which can be one after the end of
    a completed visit, or "storage" if that did not confirm the visit.
    None if nothing failed, also if the memory watchdog ended the visit"""
    error: Optional[str] = None
    """as in crawl_history"""
    exception: Optional[bytes] = None
    """pickled with its traceback, only if failed_status is "critical"."""


def _command_data(command: object) -> Optional[Dict[str, Any]]:
    """What a command adds to the visit event. A wrong value must not fail it"""
    data = getattr(command, "_event_data", None)
    if data is None:
        return None
    try:
        kept: Dict[str, Any] = {}
        if "settle_ms" in data:
            kept["settle_ms"] = int(data["settle_ms"])
        if "still_open" in data:
            kept["still_open"] = dict(data["still_open"])
        json.dumps(kept)  # Else the status or the event could not be sent
    except Exception:
        logging.getLogger("openwpm").warning(
            "Dropping the event data of %r", command, exc_info=True
        )
        return None
    return kept


def _arguments(command: BaseCommand) -> Dict[str, Any]:
    """The command's attributes, which are recorded the same with tracing"""
    internal = ("_traceparent", "_command_traceparent")
    return {k: v for k, v in command.__dict__.items() if k not in internal}


class ExtensionSocket(ClientSocket):
    """Puts the trace context of the running visit into the messages"""

    traceparent: Optional[str] = None

    def send(self, msg: Any) -> None:
        if self.traceparent and isinstance(msg, dict):
            msg = {**msg, "traceparent": self.traceparent}
        super().send(msg)


class BrowserManagerHandle:
    """The BrowserManagerHandle class is responsible for holding all the
    configuration and status information on BrowserManager process
    it corresponds to. It also includes a set of methods for managing
    the BrowserManager process and its child processes/threads.

    :param manager_params: are the TaskManager configuration settings.
    :param browser_params: are per-browser parameter settings (e.g. whether
        this browser is headless, etc.)
    :param sock: takes the records of the visits. No other handle may use it.
    :param tracing: None unless ManagerParams.tracing is set
    """

    def __init__(
        self,
        manager_params: ManagerParamsInternal,
        browser_params: BrowserParamsInternal,
        sock: DataSocket,
        tracing: Optional[Tracing] = None,
    ) -> None:
        # Constants
        self._SPAWN_TIMEOUT = 120  # seconds
        self._UNSUCCESSFUL_SPAWN_LIMIT = 4

        # manager parameters
        self.current_profile_path: Optional[Path] = None
        assert browser_params.browser_id is not None
        self.browser_id: BrowserId = browser_params.browser_id
        self.browser_params = browser_params
        self.manager_params = manager_params
        self.sock = sock
        self.tracing = tracing

        # Queues and process IDs for BrowserManager

        self.command_thread: Optional[threading.Thread] = None
        """thread to run commands issued from TaskManager"""
        self.command_queue: Optional[Queue] = None
        """queue for passing command objects to BrowserManager"""
        self.status_queue: Optional[Queue] = None
        """queue for receiving command execution status from BrowserManager"""
        self.geckodriver_pid: Optional[int] = None
        """pid for browser instance controlled by BrowserManager"""
        self.display_pid: Optional[int] = None
        """the pid of the display for the Xvfb display (if it exists)"""
        self.display_port: Optional[int] = None
        """the port of the display for the Xvfb display (if it exists)"""

        self.is_fresh: bool = True
        """indicates if the BrowserManager is new (to optimize restarts)"""
        self.restart_reason: Optional[str] = None
        """why the browser should be restarted, None if it need not be"""
        self._spawn_attempts = 0
        """of the last launch"""
        self._drained: bool = True
        self._failed_visit: Optional[VisitId] = None
        """visit after which the browser has not been restarted yet"""
        self.visit_event: Optional[VisitEvent] = None
        """until send_visit_event"""
        self.visit_trace: Optional[VisitTrace] = None
        """until send_visit_event, None without tracing"""
        self._force_closed = False

        self.browser_manager: Optional[Process] = None
        """process that controls browser"""

        self.logger = logging.getLogger("openwpm")

    @property
    def restart_required(self) -> bool:
        return self.restart_reason is not None

    def require_restart(self, reason: str) -> None:
        """The first reason is the cause"""
        self.restart_reason = self.restart_reason or reason

    def ready(self):
        """return if the browser is ready to accept a command"""
        return self.command_thread is None or not self.command_thread.is_alive()

    def launch_browser_manager(self) -> bool:
        """
        sets up the BrowserManager and gets the process id, browser pid and,
        if applicable, screen pid. loads associated user profile if necessary
        """
        tempdir: Optional[str] = None
        crash_recovery = False
        # if this is restarting from a crash, update the tar location
        # to be a tar of the crashed browser's history
        if self.current_profile_path is not None:
            # tar contents of crashed profile to a temp dir
            tempdir = tempfile.mkdtemp(prefix="openwpm_profile_archive_")
            tar_path = Path(tempdir) / "profile.tar"

            dump_profile(
                browser_profile_path=self.current_profile_path,
                tar_path=tar_path,
                compress=False,
                browser_params=self.browser_params,
            )

            # make sure browser loads crashed profile
            self.browser_params.recovery_tar = tar_path

            crash_recovery = True

        self.logger.info("BROWSER %i: Launching browser..." % self.browser_id)

        # Try to spawn the browser within the timelimit
        unsuccessful_spawns = 0
        success = False
        self._spawn_attempts = 0

        def check_queue(launch_status: Dict[str, bool]) -> Any:
            assert self.status_queue is not None
            result = self.status_queue.get(True, self._SPAWN_TIMEOUT)
            if result[0] == "STATUS":
                launch_status[result[1]] = True
                return result[2]
            elif result[0] == "CRITICAL":
                exc, tb = pickle.loads(result[2])
                raise exc.with_traceback(tb)
            elif result[0] == "FAILED":
                raise BrowserCrashError("Browser spawn returned failure status")

        while not success and unsuccessful_spawns < self._UNSUCCESSFUL_SPAWN_LIMIT:
            self._spawn_attempts += 1
            self.logger.debug(
                "BROWSER %i: Spawn attempt %i " % (self.browser_id, unsuccessful_spawns)
            )
            # Resets the command/status queues
            self.command_queue, self.status_queue = (Queue(), Queue())

            # builds and launches the browser_manager

            self.browser_manager = BrowserManager(
                self.command_queue,
                self.status_queue,
                self.browser_params,
                self.manager_params,
                crash_recovery,
            )
            self.browser_manager.daemon = True
            self.browser_manager.start()

            # Read success status of browser manager
            launch_status: Dict[str, bool] = dict()
            try:
                # 1. Browser profile created
                browser_profile_path = check_queue(launch_status)
                # 2. Profile tar loaded (if necessary)
                check_queue(launch_status)
                # 3. Display launched (if necessary)
                self.display_pid, self.display_port = check_queue(launch_status)
                # 4. Browser launch attempted
                check_queue(launch_status)
                # 5. Browser launched
                self.geckodriver_pid = check_queue(launch_status)

                ready = check_queue(launch_status)
                if ready != "READY":
                    self.logger.error(
                        "BROWSER %i: Mismatch of status queue return values, "
                        "trying again..." % self.browser_id
                    )
                    unsuccessful_spawns += 1
                    continue
                success = True
            except (EmptyQueue, BrowserCrashError):
                unsuccessful_spawns += 1
                error_string = ""
                status_strings = [
                    "Profile Created",
                    "Profile Tar",
                    "Display",
                    "Launch Attempted",
                    "Browser Launched",
                    "Browser Ready",
                ]
                for string in status_strings:
                    error_string += " | %s: %s " % (
                        string,
                        launch_status.get(string, False),
                    )
                self.logger.error(
                    "BROWSER %i: Spawn unsuccessful %s"
                    % (self.browser_id, error_string)
                )
                self.close_browser_manager()
                if "Profile Created" in launch_status:
                    shutil.rmtree(browser_profile_path, ignore_errors=True)

        # If the browser spawned successfully, we should update the
        # current profile path class variable and clean up the tempdir
        # and previous profile path.
        if success:
            self.logger.debug("BROWSER %i: Browser spawn successful!" % self.browser_id)
            previous_profile_path = self.current_profile_path
            self.current_profile_path = browser_profile_path
            self.is_fresh = not crash_recovery
            if previous_profile_path is not None:
                shutil.rmtree(previous_profile_path, ignore_errors=True)
            if tempdir is not None:
                shutil.rmtree(tempdir, ignore_errors=True)

        return success

    def restart_browser_manager(
        self, clear_profile: bool = False, when: str = "after"
    ) -> bool:
        """
        kill and restart the two worker processes
        <clear_profile> marks whether we want to wipe the old profile
        """
        self.logger.info(
            "BROWSER %i: BrowserManager restart initiated. "
            "Clear profile? %s" % (self.browser_id, clear_profile)
        )
        if self.is_fresh:  # Return success if browser is fresh
            self.logger.info(
                "BROWSER %i: Skipping restart since the browser "
                "is a fresh instance already" % self.browser_id
            )
            self.restart_reason = None
            self._failed_visit = None
            return True

        # Stays unless all of the below works
        self.require_restart("thread_error")
        reason = self.restart_reason
        assert reason is not None
        start = time.monotonic()
        self._spawn_attempts = 0
        success = False
        try:
            self.close_browser_manager()

            # if crawl should be stateless we can clear profile
            if clear_profile and self.current_profile_path is not None:
                shutil.rmtree(self.current_profile_path, ignore_errors=True)
                self.current_profile_path = None
                self.browser_params.recovery_tar = None

            success = self.launch_browser_manager()
        finally:
            if self.visit_event:
                restart = self.visit_event.restarted(
                    when, reason, start, self._spawn_attempts, success
                )
                if self.visit_trace:
                    self.visit_trace.restart(restart)
        if not success:
            return False
        self.restart_reason = None
        self._failed_visit = None
        return True

    def close_browser_manager(self, force: bool = False) -> None:
        """Attempt to close the webdriver and browser manager processes
        from this thread.
        If the browser manager process is unresponsive, the process is killed.
        """
        self.logger.debug("BROWSER %i: Closing browser..." % self.browser_id)
        shutdown_complete = False
        try:
            if force:
                return

            # If the command queue or status queue doesn't exist,
            # it is likely that the browser failed to launch properly.
            # Let's kill any child processes that we can find.
            if self.command_queue is None or self.status_queue is None:
                self.logger.debug(
                    "BROWSER %i: Command queue or status queue not found while closing."
                    % self.browser_id
                )
                return

            # Send the shutdown command
            command = ShutdownSignal()
            self.command_queue.put(command)

            # Verify that webdriver has closed (30 second timeout)
            try:
                status = self.status_queue.get(True, 30)
            except EmptyQueue:
                self.logger.debug(
                    "BROWSER %i: Status queue timeout while closing browser."
                    % self.browser_id
                )
                return
            if status != "OK":
                self.logger.debug(
                    "BROWSER %i: Command failure while closing browser."
                    % self.browser_id
                )
                return

            # Verify that the browser process has closed (30 second timeout)
            if self.browser_manager is not None:
                self.browser_manager.join(30)
                if self.browser_manager.is_alive():
                    self.logger.debug(
                        "BROWSER %i: Browser manager process still alive 30 seconds "
                        "after executing shutdown command." % self.browser_id
                    )
                    return

            self.logger.debug(
                "BROWSER %i: Browser manager closed successfully." % self.browser_id
            )
            shutdown_complete = True
        finally:
            if not shutdown_complete:
                self.kill_browser_manager()

    def execute_command_sequence(
        self, command_sequence: CommandSequence, visit_id: VisitId
    ) -> CommandSequenceOutcome:
        """
        Sends CommandSequence to the BrowserManager one command at a time

        Call restart_if_required before the next one, also after an exception.
        """
        if self._failed_visit is not None:
            raise RuntimeError("Call restart_if_required after a failed visit")
        self._drained = False
        self._failed_visit = visit_id  # Until it completes
        event = self.visit_event = VisitEvent(visit_id, self.browser_id)
        trace = self.visit_trace = (
            self.tracing.visit(visit_id, self.browser_id, command_sequence.url)
            if self.tracing
            else None
        )
        self.sock.store_record(
            TableName("site_visits"),
            visit_id,
            {
                "visit_id": visit_id,
                "browser_id": self.browser_id,
                "site_url": command_sequence.url,
                "site_rank": command_sequence.site_rank,
            },
        )
        if self.restart_required:  # Set while the browser was idle
            try:
                restarted = self.restart_browser_manager(when="before")
            except BaseException as e:
                event.fail_with(e, "launch")
                raise
            if not restarted:
                error = BrowserCrashError("Failed to restart the browser")
                event.fail_with(error, "launch")
                raise error
            self._failed_visit = visit_id  # The restart cleared it
        self.is_fresh = False

        self.logger.info(
            "Starting to work on CommandSequence with "
            "visit_id %d on browser with id %d",
            visit_id,
            self.browser_id,
        )
        assert self.command_queue is not None
        assert self.status_queue is not None

        outcome = CommandSequenceOutcome(completed=False)
        restart_after_visit = False
        for command_and_timeout in command_sequence.get_commands_with_timeout():
            command, timeout = command_and_timeout
            if outcome.completed:
                self.require_restart("browser_quit")  # What follows quits Firefox
            command.set_visit_browser_id(visit_id, self.browser_id)
            command.set_start_time(time.time())
            command._traceparent = trace.traceparent if trace else None
            command._command_traceparent = (
                trace.start_command(type(command).__name__) if trace else None
            )

            # Adding timer to track performance of commands
            t1 = time.time_ns()

            # passes off command and waits for a success (or failure signal)
            self.command_queue.put(command)

            # received reply from BrowserManager, either success or failure
            error_text = None
            tb = None
            exception = None
            status = None
            blocked = False
            try:
                status = self.status_queue.get(True, timeout)
            except EmptyQueue:
                self.logger.info(
                    "BROWSER %i: Timeout while executing command, %s, killing "
                    "browser manager" % (self.browser_id, repr(command))
                )

            if status is None:
                # allows us to skip this entire block without having to bloat
                # every if statement
                command_status = "timeout"
                pass
            elif status[0] == "OK":
                command_status = "ok"
            elif status[0] == "RESTART":
                command_status = "ok"
                restart_after_visit = True
            elif status[0] == "CRITICAL":
                command_status = "critical"
                self.logger.critical(
                    "BROWSER %i: Received critical error from browser "
                    "process while executing command %s."
                    % (self.browser_id, str(command))
                )
                error_text, tb = status[1]
                exception = status[2]
            elif status[0] == "FAILED":
                command_status = "error"
                error_text, tb = status[1]
                self.logger.info(
                    "BROWSER %i: Received failure status while executing "
                    "command: %s" % (self.browser_id, repr(command))
                )
            elif status[0] == "BLOCKED":
                blocked = True
                command_status = "error"
                error_text, tb = status[1]
                self.logger.info(
                    "BROWSER %i: Page blocked an instrument while executing "
                    "command: %s" % (self.browser_id, repr(command))
                )
            elif status[0] == "NETERROR":
                command_status = "neterror"
                error_text, tb = status[1]
                error_text = parse_neterror(error_text)
                self.logger.info(
                    "BROWSER %i: Received neterror %s while executing "
                    "command: %s" % (self.browser_id, error_text, repr(command))
                )
            else:
                raise ValueError("Unknown browser status message %s" % status)
            if status is not None and status[-1]:
                event.add_command_data(status[-1])

            try:
                self.sock.store_record(
                    TableName("crawl_history"),
                    visit_id,
                    {
                        "browser_id": self.browser_id,
                        "visit_id": visit_id,
                        "command": type(command).__name__,
                        "arguments": json.dumps(
                            _arguments(command), default=lambda x: repr(x)
                        ).encode("utf-8"),
                        "retry_number": command_sequence.retry_number,
                        "command_status": command_status,
                        "error": error_text,
                        "traceback": tb,
                        "duration": int((time.time_ns() - t1) / 1000000),
                    },
                )
            except (Exception, SystemExit):  # An argument's repr may call sys.exit()
                if command_status != "critical":
                    raise
                # The caller has to learn of the critical error instead
                self.logger.error(
                    "BROWSER %i: Lost the crawl_history row of a critical error",
                    self.browser_id,
                    exc_info=True,
                )
            if trace:  # After the duration above, which is not to include it
                trace.end_command(
                    command_status,
                    f"timed out after {timeout} s" if status is None else error_text,
                )

            if command_status != "ok" and not blocked:
                event.fail("command", type(command).__name__)
                outcome = CommandSequenceOutcome(
                    completed=outcome.completed,
                    failed_status=command_status,
                    error=error_text,
                    exception=exception,
                )
                self.require_restart("command_failed")
                self.logger.debug(
                    "BROWSER %i: Browser restart required" % self.browser_id
                )
            elif isinstance(command, FinalizeCommand):
                asked_at = time.monotonic()
                report = event.report = self.sock.confirm_visit(
                    visit_id, self.browser_id
                )
                state = report.state
                event.confirm_ms = ms_since(asked_at)
                if state is VisitState.SAVED:
                    event.saved = True
                    outcome = CommandSequenceOutcome(completed=True)
                else:
                    event.fail("storage", state.name)
                    outcome = CommandSequenceOutcome(
                        completed=False, failed_status="storage", error=state.value
                    )
                    self.logger.error(
                        "BROWSER %i: Visit %i failed: %s",
                        self.browser_id,
                        visit_id,
                        state.value,
                    )
                if state in (VisitState.SAVED, VisitState.LOST):
                    self._failed_visit = None  # Storage knows, the browser is fine
                    self._drained = True  # The extension reports once it is done
                if restart_after_visit:
                    self.require_restart("command_asked")
                if self._failed_visit is not None:
                    self.require_restart("unconfirmed")
            elif isinstance(command, (CloseWindowsCommand, EndServiceWorkersCommand)):
                # The memory watchdog may ask for a restart meanwhile. It waits for
                # FinalizeCommand, without which the finished visit would fail.
                continue

            if not outcome.completed and (
                self.restart_required or outcome.failed_status
            ):
                break

        if not outcome.completed:  # E.g. the memory watchdog ended it
            event.fail("task_manager", self.restart_reason)
        self.logger.info(
            "Finished working on CommandSequence with "
            "visit_id %d on browser with id %d",
            visit_id,
            self.browser_id,
        )
        return outcome

    def finalize_failed_visit(self, visit_id: VisitId) -> None:
        """Ignored if the visit is finalized already"""
        self.sock.finalize_visit_id(success=False, visit_id=visit_id)
        if self.visit_event:
            self.visit_event.finalized_as_failed()

    def fail_visit(self, error: BaseException) -> None:
        """For the event of the visit, if one runs"""
        if self.visit_event:
            self.visit_event.fail_with(error)
            if self.visit_trace:
                # Not the event's failure_detail, unset for a saved visit
                self.visit_trace.end_command(error=describe(error))

    def send_visit_event(self) -> None:
        """Never raises: the visit and its thread must not depend on it"""
        event, self.visit_event = self.visit_event, None
        trace, self.visit_trace = self.visit_trace, None
        if event is None:
            return
        try:
            event.send(self.sock, self._force_closed)
        except BaseException:
            self.logger.error(
                "BROWSER %i: Could not send the visit event",
                self.browser_id,
                exc_info=True,
            )
        if not trace:
            return
        try:
            trace.end(event.to_record())
        except BaseException:
            self.logger.error(
                "BROWSER %i: Could not end the visit span",
                self.browser_id,
                exc_info=True,
            )

    def drain(self) -> None:
        """If the last visit failed, finalizes it and waits for its late records"""
        if self._drained:
            return
        assert self._failed_visit is not None
        # Not set yet if execute_command_sequence raised
        self.require_restart("thread_error")
        start = time.monotonic()
        self.finalize_failed_visit(self._failed_visit)
        # Sleep after executing CommandSequence to provide extra time for
        # internal buffers to drain. Stopgap in support of #135
        time.sleep(2)
        self._drained = True
        if self.visit_event:
            self.visit_event.drained(start)

    def restart_if_required(self, reset: bool = False) -> bool:
        """Restarts the browser after a failure, if it uses too much memory or if its
        profile is too large. <reset> always restarts it, with a new profile.

        Returns whether the browser can be used.
        """
        self.drain()
        # Allow StorageWatchdog to utilize built-in browser reset functionality
        # which results in a graceful restart of the browser instance
        if self.browser_params.maximum_profile_size:
            assert self.current_profile_path is not None

            if not reset and profile_size_exceeds_max_size(
                self.current_profile_path,
                self.browser_params.maximum_profile_size,
            ):
                self.require_restart("profile_size")
                reset = True
        if reset:
            self.require_restart("reset")

        if self.restart_required:
            return self.restart_browser_manager(clear_profile=reset)
        return True

    def kill_browser_manager(self):
        """Kill the BrowserManager process and all of its children"""

        if self.display_pid is not None:
            self.logger.debug(
                "BROWSER {browser_id}: Attempting to kill display "
                "with pid {display_pid}, port {display_port}".format(
                    browser_id=self.browser_id,
                    display_pid=self.display_pid,
                    display_port=self.display_port,
                )
            )

        if self.browser_manager is not None and self.browser_manager.pid is not None:
            self.logger.debug(
                "BROWSER %i: Attempting to kill BrowserManager with pid %i. "
                "Browser PID: %s",
                self.browser_id,
                self.browser_manager.pid,
                self.geckodriver_pid,
            )
            try:
                os.kill(self.browser_manager.pid, signal.SIGKILL)
            except OSError:
                self.logger.debug(
                    "BROWSER %i: Browser manager process does not exist",
                    self.browser_id,
                )
                pass

        if self.display_pid is not None:
            try:
                os.kill(self.display_pid, signal.SIGKILL)
            except OSError:
                self.logger.debug(
                    "BROWSER %i: Display process does not exit", self.browser_id
                )
                pass
            except TypeError:
                self.logger.error(
                    "BROWSER %i: PID may not be the correct " "type %s",
                    self.browser_id,
                    str(self.display_pid),
                )
        if self.display_port is not None:  # xvfb display lock
            # lockfile = "/tmp/.X%s-lock" % self.display_port
            lockfile = os.path.join(
                self.browser_params.tmp_profile_dir, f".X{self.display_port}-lock"
            )

            try:
                os.remove(lockfile)
            except OSError:
                self.logger.debug(
                    "BROWSER %i: Screen lockfile (%s) already removed",
                    self.browser_id,
                    lockfile,
                )
                pass

        if self.geckodriver_pid is not None:
            """`geckodriver_pid` is the geckodriver process. We first kill
            the child processes (i.e. firefox) and then kill the geckodriver
            process."""
            try:
                geckodriver_process = psutil.Process(pid=self.geckodriver_pid)
            except psutil.NoSuchProcess:
                self.logger.debug(
                    "BROWSER %i: geckodriver process with pid %i has already"
                    " exited" % (self.browser_id, self.geckodriver_pid)
                )
                return
            kill_process_and_children(geckodriver_process, self.logger)

    def shutdown_browser(self, during_init: bool, force: bool = False) -> None:
        """Runs the closing tasks for this Browser/BrowserManager"""
        self._force_closed = force  # Its socket gets closed under the command thread
        # Close BrowserManager process and children
        self.logger.debug("BROWSER %i: Closing browser manager..." % self.browser_id)
        self.close_browser_manager(force=force)

        # Archive browser profile (if requested)
        self.logger.debug(
            "BROWSER %i: during_init=%s | profile_archive_dir=%s"
            % (
                self.browser_id,
                str(during_init),
                self.browser_params.profile_archive_dir,
            )
        )
        if not during_init and self.browser_params.profile_archive_dir is not None:
            self.logger.debug(
                "BROWSER %i: Archiving browser profile directory to %s"
                % (self.browser_id, self.browser_params.profile_archive_dir)
            )
            tar_path = self.browser_params.profile_archive_dir / "profile.tar.gz"
            assert self.current_profile_path is not None
            if not is_checkpointed(self.current_profile_path):
                self.logger.error(
                    "BROWSER %i: Firefox did not shut down cleanly, the archived "
                    "profile may lack the latest changes",
                    self.browser_id,
                )
            dump_profile(
                browser_profile_path=self.current_profile_path,
                tar_path=tar_path,
                compress=True,
                browser_params=self.browser_params,
            )

        # Clean up temporary files
        if self.current_profile_path is not None:
            shutil.rmtree(self.current_profile_path, ignore_errors=True)


class BrowserManager(Process):
    """
    The BrowserManager function runs in each new browser process.
    It is responsible for listening to command instructions from
    the Task Manager and passing them to the command module to execute
    and interface with Selenium. Command execution status is sent back
    to the TaskManager.
    """

    def __init__(
        self,
        command_queue: Queue,
        status_queue: Queue,
        browser_params: BrowserParamsInternal,
        manager_params: ManagerParamsInternal,
        crash_recovery: bool,
    ) -> None:
        super().__init__()
        self.logger = logging.getLogger("openwpm")
        self.command_queue = command_queue
        self.status_queue = status_queue
        self.browser_params = browser_params
        self.manager_params = manager_params
        self.crash_recovery = crash_recovery

        self.critical_exceptions: Tuple[Type[BaseException], ...] = (
            ProfileLoadError,
            BrowserConfigError,
        )
        if self.manager_params.testing:
            self.critical_exceptions += (AssertionError,)

    def _start_extension(self, browser_profile_path: Path) -> ExtensionSocket:
        """Start up the extension
        Blocks until the extension has fully started up
        """
        assert self.browser_params.browser_id is not None
        self.logger.debug(
            "BROWSER %i: Looking for extension port information "
            "in %s" % (self.browser_params.browser_id, browser_profile_path)
        )
        elapsed = 0.0
        port = None
        ep_filename = browser_profile_path / "extension_port.txt"
        while elapsed < 5:
            try:
                with open(ep_filename, "rt") as f:
                    port = int(f.read().strip())
                    break
            except IOError as e:
                if e.errno != errno.ENOENT:
                    raise
            time.sleep(0.1)
            elapsed += 0.1
        if port is None:
            # try one last time, allowing all exceptions to propagate
            with open(ep_filename, "rt") as f:
                port = int(f.read().strip())

        ep_filename.unlink()
        self.logger.debug(
            "BROWSER %i: Connecting to extension on port %i"
            % (self.browser_params.browser_id, port)
        )
        extension_socket = ExtensionSocket(serialization="json")
        extension_socket.connect("127.0.0.1", int(port))

        success_filename = browser_profile_path / "OPENWPM_STARTUP_SUCCESS.txt"
        startup_successful = False
        while elapsed < 10:
            if success_filename.exists():
                startup_successful = True
                break
            time.sleep(0.1)
            elapsed += 0.1

        if not startup_successful:
            self.logger.error(
                "BROWSER %i: Failed to complete extension startup in time",
                self.browser_params.browser_id,
            )
            raise BrowserConfigError("The extension did not boot up in time")
        success_filename.unlink()
        return extension_socket

    def _pickle_critical(self, exc: BaseException) -> bytes:
        """Returns an instance of the documented class, because the parent may be
        unable to unpickle a subclass"""
        base = next(c for c in self.critical_exceptions if isinstance(exc, c))
        return pickle.dumps((base(str(exc)), exc.__traceback__))

    def run_impl(self) -> None:
        assert self.browser_params.browser_id is not None
        display = None

        if self.browser_params.echo_mode:
            raise BrowserConfigError(
                "echo_mode is a single-process, test-only socket mode and "
                "cannot be run through BrowserManager. Use the in-process "
                "harness in test/test_socket_echo.py, which calls "
                "deploy_firefox directly."
            )

        command: Union[ShutdownSignal, BaseCommand, None] = None
        try:
            # Start Xvfb (if necessary), webdriver, and browser
            driver, browser_profile_path, display = deploy_firefox.deploy_firefox(
                self.status_queue,
                self.browser_params,
                self.manager_params,
                self.crash_recovery,
            )

            extension_socket = self._start_extension(browser_profile_path)

            self.logger.debug(
                "BROWSER %i: BrowserManager ready." % self.browser_params.browser_id
            )

            # passes "READY" to the TaskManager to signal a successful startup
            self.status_queue.put(("STATUS", "Browser Ready", "READY"))
            self.browser_params.profile_path = browser_profile_path

            assert extension_socket is not None
            # starts accepting arguments until told to die
            while True:
                # no command for now -> sleep to avoid pegging CPU on blocking get
                if self.command_queue.empty():
                    FirefoxLogInterceptor.in_span(None)
                    time.sleep(0.001)
                    continue

                command = self.command_queue.get()
                traceparent = getattr(command, "_command_traceparent", None)
                current_traceparent.set(traceparent)
                FirefoxLogInterceptor.in_span(traceparent)

                if isinstance(command, ShutdownSignal):
                    driver.quit()
                    self.status_queue.put("OK")
                    return

                assert isinstance(command, BaseCommand)
                self.logger.info(
                    "BROWSER %i: EXECUTING COMMAND: %s"
                    % (self.browser_params.browser_id, str(command))
                )

                # attempts to perform an action and return an OK signal
                # if command fails for whatever reason, tell the TaskManager to
                # kill and restart its worker processes
                extension_socket.traceparent = command._traceparent
                try:
                    command.execute(
                        driver,
                        self.browser_params,
                        self.manager_params,
                        extension_socket,
                    )
                    status = "RESTART" if command.restart_browser else "OK"
                    self.status_queue.put((status, _command_data(command)))
                except InstrumentBlockedError as e:
                    self.status_queue.put(
                        ("BLOCKED", describe_exception(e), _command_data(command))
                    )
                except WebDriverException as e:
                    # We handle WebDriverExceptions separately here because they
                    # are quite common, and we often still have a handle to the
                    # browser, allowing us to run the SHUTDOWN command.
                    tb = traceback.format_exception(*sys.exc_info())
                    if "about:neterror" in tb[-1]:
                        self.status_queue.put(
                            ("NETERROR", describe_exception(e), _command_data(command))
                        )
                        continue
                    extra = parse_traceback_for_sentry(tb)
                    extra["exception"] = tb[-1]
                    self.logger.error(
                        "BROWSER %i: WebDriverException while executing command"
                        % self.browser_params.browser_id,
                        exc_info=True,
                        extra=extra,
                    )
                    self.status_queue.put(
                        ("FAILED", describe_exception(e), _command_data(command))
                    )

        except self.critical_exceptions as e:
            self.logger.error(
                "BROWSER %i: %s thrown, informing parent and raising"
                % (self.browser_params.browser_id, e.__class__.__name__)
            )
            self.status_queue.put(
                (
                    "CRITICAL",
                    describe_exception(e),
                    self._pickle_critical(e),
                    _command_data(command),
                )
            )
        except Exception as e:
            tb = traceback.format_exception(*sys.exc_info())
            extra = parse_traceback_for_sentry(tb)
            extra["exception"] = tb[-1]
            self.logger.error(
                "BROWSER %i: Crash in driver, restarting browser manager"
                % self.browser_params.browser_id,
                exc_info=True,
                extra=extra,
            )
            data = _command_data(command)
            self.status_queue.put(("FAILED", describe_exception(e), data))
        finally:
            if display is not None:
                display.stop()
