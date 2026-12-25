import os
from pathlib import Path

import pytest

from openwpm.utilities.storage_watchdog import (
    profile_size_exceeds_max_size,
    total_folder_size,
)

pytestmark = pytest.mark.pyonly


@pytest.fixture
def dir_with_vanishing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "firefox.kept").write_bytes(b"x" * 100)
    (tmp_path / "firefox.gone").write_bytes(b"x" * 100)
    getsize = os.path.getsize

    def delete_first(path: str) -> int:
        if path.endswith(".gone"):
            os.unlink(path)
        return getsize(path)

    monkeypatch.setattr(os.path, "getsize", delete_first)
    return tmp_path


def test_profile_size_ignores_vanished_files(dir_with_vanishing_file: Path) -> None:
    assert profile_size_exceeds_max_size(dir_with_vanishing_file, 100)
    assert not profile_size_exceeds_max_size(dir_with_vanishing_file, 101)


@pytest.mark.parametrize("startup", [True, False])
def test_folder_size_ignores_vanished_files(
    dir_with_vanishing_file: Path, startup: bool
) -> None:
    message = total_folder_size(startup, str(dir_with_vanishing_file))
    assert "100.0 B" in message
