import contextlib
import io
import logging
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterator

import multiprocess as mp
import psutil
import pytest

from openwpm.utilities.multiprocess_utils import Process, kill_process_and_children

pytestmark = pytest.mark.pyonly


def can_lock(lock: Any, timeout: float = 5) -> bool:
    locked = lock.acquire(timeout=timeout)
    if locked:
        lock.release()
    return locked


class SlowConsole(io.RawIOBase):
    def __init__(self) -> None:
        self.writing = threading.Event()

    def writable(self) -> bool:
        return True

    def write(self, data: Any, /) -> int:
        self.writing.set()
        threading.Event().wait(1)
        return len(data)


@pytest.fixture(params=["openwpm", None])
def console(request: pytest.FixtureRequest) -> Iterator[SlowConsole]:
    console = SlowConsole()
    stream = io.TextIOWrapper(io.BufferedWriter(console))
    handler = logging.StreamHandler(stream)
    logger = logging.getLogger(request.param)
    logger.addHandler(handler)
    yield console
    logger.removeHandler(handler)


def test_child_can_log_if_forked_during_a_write(console: SlowConsole) -> None:
    logger = logging.getLogger("openwpm")
    writer = threading.Thread(target=logger.error, args=("from the parent",))
    writer.start()
    assert console.writing.wait(10)
    child = Process(target=logger.error, args=("from the child",), daemon=True)
    child.start()
    child.join(20)
    exitcode = child.exitcode  # None if it hangs
    child.kill()
    writer.join()
    assert exitcode == 0


def test_start_does_not_deadlock_with_a_handler_that_logs() -> None:
    logger = logging.getLogger("openwpm")
    emitting, release = threading.Event(), threading.Event()

    class LoggingHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            emitting.set()
            # Like waiting for a lock that start() holds
            release.wait()

    handler = LoggingHandler()
    logger.addHandler(handler)
    writer = threading.Thread(target=logger.error, args=("from the parent",))
    writer.start()
    child = Process(target=int, daemon=True)
    starter = threading.Thread(target=child.start)
    try:
        assert emitting.wait(10)
        starter.start()
        starter.join(20)
        deadlocked = starter.is_alive()
    finally:
        release.set()
        logger.removeHandler(handler)
    starter.join()
    child.join(20)
    writer.join()
    assert not deadlocked


def test_start_holds_no_lock_while_it_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    free, busy = (logging.StreamHandler(io.StringIO()) for _ in range(2))
    monkeypatch.setattr(logging.getLogger("openwpm"), "handlers", [free, busy])
    child = Process(target=int, daemon=True)
    starter = threading.Thread(target=child.start)
    busy.acquire()
    try:
        starter.start()
        starter.join(1)
        waits = starter.is_alive()
        available = [can_lock(free.lock), can_lock(logging._lock)]  # type: ignore[attr-defined]
    finally:
        busy.release()
    starter.join()
    child.join(20)
    assert waits
    assert available == [True, True]
    assert child.exitcode == 0


def test_locks_are_held_during_the_fork_and_released_if_it_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handlers = [logging.StreamHandler(io.StringIO()) for _ in range(2)]
    locks = [*(handler.lock for handler in handlers), logging._lock]  # type: ignore[attr-defined]
    available = []

    def try_locks() -> list[bool]:
        # In a thread, as the locks are reentrant
        with ThreadPoolExecutor() as executor:
            return list(executor.map(lambda lock: can_lock(lock, 0), locks))

    def fork(self: Process) -> None:
        available.append(try_locks())
        raise KeyboardInterrupt

    monkeypatch.setattr(mp.Process, "start", fork)
    monkeypatch.setattr(logging.getLogger("openwpm"), "handlers", handlers)
    with pytest.raises(KeyboardInterrupt):
        Process(target=int).start()
    assert available == [[False] * 3]
    assert try_locks() == [True] * 3


def test_kill_does_not_wait_for_a_zombie_of_a_living_parent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Like geckodriver, the parent does not reap a Firefox that dies
    code = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c',"
        " 'import time; time.sleep(600)'])\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(600)\n"
    )
    parent = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
    assert parent.stdout is not None
    processes = [psutil.Process(parent.pid)]
    try:
        child_pid = int(parent.stdout.readline())
        processes.append(psutil.Process(child_pid))
        with caplog.at_level(logging.DEBUG):
            kill_process_and_children(processes[0], logging.getLogger())
        assert "Timeout while waiting" not in caplog.text
        assert not psutil.pid_exists(child_pid)
        assert not psutil.pid_exists(parent.pid)
    finally:
        for process in processes:
            with contextlib.suppress(psutil.NoSuchProcess):
                process.kill()
        parent.wait()
        parent.stdout.close()
