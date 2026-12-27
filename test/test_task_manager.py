"""Test TaskManager functionality."""

from contextlib import nullcontext as does_not_raise
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from openwpm.command_sequence import CommandSequence
from openwpm.commands.browser_commands import FinalizeCommand
from openwpm.commands.types import BaseCommand
from openwpm.config import ManagerParams
from openwpm.errors import CommandExecutionError, ConfigError
from openwpm.storage import storage_controller
from openwpm.task_manager import TaskManager
from openwpm.utilities.db_utils import query_db
from openwpm.utilities.multiprocess_utils import Process

from .conftest import FullConfig, TaskManagerCreator
from .utilities import ServerUrls


def test_failure_limit_value(default_params):
    manager_params, _ = default_params
    manager_params.num_browsers = 1
    # The default value for failure_limit is 2 * num_browsers + 10
    assert manager_params.failure_limit == 12
    manager_params.failure_limit = 2
    # Test that the chosen value is not overwritten by the default
    assert manager_params.failure_limit == 2


@pytest.mark.pyonly
def test_task_manager_needs_a_browser(tmp_path: Path) -> None:
    data_directory = tmp_path / "data"
    manager_params = ManagerParams(num_browsers=0, data_directory=data_directory)
    with pytest.raises(ConfigError, match="needs at least one browser"):
        TaskManager(manager_params, [], Mock(), None)
    assert not data_directory.exists()


def test_failure_limit_exceeded(task_manager_creator, default_params):
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    manager_params.failure_limit = 0
    manager, _ = task_manager_creator((manager_params, browser_params[:1]))

    with pytest.raises(CommandExecutionError):
        manager.get("example.com")  # Selenium requires scheme prefix
        manager.get("example.com")  # Requires two commands to shut down
    manager.close()


def test_failure_limit_reset(
    task_manager_creator: TaskManagerCreator,
    default_params: FullConfig,
    server: ServerUrls,
) -> None:
    """Test that failure_count is reset on command sequence completion."""
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    manager_params.failure_limit = 1
    manager, _ = task_manager_creator((manager_params, browser_params[:1]))
    manager.get("example.com")  # Selenium requires scheme prefix
    manager.get(server.base)  # Successful command sequence
    # Now failure_count should be reset to 0 and the following command
    # failure should not raise a CommandExecutionError
    manager.get("example.com")  # Selenium requires scheme prefix
    manager.get(server.base)  # Requires two commands to shut down
    manager.close()


class CrashingAssertionCommand(BaseCommand):
    def execute(
        self,
        webdriver,
        browser_params,
        manager_params,
        extension_socket,
    ):
        raise AssertionError("From inside the command")

    def __repr__(self) -> str:
        return "CrashingAssertionCommand"


@pytest.mark.parametrize(
    "testing,expectation",
    [
        (False, does_not_raise()),
        (True, pytest.raises(AssertionError, match="From inside the command")),
    ],
)
def test_assertion_error_propagation(
    task_manager_creator, default_params, testing, expectation
):
    """Test that assertion errors bubble up through the TaskManager when running tests"""
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    manager_params.testing = testing
    manager, _ = task_manager_creator((manager_params, browser_params[:1]))
    cs = CommandSequence("http://example.com", blocking=True)
    cs.append_command(CrashingAssertionCommand())
    with expectation:
        with manager:
            manager.execute_command_sequence(cs)


class LostFinalizeCommand(FinalizeCommand):
    """As if the message did not arrive"""

    def execute(self, *_: Any) -> None:
        pass


class LostFinalizeSequence(CommandSequence):
    def get_commands_with_timeout(self) -> list[tuple[BaseCommand, int]]:
        commands = super().get_commands_with_timeout()
        return [*commands[:-1], (LostFinalizeCommand(), 10)]


def test_visit_without_an_end_fails_at_once(
    monkeypatch: pytest.MonkeyPatch,
    task_manager_creator: TaskManagerCreator,
    default_params: FullConfig,
    server: ServerUrls,
) -> None:
    monkeypatch.setattr(storage_controller, "SILENT_CHECK_INTERVAL", 0.5)
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    manager, db = task_manager_creator((manager_params, browser_params[:1]))
    results: list[bool] = []
    with manager:
        for sequence_class in (LostFinalizeSequence, CommandSequence):
            sequence = sequence_class(
                server.base, blocking=True, callback=results.append
            )
            sequence.get()
            manager.execute_command_sequence(sequence)
            lost = sequence_class is LostFinalizeSequence
            assert manager.failure_count == lost
    assert results == [False, True]
    assert len(query_db(db, "SELECT * FROM incomplete_visits")) == 1


def test_crawl_stops_if_storage_dies(
    task_manager_creator: TaskManagerCreator,
    default_params: FullConfig,
    server: ServerUrls,
) -> None:
    manager_params, browser_params = default_params
    manager, _ = task_manager_creator((manager_params, browser_params))
    with (
        pytest.raises(CommandExecutionError, match="storage controller is gone"),
        manager,
    ):
        for _ in browser_params:
            manager.get(server.base)
        storage = manager.storage_controller_handle.storage_controller
        assert isinstance(storage, Process)
        storage.kill()
        for browser in manager.browsers:
            assert browser.command_thread is not None
            browser.command_thread.join()
        manager.get(server.base)
    log = manager_params.log_path.read_text()
    assert log.count("The storage controller is gone. Setting failure_status") == 1
