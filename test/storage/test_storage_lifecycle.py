import asyncio
import os
import threading
from pathlib import Path
from typing import List, Type
from unittest.mock import Mock

import pytest

from openwpm.storage import storage_controller
from openwpm.storage.local_storage import LocalArrowProvider
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.storage.storage_controller import StorageControllerHandle
from openwpm.task_manager import TaskManager
from openwpm.utilities.multiprocess_utils import Process
from test.utilities import TwoArgumentError

from ..conftest import FullConfig

pytestmark = pytest.mark.pyonly


class BadCredentialsProvider(SQLiteStorageProvider):
    async def init(self) -> None:
        raise TwoArgumentError("bad credentials", "detail")


class DyingProvider(SQLiteStorageProvider):
    async def init(self) -> None:
        os._exit(3)


class NoDebugProvider(SQLiteStorageProvider):
    async def init(self) -> None:
        assert not asyncio.get_running_loop().get_debug()
        await super().init()


@pytest.mark.parametrize(
    "provider, message",
    [
        (BadCredentialsProvider, "TwoArgumentError: bad credentials"),
        (DyingProvider, "exit code 3"),
    ],
)
def test_startup_failure_is_raised(
    tmp_path: Path, provider: Type[SQLiteStorageProvider], message: str
) -> None:
    handle = StorageControllerHandle(provider(tmp_path / "crawl.sqlite"), None)
    errors: List[str] = []

    def launch() -> None:
        try:
            handle.launch()
        except RuntimeError as e:
            errors.append(str(e))

    thread = threading.Thread(target=launch, daemon=True)
    thread.start()
    thread.join(20)
    assert not thread.is_alive(), "launch() hangs"
    (error,) = errors
    assert message in error
    handle.shutdown()


def test_task_manager_raises_storage_startup_failure(
    default_params: FullConfig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    logging_server = Mock(logger_address=("localhost", 1))
    monkeypatch.setattr("openwpm.task_manager.MPLogger", lambda *_: logging_server)
    provider = BadCredentialsProvider(tmp_path / "crawl.sqlite")
    with pytest.raises(RuntimeError, match="bad credentials"):
        TaskManager(*default_params, provider, None)
    logging_server.close.assert_called_once_with()


@pytest.fixture
def running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StorageControllerHandle:
    monkeypatch.delenv("PYTHONASYNCIODEBUG", raising=False)
    provider = NoDebugProvider(tmp_path / "crawl.sqlite")
    handle = StorageControllerHandle(provider, None)
    handle.launch()
    return handle


def test_timeout_at_shutdown_is_reported(
    running: StorageControllerHandle,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(storage_controller, "SHUTDOWN_TIMEOUT", 0)
    running.shutdown()
    assert "stored nothing for 0 seconds. Data may be missing" in caplog.text


def test_dead_storage_controller_is_reported(
    running: StorageControllerHandle, caplog: pytest.LogCaptureFixture
) -> None:
    assert isinstance(running.storage_controller, Process)
    running.storage_controller.kill()
    running.shutdown()
    assert "exit code -9. Data may be missing" in caplog.text


@pytest.mark.parametrize("files, killed", [(5, False), (0, True)])
def test_shutdown_waits_while_files_are_stored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, files: int, killed: bool
) -> None:
    handle = StorageControllerHandle(LocalArrowProvider(tmp_path), None)
    now = 0.0
    monkeypatch.setattr("time.monotonic", lambda: now)
    process = handle.storage_controller = Mock(spec=Process, exitcode=0)
    process.is_alive.side_effect = lambda: now < 1250 and not process.kill.called

    def join(timeout: float = 0) -> None:
        nonlocal now
        now += timeout
        if now <= 250 * files and now % 250 == 0:
            handle.progress.set()

    process.join.side_effect = join

    handle.shutdown()

    assert process.kill.called is killed
    assert now == (300 if killed else 1250)
