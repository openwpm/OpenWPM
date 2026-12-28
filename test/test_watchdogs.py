import logging
from typing import List, Optional
from unittest.mock import Mock

import psutil
import pytest

from openwpm.task_manager import TaskManager

pytestmark = pytest.mark.pyonly


class FakeProcess:
    def __init__(
        self,
        pid: int,
        name: str,
        error: Optional[Exception] = None,
        created: float = 0.0,
    ) -> None:
        self.pid = pid
        self.create_time = lambda: created
        self._name = name
        self.error = error
        self.killed = False

    def name(self) -> str:
        if isinstance(self.error, psutil.NoSuchProcess):
            raise self.error
        return self._name

    def children(self, recursive: bool = False) -> List["FakeProcess"]:
        return []

    def kill(self) -> None:
        if self.error is not None:
            raise self.error
        self.killed = True

    def wait(self, timeout: float) -> None:
        pass

    def is_running(self) -> bool:
        return not self.killed


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> TaskManager:
    """A TaskManager whose watchdog runs once"""
    manager = TaskManager.__new__(TaskManager)
    manager.closing = False
    manager.logger = logging.getLogger("openwpm")

    def close(_: float) -> None:
        manager.closing = True

    monkeypatch.setattr("openwpm.task_manager.time.sleep", close)
    return manager


@pytest.mark.parametrize("error", [psutil.NoSuchProcess(1), psutil.AccessDenied(1)])
def test_process_watchdog_survives_other_processes(
    manager: TaskManager, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    unavailable = FakeProcess(1, "geckodriver", error)
    controlled = FakeProcess(2, "geckodriver")
    orphan = FakeProcess(3, "geckodriver")
    orphan_display = FakeProcess(4, "Xvfb")
    unrelated = FakeProcess(5, "bash")
    launching = FakeProcess(6, "geckodriver", created=900)
    processes = [unavailable, controlled, orphan, orphan_display, unrelated, launching]

    monkeypatch.setattr(psutil, "process_iter", lambda *_: iter(processes))
    monkeypatch.setattr("openwpm.task_manager.time.time", lambda: 1000.0)
    manager.manager_params = Mock(memory_watchdog=False, process_watchdog=True)
    manager.browsers = [Mock(geckodriver_pid=2, display_pid=None)]
    manager._manager_watchdog()
    assert [p.pid for p in processes if p.killed] == [3, 4]


def test_memory_watchdog_skips_browsers_without_geckodriver(
    manager: TaskManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    # psutil.Process(None) is the current process
    huge = Mock(**{"memory_info.return_value.rss": 2**40, "children.return_value": []})
    monkeypatch.setattr(psutil, "Process", lambda pid: huge)
    manager.manager_params = Mock(memory_watchdog=True, process_watchdog=False)
    launched = Mock(geckodriver_pid=2, browser_id=1, restart_required=False)
    unlaunched = Mock(geckodriver_pid=None, browser_id=2, restart_required=False)
    manager.browsers = [unlaunched, launched]
    manager._manager_watchdog()
    assert launched.restart_required
    assert not unlaunched.restart_required


def test_memory_watchdog_survives_unreadable_process(
    manager: TaskManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(psutil, "Process", Mock(side_effect=psutil.AccessDenied(1)))
    manager.manager_params = Mock(memory_watchdog=True, process_watchdog=False)
    manager.browsers = [Mock(geckodriver_pid=2, browser_id=1)]
    manager._manager_watchdog()
