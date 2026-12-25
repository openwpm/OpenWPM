import threading
from pathlib import Path
from unittest.mock import Mock

import pytest

from openwpm.browser_manager import BrowserManagerHandle
from openwpm.command_sequence import CommandSequence
from openwpm.config import BrowserParamsInternal, ManagerParamsInternal
from openwpm.types import BrowserId, VisitId

pytestmark = pytest.mark.pyonly


@pytest.mark.parametrize("reset", [True, False])
@pytest.mark.parametrize("profile_size", [0, 200])
def test_profile_is_cleared_on_reset_or_excess_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reset: bool, profile_size: int
) -> None:
    monkeypatch.setattr("openwpm.browser_manager.time.sleep", Mock())
    (tmp_path / "cookies.sqlite").write_bytes(b"x" * profile_size)
    browser_params = BrowserParamsInternal(
        browser_id=BrowserId(1), maximum_profile_size=100
    )
    handle = BrowserManagerHandle(ManagerParamsInternal(), browser_params)
    handle.current_profile_path = tmp_path
    handle.curr_visit_id = VisitId(1)
    handle.command_queue = Mock()
    handle.status_queue = Mock()
    handle.status_queue.get.return_value = "OK"
    restart = Mock(return_value=True)
    monkeypatch.setattr(handle, "restart_browser_manager", restart)
    task_manager = Mock(closing=False, failure_count=0, threadlock=threading.Lock())

    command_sequence = CommandSequence("https://example.com", reset=reset)
    command_sequence.get()
    handle.execute_command_sequence(task_manager, command_sequence)

    cleared = [call.kwargs["clear_profile"] for call in restart.call_args_list]
    assert cleared == ([True] if reset or profile_size > 100 else [])
