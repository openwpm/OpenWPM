from pathlib import Path
from unittest.mock import Mock

import pytest

from openwpm.browser_manager import BrowserManagerHandle
from openwpm.config import BrowserParamsInternal, ManagerParamsInternal
from openwpm.types import BrowserId

pytestmark = pytest.mark.pyonly


@pytest.mark.parametrize("reset", [True, False])
@pytest.mark.parametrize("profile_size", [0, 200])
def test_profile_is_cleared_on_reset_or_excess_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reset: bool, profile_size: int
) -> None:
    (tmp_path / "cookies.sqlite").write_bytes(b"x" * profile_size)
    browser_params = BrowserParamsInternal(
        browser_id=BrowserId(1), maximum_profile_size=100
    )
    handle = BrowserManagerHandle(ManagerParamsInternal(), browser_params, Mock())
    handle.current_profile_path = tmp_path
    restart = Mock(return_value=True)
    monkeypatch.setattr(handle, "restart_browser_manager", restart)

    assert handle.restart_if_required(reset)

    cleared = [call.kwargs["clear_profile"] for call in restart.call_args_list]
    assert cleared == ([True] if reset or profile_size > 100 else [])
