"""Runs crawler.py against a fake TaskManager and queue, see test_crawler.py

Everything observable is printed as one "EVENT <json>" line each.
"""

import atexit
import json
import logging
import os
import runpy
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any
from unittest import mock

import redis

from openwpm.config import validate_crawl_configs
from openwpm.errors import StorageConnectionError

SCENARIO = sys.argv[1]
JOBS = [job.encode() for job in sys.argv[2:]]

real_sleep = time.sleep
real_wait = threading.Event.wait


def event(name: str, **data: Any) -> None:
    # One write, as threads print too
    line = json.dumps({"name": name, **data}, default=repr)
    print(f"EVENT {line}\n", end="", flush=True)


def sleep(seconds: float) -> None:
    real_sleep(0.05)


def wait(self: threading.Event, timeout: float | None = None) -> bool:
    if threading.current_thread().name == "Lease-Renewal" and timeout is not None:
        event("renewal_pause", seconds=timeout)
        timeout = 0.05
    return real_wait(self, timeout)


def report_daemons() -> None:
    event("exit", daemons=[t.name for t in threading.enumerate() if t.daemon])


def sigterm_during(moment: str) -> None:
    if SCENARIO == f"sigterm_during_{moment}":
        os.kill(os.getpid(), signal.SIGTERM)


class FakeQueue:
    renewed = threading.Event()
    failed = False

    def __init__(self, **kwargs: Any) -> None:
        self.waiting = list(JOBS)
        self.processing: list[bytes] = []
        self.completion_errors = 0
        self.checks_since_renewal = 0
        self.polls = 0

    def sessionID(self) -> str:
        return "session"

    def empty(self) -> bool:
        if SCENARIO == "other_worker_is_busy" and self.polls < 40:
            return False
        return not self.waiting and not self.processing

    def check_expired_leases(self) -> None:
        self.checks_since_renewal += 1
        if self.processing and self.checks_since_renewal > 40:
            event("lease_expired", job=self.processing.pop().decode())
            logging.getLogger("rediswq").debug("Message of the queue")

    def renew_lease(self, job: bytes, lease_secs: int) -> bool:
        event("renewal", job=job.decode())
        # The crawler holds unsaved_jobs_lock here
        sigterm_during("renewal")
        if SCENARIO == "renewal_fails_once" and not self.failed:
            self.failed = True
            FakeManager.monotonic += 60  # Like a Redis that never answers
            raise redis.ConnectionError("Connection refused")
        self.renewed.set()
        self.checks_since_renewal = 0
        return True

    def lease(self, lease_secs: int) -> Any:
        if self.waiting:
            event("lease", seconds=lease_secs)
            self.processing.append(self.waiting.pop(0))
            return self.processing[-1]
        FakeManager.idle.set()
        self.polls += 1
        if SCENARIO in (
            "callback_is_lost",
            "completion_fails_1000",
            "other_worker_is_busy",
        ):
            FakeManager.monotonic += 600
        return None

    def get_retry_number(self, job: bytes) -> int:
        return 0

    def complete(self, job: bytes) -> None:
        if SCENARIO.startswith("completion_fails_"):
            if self.completion_errors < int(SCENARIO.rpartition("_")[2]):
                self.completion_errors += 1
                event("completion_error")
                raise redis.ConnectionError("Connection refused")
        self.processing.remove(job)
        event("complete", job=job.decode())


class FakeManager:
    """Like the real one, runs callbacks in a non-daemon thread that close() joins"""

    idle = threading.Event()
    monotonic = 0.0

    def __init__(
        self,
        manager_params: Any,
        browser_params: Any,
        structured: Any,
        unstructured: Any,
        **kwargs: Any,
    ) -> None:
        # Before crawler.py registers its own, so this runs after that
        atexit.register(report_daemons)
        validate_crawl_configs(manager_params, browser_params)
        event(
            "init",
            data_directory=str(manager_params.data_directory),
            log_path=str(manager_params.log_path),
            browser=browser_params[0].to_dict(),
            storage=[
                (type(provider).__name__, vars(provider))
                for provider in (structured, unstructured)
            ],
        )
        self.logger = logging.getLogger("openwpm")
        self.logger.setLevel(logging.DEBUG)
        self.logger.addHandler(logging.StreamHandler())
        self.closing = False
        self.lock = threading.Lock()
        self.pending: list[Any] = []
        self.thread = threading.Thread(target=self.run_callbacks)
        self.thread.start()

    def run_callbacks(self) -> None:
        while not (self.closing and not self.pending):
            saved = self.idle.is_set() and SCENARIO != "callback_is_lost"
            if self.pending and (self.closing or saved):
                self.pending.pop(0).mark_done(not self.closing)
            real_sleep(0.01)

    def execute_command_sequence(self, command_sequence: Any) -> None:
        event("visit", url=command_sequence.url, rank=command_sequence.site_rank)
        with self.lock:
            self.pending.append(command_sequence)
            sigterm_during("submission")
        if SCENARIO.startswith("visit_of_"):
            FakeManager.monotonic = float(SCENARIO.removeprefix("visit_of_"))
            real_sleep(0.5)  # A renewal may have begun before
        FakeQueue.renewed.clear()
        event("visit_end", renewed=FakeQueue.renewed.wait(2))

    def close(self, relaxed: bool = True) -> None:
        sigterm_during("close_start")
        with self.lock:
            self.closing = True
        sigterm_during("close")
        self.thread.join()
        event("closed", relaxed=relaxed)
        if SCENARIO.startswith("storage_fails"):
            raise StorageConnectionError


with (
    mock.patch("openwpm.task_manager.TaskManager", FakeManager),
    mock.patch("rediswq.RedisWQ", FakeQueue),
    mock.patch("time.sleep", sleep),
    mock.patch("threading.Event.wait", wait),
    mock.patch("time.monotonic", lambda: FakeManager.monotonic),
):
    runpy.run_path(
        str(Path(__file__).parent.parent / "crawler.py"), run_name="__main__"
    )
