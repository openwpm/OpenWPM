"""Runs crawler.py against a fake TaskManager and queue, see test_crawler.py

Everything observable is printed as one "EVENT <json>" line each.
"""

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

SCENARIO = sys.argv[1]
JOBS = [job.encode() for job in sys.argv[2:]]

real_sleep = time.sleep


def event(name: str, **data: Any) -> None:
    print("EVENT", json.dumps({"name": name, **data}, default=repr), flush=True)


def sigterm_during(moment: str) -> None:
    if SCENARIO == f"sigterm_during_{moment}":
        os.kill(os.getpid(), signal.SIGTERM)


class FakeQueue:
    def __init__(self, **kwargs: Any) -> None:
        self.waiting = list(JOBS)
        self.processing: list[bytes] = []

    def sessionID(self) -> str:
        return "session"

    def empty(self) -> bool:
        return not self.waiting and not self.processing

    def check_expired_leases(self) -> None:
        pass

    def renew_lease(self, job: bytes, lease_secs: int) -> bool:
        # The crawler holds unsaved_jobs_lock here
        sigterm_during("renewal")
        return True

    def lease(self, lease_secs: int, block: bool = True, timeout: Any = None) -> Any:
        if self.waiting:
            self.processing.append(self.waiting.pop(0))
            return self.processing[-1]
        if block:
            raise redis.exceptions.TimeoutError("Timeout reading from socket")
        FakeManager.idle.set()
        return None

    def get_retry_number(self, job: bytes) -> int:
        return 0

    def complete(self, job: bytes) -> None:
        self.processing.remove(job)
        event("complete", job=job.decode())


class FakeManager:
    """Like the real one, runs callbacks in a non-daemon thread that close() joins"""

    idle = threading.Event()

    def __init__(
        self,
        manager_params: Any,
        browser_params: Any,
        structured: Any,
        unstructured: Any,
        **kwargs: Any,
    ) -> None:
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
        self.closing = False
        self.lock = threading.Lock()
        self.pending: list[Any] = []
        self.thread = threading.Thread(target=self.run_callbacks)
        self.thread.start()

    def run_callbacks(self) -> None:
        while not (self.closing and not self.pending):
            if self.pending and (self.closing or self.idle.is_set()):
                self.pending.pop(0).mark_done(not self.closing)
            real_sleep(0.01)

    def execute_command_sequence(self, command_sequence: Any) -> None:
        event("visit", url=command_sequence.url, rank=command_sequence.site_rank)
        with self.lock:
            self.pending.append(command_sequence)
            sigterm_during("submission")

    def close(self, relaxed: bool = True) -> None:
        sigterm_during("close_start")
        with self.lock:
            self.closing = True
        sigterm_during("close")
        self.thread.join()
        event("closed", relaxed=relaxed)


with (
    mock.patch("openwpm.task_manager.TaskManager", FakeManager),
    mock.patch("openwpm.utilities.rediswq.RedisWQ", FakeQueue),
    mock.patch("time.sleep", lambda _: real_sleep(0.05)),
):
    runpy.run_path(
        str(Path(__file__).parent.parent / "crawler.py"), run_name="__main__"
    )
